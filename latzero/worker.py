"""Bounded, thread-based workers for registered daemon handlers.

``PROCESS`` is the existing legacy backend name, not an OS-process backend.
It uses worker threads and a separate result-drain thread. All backends share
the client's address space and are subject to the Python GIL.
"""

import inspect
import json
import logging
import queue
import time
from abc import ABC, abstractmethod
from collections import deque
from enum import Enum
from threading import Condition, Event, Thread, current_thread
from typing import Any, Callable, Deque, Dict, List, Optional


_logger = logging.getLogger(__name__)
DEFAULT_QUEUE_CAPACITY = 128


class WorkerKind(Enum):
    """Handler backend names; all currently execute in local threads."""

    THREAD = "thread"
    PROCESS = "process"
    ADAPTIVE = "adaptive"


def _validate_callback(fn: Callable) -> None:
    if not callable(fn):
        raise TypeError("A callback must be callable")
    if inspect.iscoroutinefunction(fn) or inspect.iscoroutinefunction(getattr(fn, "__call__", None)):
        raise TypeError("Coroutine callbacks are not supported by the Python daemon client")


def _call_sync(fn: Callable, *args, **kwargs) -> Any:
    result = fn(*args, **kwargs)
    if inspect.isawaitable(result):
        if inspect.iscoroutine(result):
            result.close()
        raise TypeError("Coroutine callback results are not supported by the Python daemon client")
    return result


def _application_error(exc: BaseException) -> dict:
    try:
        message = str(exc)
    except BaseException:
        message = "Could not format handler exception"
    return {"type": type(exc).__name__, "message": message[:4096]}


class WorkerContext:
    """Connection and pool affinity captured when a handler is prepared."""

    __slots__ = ("client", "fn", "process_name", "pool_name", "generation", "active")

    def __init__(self, client: Any, fn: Callable, process_name: str, pool_name: str) -> None:
        self.client = client
        self.fn = fn
        self.process_name = process_name
        self.pool_name = pool_name
        self.generation = getattr(client, "_generation", None)
        self.active = True


def _default_send_result(client: Any, request_id: str, target_client_id: str,
                         pool_name: str, value: Any, error: Optional[dict],
                         generation: Optional[int] = None,
                         deadline: Optional[float] = None, context: Optional[WorkerContext] = None) -> None:
    """Send a result only through its original connection/pool generation."""
    message = {
        "type": "app_result",
        "request_id": request_id,
        "client_id": client.client_id,
        "pool": pool_name,
        "payload": {"value": value, "error": error},
    }
    try:
        if context is not None and not context.active:
            return
        if context is not None and hasattr(client, "_send_worker_result"):
            client._send_worker_result(message, context=context, deadline=deadline)
            return
        if generation is None:
            client._send_message(message)
        else:
            client._send_message(message, generation=generation, deadline=deadline)
    except Exception:
        if hasattr(client, "_close_connection"):
            client._close_connection("Worker result delivery failed", deadline=deadline, generation=generation)
        raise


def _json_result_value(client: Any, request_id: str, pool_name: str, value: Any) -> Any:
    message = {"type": "app_result", "request_id": request_id,
               "client_id": client.client_id, "pool": pool_name,
               "payload": {"value": value, "error": None}}
    encoded = (json.dumps(message, separators=(",", ":"), ensure_ascii=True, allow_nan=False) + "\n").encode("utf-8")
    if len(encoded) > getattr(client, "_max_frame_bytes", float("inf")):
        raise ValueError("Handler result exceeds max_frame_bytes")
    # Own the result before handing it to another thread or the socket writer.
    return json.loads(encoded)["payload"]["value"]


class WorkerBackend(ABC):
    @abstractmethod
    def start(self, ctx: WorkerContext, min_workers: int, max_workers: int,
              send_result: Callable = _default_send_result) -> None:
        ...

    @abstractmethod
    def submit(self, request_id: str, caller_client_id: str, data: dict) -> bool:
        """Admit work without blocking; return False when stopped or full."""

    @abstractmethod
    def scale_to(self, count: int) -> None:
        ...

    @abstractmethod
    def stop(self, timeout: float = 1.0) -> None:
        ...

    def pause(self) -> None:
        ...

    def resume(self) -> None:
        ...

    @property
    @abstractmethod
    def active_count(self) -> int:
        ...

    @property
    def target_count(self) -> int:
        return self.active_count

    @property
    @abstractmethod
    def queue_depth(self) -> int:
        ...

    @property
    def running_count(self) -> int:
        return 0

    @property
    @abstractmethod
    def completed_count(self) -> int:
        ...

    @property
    @abstractmethod
    def avg_latency(self) -> float:
        ...


