"""Deterministic worker admission, retirement, and execution fault tests."""

import json
import queue
import threading
import time
import weakref

import pytest

from latzero.worker import IncomingWorkerPool, WorkerContext, WorkerKind, create_backend


class ResultClient:
    client_id = "worker"
    _generation = 1
    _max_frame_bytes = 4096

    def __init__(self):
        self.results = queue.Queue()

    def _send_message(self, message, generation=None, deadline=None):
        if generation is not None and generation != self._generation:
            return False
        json.dumps(message, allow_nan=False)
        self.results.put(message)
        return True


@pytest.mark.parametrize("kind", list(WorkerKind))
def test_worker_admission_and_metrics_match_real_concurrency(kind):
    client = ResultClient()
    started = [threading.Event(), threading.Event()]
    release = threading.Event()

    def handler(index):
        started[index].set()
        assert release.wait(2)
        return index

    pool = IncomingWorkerPool(client, handler, "worker:job", "pool", worker_kind=kind,
                              min_workers=1, max_workers=3, max_queue_size=1)
    try:
        assert pool.submit("one", "caller", {"index": 0})
        assert started[0].wait(1)
        assert pool.active_count == 1
        assert pool.running_count == 1
        assert pool.submit("two", "caller", {"index": 1})
        assert pool.queue_depth == 1
        assert not pool.submit("excess", "caller", {"index": 1})
        assert not started[1].is_set()
        pool.scale_up()
        assert started[1].wait(1)
        metrics = pool.get_metrics()
        assert metrics["active_workers"] == 2
        assert metrics["running_count"] == 2
        assert metrics["queue_depth"] == 0
        assert metrics["completed_count"] == 0
        release.set()
        results = [client.results.get(timeout=1), client.results.get(timeout=1)]
        assert {result["request_id"] for result in results} == {"one", "two"}
        assert pool.get_metrics()["running_count"] == 0
        assert pool.completed_count == 2
    finally:
        release.set()
        pool.stop()


@pytest.mark.parametrize("kind", list(WorkerKind))
def test_scale_down_stops_the_selected_threads(kind):
    backend = create_backend(kind, queue_capacity=2)
    backend.start(WorkerContext(ResultClient(), lambda: 1, "worker:job", "pool"), 1, 3)
    try:
        backend.scale_to(3)
        selected = list(backend._workers[1:])
        assert len(selected) == 2
        backend.scale_to(1)
        for worker in selected:
            assert worker.exited.wait(1)
            worker.join(timeout=1)
            assert not worker.is_alive()
        assert backend.active_count == 1
        assert backend.target_count == 1
    finally:
        backend.stop()


@pytest.mark.parametrize("kind", list(WorkerKind))
def test_encoding_and_send_failures_do_not_kill_workers_or_drain(kind):
    sent = queue.Queue()
    first_send = threading.Event()

    def handler(value):
        return object() if value == "invalid" else value

    def send_result(client, request_id, caller_id, pool, value, error):
        json.dumps({"value": value, "error": error}, allow_nan=False)
        sent.put((request_id, value, error))
        if request_id == "invalid":
            first_send.set()
            raise RuntimeError("Injected result transport fault")

    backend = create_backend(kind)
    backend.start(WorkerContext(ResultClient(), handler, "worker:job", "pool"), 1, 1, send_result)
    try:
        assert backend.submit("invalid", "caller", {"value": "invalid"})
        _, value, error = sent.get(timeout=1)
        assert value is None
        assert error["type"] == "TypeError"
        assert first_send.wait(1)
        assert backend.submit("valid", "caller", {"value": {"value": 9, "error": "raw"}})
        _, value, error = sent.get(timeout=1)
        assert value == {"value": 9, "error": "raw"}
        assert error is None
        if kind != WorkerKind.THREAD:
            assert backend._drain_thread.is_alive()
        assert backend.completed_count == 2
    finally:
        backend.stop()


@pytest.mark.parametrize("kind", list(WorkerKind))
def test_stop_cancels_queued_work_and_fences_running_results(kind):
    client = ResultClient()
    started = threading.Event()
    release = threading.Event()
    calls = []

    def handler(value):
        calls.append(value)
        started.set()
        assert release.wait(2)
        return value

    pool = IncomingWorkerPool(client, handler, "worker:job", "pool", worker_kind=kind,
                              min_workers=1, max_workers=1)
    try:
        assert pool.submit("running", "caller", {"value": 1})
        assert started.wait(1)
        assert pool.submit("queued", "caller", {"value": 2})
        before = time.monotonic()
        pool.stop(timeout=0.05)
        assert time.monotonic() - before < 0.5
        errors = [client.results.get(timeout=1), client.results.get(timeout=1)]
        assert {result["request_id"] for result in errors} == {"running", "queued"}
        assert all(result["payload"]["error"]["type"] == "WorkerStoppedError" for result in errors)
        assert not pool.submit("late", "caller", {})
        client._generation += 1
        release.set()
        for worker in list(pool._backend._workers):
            assert worker.exited.wait(1)
        assert calls == [1]
        assert client.results.empty()
        assert pool.active_count == 0
        assert pool.queue_depth == 0
    finally:
        release.set()
        pool.stop()