class _ThreadWorker(Thread):
    def __init__(self, backend: "ThreadWorkerBackend", idx: int) -> None:
        super().__init__(daemon=True, name="latzero-worker-{}-{}".format(backend._ctx.process_name, idx))
        self.retire = Event()
        self.exited = Event()
        self._backend = backend

    def run(self) -> None:
        backend = self._backend
        try:
            while True:
                with backend._condition:
                    while not backend._stopped and backend._ctx.active and not self.retire.is_set():
                        if backend._work_queue and not backend._paused:
                            break
                        backend._condition.wait()
                    if backend._stopped or not backend._ctx.active or self.retire.is_set():
                        return
                    task = backend._work_queue.popleft()
                    backend._running += 1
                backend._execute(task)
                del task
        finally:
            with backend._condition:
                backend._workers = [worker for worker in backend._workers if worker is not self]
                if not backend._stopped and backend._ctx.active:
                    backend.scale_to(backend._target)
                self.exited.set()
                backend._condition.notify_all()


class ThreadWorkerBackend(WorkerBackend):
    """A bounded queue consumed directly by the configured worker threads.

    There is no second, unobservable executor backlog. Retiring a worker
    prevents it from taking another task; an already-running Python function
    cannot be forcibly terminated.
    """

    def __init__(self, queue_capacity: int = DEFAULT_QUEUE_CAPACITY) -> None:
        if not isinstance(queue_capacity, int) or isinstance(queue_capacity, bool) or queue_capacity < 1:
            raise ValueError("queue_capacity must be a positive integer")
        self._capacity = queue_capacity
        self._ctx: Optional[WorkerContext] = None
        self._send_result = _default_send_result
        self._condition = Condition()
        self._work_queue: Deque[dict] = deque()
        self._tasks: Dict[int, dict] = {}
        self._workers: List[_ThreadWorker] = []
        self._stopped = False
        self._paused = False
        self._running = 0
        self._completed = 0
        self._latencies: Deque[float] = deque(maxlen=200)
        self._min = 1
        self._max = 10
        self._target = 0
        self._next_worker = 0

    def start(self, ctx: WorkerContext, min_workers: int = 1, max_workers: int = 10,
              send_result: Callable = _default_send_result) -> None:
        _validate_callback(ctx.fn)
        _validate_callback(send_result)
        if (not isinstance(min_workers, int) or isinstance(min_workers, bool)
                or not isinstance(max_workers, int) or isinstance(max_workers, bool)
                or not 1 <= min_workers <= max_workers):
            raise ValueError("Worker bounds must satisfy 1 <= min_workers <= max_workers")
        if self._ctx is not None or self._stopped:
            raise RuntimeError("A worker backend can only be started once")
        self._ctx = ctx
        self._send_result = send_result
        self._min = min_workers
        self._max = max_workers
        try:
            self.scale_to(min_workers)
        except BaseException:
            self.stop()
            raise

    def submit(self, request_id: str, caller_client_id: str, data: dict) -> bool:
        with self._condition:
            if (self._ctx is None or not self._ctx.active or self._stopped or len(self._work_queue) >= self._capacity
                    or len(self._tasks) >= self._capacity + self._max):
                return False
            task = {"request_id": request_id, "caller_client_id": caller_client_id, "data": data}
            self._tasks[id(task)] = task
            self._work_queue.append(task)
            self._condition.notify()
            return True

    def _execute(self, task: dict) -> None:
        started = time.monotonic()
        value = None
        error = None
        try:
            # Encoding is part of execution, not an unprotected drain/send step.
            value = _json_result_value(self._ctx.client, task["request_id"], self._ctx.pool_name,
                                       _call_sync(self._ctx.fn, **task["data"]))
        except BaseException as exc:
            value = None
            error = _application_error(exc)
        with self._condition:
            self._running -= 1
            self._completed += 1
            self._latencies.append(time.monotonic() - started)
            if id(task) not in self._tasks:
                self._condition.notify_all()
                return
        self._publish_result(task, value, error)

    def _publish_result(self, task: dict, value: Any, error: Optional[dict]) -> None:
        self._deliver_result(task, value, error)

    def _deliver_result(self, task: dict, value: Any, error: Optional[dict],
                        deadline: Optional[float] = None, stopping: bool = False) -> None:
        with self._condition:
            if self._tasks.pop(id(task), None) is None:
                return
            self._condition.notify_all()
        try:
            if self._send_result is _default_send_result:
                self._send_result(
                    self._ctx.client, task["request_id"], task["caller_client_id"],
                    self._ctx.pool_name, value, error, self._ctx.generation, deadline,
                    None if stopping else self._ctx,
                )
            else:
                _call_sync(self._send_result, self._ctx.client, task["request_id"],
                           task["caller_client_id"], self._ctx.pool_name, value, error)
        except BaseException:
            _logger.debug("Could not deliver worker result", exc_info=True)

    def scale_to(self, count: int) -> None:
        if not isinstance(count, int) or isinstance(count, bool):
            raise ValueError("Worker count must be an integer")
        with self._condition:
            if self._stopped or not self._ctx.active:
                return
            count = max(self._min, min(count, self._max))
            self._workers = [worker for worker in self._workers if worker.is_alive()]
            available = [worker for worker in self._workers if not worker.retire.is_set()]
            self._target = count
            for worker in available[count:]:
                worker.retire.set()
            while len(available) < count and len(self._workers) < self._max:
                worker = _ThreadWorker(self, self._next_worker)
                self._next_worker += 1
                worker.start()
                self._workers.append(worker)
                available.append(worker)
            self._condition.notify_all()

    def pause(self) -> None:
        with self._condition:
            self._paused = True

    def resume(self) -> None:
        with self._condition:
            self._paused = False
            self._condition.notify_all()

    def stop(self, timeout: float = 1.0) -> None:
        deadline = time.monotonic() + max(0.0, timeout)
        with self._condition:
            self._stopped = True
            if self._ctx is not None:
                self._ctx.active = False
            self._target = 0
            tasks = list(self._tasks.values())
            self._work_queue.clear()
            workers = list(self._workers)
            for worker in workers:
                worker.retire.set()
            self._condition.notify_all()
        error = {"type": "WorkerStoppedError", "message": "Handler was unregistered or stopped"}
        for task in tasks:
            self._deliver_result(task, None, error, deadline=deadline, stopping=True)
        for worker in workers:
            if worker is not current_thread():
                worker.join(timeout=max(0.0, deadline - time.monotonic()))

    @property
    def active_count(self) -> int:
        with self._condition:
            return sum(worker.is_alive() for worker in self._workers)

    @property
    def target_count(self) -> int:
        with self._condition:
            return self._target

    @property
    def queue_depth(self) -> int:
        with self._condition:
            return len(self._work_queue)

    @property
    def running_count(self) -> int:
        with self._condition:
            return self._running

    @property
    def completed_count(self) -> int:
        with self._condition:
            return self._completed

    @property
    def avg_latency(self) -> float:
        with self._condition:
            return sum(self._latencies) / len(self._latencies) if self._latencies else 0.0


class ProcessWorkerBackend(ThreadWorkerBackend):
    """Legacy ``process`` backend: local threads with a bounded result drain.

    No subprocesses or multiprocessing feeder threads are created.
    """

    def __init__(self, queue_capacity: int = DEFAULT_QUEUE_CAPACITY) -> None:
        super().__init__(queue_capacity)
        self._result_queue: "queue.Queue[tuple]" = queue.Queue(maxsize=queue_capacity)
        self._drain_stop = Event()
        self._drain_thread: Optional[Thread] = None

    def start(self, ctx: WorkerContext, min_workers: int = 1, max_workers: int = 10,
              send_result: Callable = _default_send_result) -> None:
        try:
            super().start(ctx, min_workers, max_workers, send_result)
            self._drain_thread = Thread(target=self._drain_loop, daemon=True,
                                        name="latzero-process-drain-{}".format(ctx.process_name))
            self._drain_thread.start()
        except BaseException:
            self.stop()
            raise

    def _publish_result(self, task: dict, value: Any, error: Optional[dict]) -> None:
        while not self._drain_stop.is_set():
            try:
                self._result_queue.put((task, value, error), timeout=0.05)
                return
            except queue.Full:
                continue

    def _drain_loop(self) -> None:
        while not self._drain_stop.is_set():
            try:
                task, value, error = self._result_queue.get(timeout=0.05)
            except queue.Empty:
                continue
            try:
                self._deliver_result(task, value, error)
            except BaseException:
                _logger.exception("Worker result drain failed")
            finally:
                self._result_queue.task_done()
                del task, value, error

    def stop(self, timeout: float = 1.0) -> None:
        deadline = time.monotonic() + max(0.0, timeout)
        self._drain_stop.set()
        super().stop(timeout=max(0.0, deadline - time.monotonic()))
        if (self._drain_thread is not None and self._drain_thread.ident is not None
                and self._drain_thread is not current_thread()):
            self._drain_thread.join(timeout=max(0.0, deadline - time.monotonic()))
        while True:
            try:
                self._result_queue.get_nowait()
            except queue.Empty:
                break
            self._result_queue.task_done()