@pytest.mark.parametrize("kind", list(WorkerKind))
def test_coroutine_handlers_are_explicitly_rejected(kind):
    async def handler():
        return 1

    backend = create_backend(kind)
    with pytest.raises(TypeError, match="Coroutine callbacks"):
        backend.start(WorkerContext(ResultClient(), handler, "worker:job", "pool"), 1, 1)


@pytest.mark.parametrize("kind", list(WorkerKind))
def test_returned_coroutine_is_json_safe_application_error(kind):
    client = ResultClient()

    async def coroutine():
        return 1

    pool = IncomingWorkerPool(client, lambda: coroutine(), "worker:job", "pool", worker_kind=kind)
    try:
        assert pool.submit("request", "caller", {})
        result = client.results.get(timeout=1)
        assert result["payload"]["value"] is None
        assert result["payload"]["error"]["type"] == "TypeError"
    finally:
        pool.stop()


@pytest.mark.parametrize("kind", list(WorkerKind))
def test_running_selected_worker_retires_without_taking_queued_work(kind):
    client = ResultClient()
    started = {name: threading.Event() for name in ("one", "two", "next")}
    release = {name: threading.Event() for name in ("one", "two")}
    executed_by = {}
    backend = create_backend(kind)

    def handler(value):
        executed_by[value] = threading.current_thread().name
        started[value].set()
        if value in release:
            assert release[value].wait(2)
        return value

    backend.start(WorkerContext(client, handler, "worker:job", "pool"), 1, 2)
    try:
        backend.scale_to(2)
        selected = backend._workers[-1]
        for value in ("one", "two"):
            assert backend.submit(value, "caller", {"value": value})
            assert started[value].wait(1)
        selected_task = next(value for value in release if executed_by[value] == selected.name)
        surviving_task = next(value for value in release if value != selected_task)
        backend.scale_to(1)
        assert backend.submit("next", "caller", {"value": "next"})
        release[selected_task].set()
        assert selected.exited.wait(1)
        assert not started["next"].is_set()
        release[surviving_task].set()
        assert started["next"].wait(1)
        assert executed_by["next"] != selected.name
        assert {client.results.get(timeout=1)["payload"]["value"] for _ in range(3)} == {"one", "two", "next"}
    finally:
        for event in release.values():
            event.set()
        backend.stop()


@pytest.mark.parametrize("kind", list(WorkerKind))
def test_idle_worker_releases_task_payload(kind):
    class Data(dict):
        pass

    client = ResultClient()
    pool = IncomingWorkerPool(client, lambda value: value, "worker:job", "pool", worker_kind=kind)
    freed = threading.Event()
    data = Data(value=1)
    reference = weakref.ref(data, lambda ref: freed.set())
    try:
        assert pool.submit("one", "caller", data)
        del data
        assert client.results.get(timeout=1)["payload"]["value"] == 1
        assert freed.wait(1)
        assert reference() is None
    finally:
        pool.stop()


def test_process_drain_startup_failure_cleans_worker_threads(monkeypatch):
    original_start = threading.Thread.start

    def start(thread):
        if thread.name.startswith("latzero-process-drain-"):
            raise RuntimeError("Injected drain startup fault")
        return original_start(thread)

    backend = create_backend(WorkerKind.PROCESS)
    monkeypatch.setattr(threading.Thread, "start", start)
    with pytest.raises(RuntimeError, match="drain startup fault"):
        backend.start(WorkerContext(ResultClient(), lambda: 1, "worker:job", "pool"), 1, 2)
    assert backend.active_count == 0
    assert not backend.submit("one", "caller", {})


@pytest.mark.parametrize("kind", list(WorkerKind))
def test_detached_context_cannot_start_queued_effects_or_admit_new_work(kind):
    client = ResultClient()
    effects = []
    pool = IncomingWorkerPool(client, lambda: effects.append("executed"), "worker:job", "pool",
                              worker_kind=kind, min_workers=1, max_workers=1)
    backend = pool._backend
    try:
        with backend._condition:
            backend._paused = True
            assert pool.submit("queued", "caller", {})
            pool._ctx.active = False
            backend._paused = False
            workers = list(backend._workers)
            backend._condition.notify_all()
        for worker in workers:
            assert worker.exited.wait(1)
        assert effects == []
        assert pool.active_count == 0
        assert not pool.submit("new", "caller", {})
        pool.scale_up()
        assert pool.active_count == 0
    finally:
        pool.stop()