class AdaptiveWorkerBackend(ProcessWorkerBackend):
    """Legacy adaptive selection uses the same thread-based result backend."""


_BACKEND_MAP: Dict[WorkerKind, type] = {
    WorkerKind.THREAD: ThreadWorkerBackend,
    WorkerKind.PROCESS: ProcessWorkerBackend,
    WorkerKind.ADAPTIVE: AdaptiveWorkerBackend,
}


def create_backend(kind: WorkerKind, queue_capacity: int = DEFAULT_QUEUE_CAPACITY) -> WorkerBackend:
    cls = _BACKEND_MAP.get(kind)
    if cls is None:
        raise ValueError("Unknown WorkerKind: {}".format(kind))
    return cls(queue_capacity=queue_capacity)


class IncomingWorkerPool:
    """Handler lifecycle, bounded admission, and local queue-based scaling."""

    def __init__(self, client: Any, fn: Callable, process_name: str, pool_name: str, *,
                 worker_kind: WorkerKind = WorkerKind.THREAD, min_workers: int = 1,
                 max_workers: int = 10, max_queue_size: int = DEFAULT_QUEUE_CAPACITY,
                 local_scale_up_threshold: int = 10,
                 send_result: Callable = _default_send_result) -> None:
        self._backend = create_backend(worker_kind, queue_capacity=max_queue_size)
        self._ctx = WorkerContext(client, fn, process_name, pool_name)
        self._min = min_workers
        self._max = max_workers
        self._local_up_threshold = local_scale_up_threshold
        self._last_scale_event = time.monotonic()
        self._backend.start(self._ctx, min_workers, max_workers, send_result)

    def submit(self, request_id: str, caller_client_id: str, data: dict) -> bool:
        return self._backend.submit(request_id, caller_client_id, data)

    def scale_up(self, count: int = 1) -> None:
        if not isinstance(count, int) or isinstance(count, bool) or count < 1:
            raise ValueError("Scale count must be a positive integer")
        self._backend.scale_to(min(self._backend.target_count + count, self._max))
        self._last_scale_event = time.monotonic()

    def scale_down(self, count: int = 1) -> None:
        if not isinstance(count, int) or isinstance(count, bool) or count < 1:
            raise ValueError("Scale count must be a positive integer")
        self._backend.scale_to(max(self._backend.target_count - count, self._min))
        self._last_scale_event = time.monotonic()

    def check_local_autoscale(self) -> None:
        queued = self._backend.queue_depth
        now = time.monotonic()
        if queued > self._local_up_threshold and self._backend.target_count < self._max:
            self._backend.scale_to(self._backend.target_count + 1)
            self._last_scale_event = now
        elif (queued == 0 and self._backend.running_count == 0
              and self._backend.target_count > self._min and now - self._last_scale_event > 10.0):
            self._backend.scale_to(self._backend.target_count - 1)
            self._last_scale_event = now

    def pause(self) -> None:
        self._backend.pause()

    def resume(self) -> None:
        self._backend.resume()

    def stop(self, timeout: float = 1.0) -> None:
        self._backend.stop(timeout=timeout)

    def get_metrics(self) -> dict:
        return {
            "process_name": self._ctx.process_name,
            "active_workers": self._backend.active_count,
            "worker_limit": self._backend.target_count,
            "queue_depth": self._backend.queue_depth,
            "running_count": self._backend.running_count,
            "avg_latency": self._backend.avg_latency,
            "completed_count": self._backend.completed_count,
        }

    @property
    def active_count(self) -> int:
        return self._backend.active_count

    @property
    def queue_depth(self) -> int:
        return self._backend.queue_depth

    @property
    def running_count(self) -> int:
        return self._backend.running_count

    @property
    def avg_latency(self) -> float:
        return self._backend.avg_latency

    @property
    def completed_count(self) -> int:
        return self._backend.completed_count
