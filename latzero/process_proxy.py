"""
ProcessProxy — the ``client.process`` namespace for LatZero server-mode clients.

Exposes register, unregister, call, broadcast, and list under a clean sub-object
so that process-pool operations are distinct from buffer/event operations.
"""

import time
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

if TYPE_CHECKING:
    from .server_client import LatZero

from .worker import WorkerKind, _validate_callback
from .utils.exceptions import PoolDisconnectedError, ServerTimeoutError


class ProcessProxy:
    """
    Attached as ``client.process``.  All process-pool operations live here.

    Usage::

        # Register — name inferred from function
        def add(x, y): return x + y
        client.process.register(add)                    # → "worker-1:add"
        client.process.register(add, name="sum")        # explicit override

        # With worker backend configuration
        @client.process.register(worker_kind=WorkerKind.THREAD, min_workers=2, max_workers=20)
        def multiply(x, y): return x * y

        # Call by full ID or short name (server picks client)
        result = client.process.call("worker-1:add", x=3, y=4)
        result = client.process.call("add", x=3, y=4)   # short-name → server RR

        # Broadcast
        targets = client.process.broadcast("add", x=3, y=4)

        # List
        procs = client.process.list("worker-1")

        # Unregister
        client.process.unregister("add")
    """

    __slots__ = ("_client",)

    def __init__(self, client: "LatZero") -> None:
        self._client = client

    # ------------------------------------------------------------------
    # register
    # ------------------------------------------------------------------

    def register(
        self,
        fn: Optional[Callable] = None,
        *,
        name: Optional[str] = None,
        scale: bool = False,
        max_replicas: int = 10,
        group_id: Optional[str] = None,
        worker_kind: WorkerKind = WorkerKind.THREAD,
        min_workers: int = 1,
        max_workers: int = 10,
        max_queue_size: int = 128,
    ):
        """
        Register a callable as a named process.

        Supports::

            client.process.register(fn)
            client.process.register(fn, name="override", scale=True, max_replicas=5)
            client.process.register(fn, worker_kind=WorkerKind.PROCESS, min_workers=2)
            @client.process.register
            @client.process.register(name="override", worker_kind=WorkerKind.ADAPTIVE)
        """
        if fn is None:
            def decorator(f: Callable) -> Callable:
                self._do_register(
                    f, name or f.__name__,
                    scale=scale, max_replicas=max_replicas, group_id=group_id,
                    worker_kind=worker_kind, min_workers=min_workers, max_workers=max_workers,
                    max_queue_size=max_queue_size,
                )
                return f
            return decorator

        if callable(fn):
            self._do_register(
                fn, name or fn.__name__,
                scale=scale, max_replicas=max_replicas, group_id=group_id,
                worker_kind=worker_kind, min_workers=min_workers, max_workers=max_workers,
                max_queue_size=max_queue_size,
            )
            return fn

        raise TypeError("register() expects a callable as the first argument")

    def _do_register(
        self,
        fn: Callable,
        process_name: str,
        scale: bool = False,
        max_replicas: int = 10,
        group_id: Optional[str] = None,
        worker_kind: WorkerKind = WorkerKind.THREAD,
        min_workers: int = 1,
        max_workers: int = 10,
        max_queue_size: int = 128,
    ) -> None:
        if not process_name:
            raise ValueError(
                "Cannot infer process name from an anonymous/lambda function. "
                "Pass name= explicitly:  client.process.register(fn, name='my_proc')"
            )

        _validate_callback(fn)
        client = self._client
        payload: dict = {
            "process_name": process_name,
            "worker_kind": worker_kind.value,
            "min_workers": min_workers,
            "max_workers": max_workers,
        }
        if scale:
            payload["scale"] = True
            payload["max_replicas"] = max_replicas
        if group_id:
            payload["group_id"] = group_id

        deadline = client._deadline(5.0)
        if not client._lifecycle_lock.acquire(timeout=client._remaining(deadline)):
            raise ServerTimeoutError("Timed out waiting to register a handler")
        try:
            client._check_connected()
            with client._state_lock:
                generation = client._generation
                rm = client._replica_manager
                if rm is None:
                    from .server_client import ReplicaManager
                    rm = ReplicaManager(client)
                    client._replica_manager = rm
                compound_key = f"{client._client_id}:{process_name}"
                old_fn = client._processes.get(process_name)
                old_handlers = client._event_handlers.get(compound_key)
            # The replacement is ready to admit calls before it is advertised.
            try:
                previous = rm.setup_pool(process_name, fn, worker_kind, min_workers,
                                         max_workers, max_queue_size)
            except BaseException:
                with client._state_lock:
                    if old_fn is None and not rm.get_all_metrics() and client._replica_manager is rm:
                        client._replica_manager = None
                raise
            try:
                with client._state_lock:
                    if client._disconnected or client._generation != generation:
                        raise PoolDisconnectedError("Connection changed while preparing a handler")
                    client._processes[process_name] = fn
                    client._event_handlers[compound_key] = [fn]
                client._start_metrics_push()
                client._request("register_process", payload=payload, deadline=deadline)
            except BaseException as exc:
                if isinstance(exc, ServerTimeoutError):
                    # Advertising may have succeeded; closing removes uncertain registrations.
                    client._close_connection("Handler registration timed out", deadline=deadline)
                with client._state_lock:
                    same_generation = not client._disconnected and client._generation == generation
                    if same_generation:
                        if old_fn is None:
                            client._processes.pop(process_name, None)
                        else:
                            client._processes[process_name] = old_fn
                        if old_handlers is None:
                            client._event_handlers.pop(compound_key, None)
                        else:
                            client._event_handlers[compound_key] = old_handlers
                if same_generation:
                    rm.restore_pool(process_name, previous)
                    if previous is not None:
                        previous.resume()
                    with client._state_lock:
                        if previous is None and not rm.get_all_metrics() and client._replica_manager is rm:
                            client._replica_manager = None
                else:
                    rm.destroy_pool(process_name, timeout=max(0.0, deadline - time.monotonic()))
                    if previous is not None:
                        rm.retire_pool(previous, timeout=max(0.0, deadline - time.monotonic()))
                raise
            if previous is not None:
                rm.retire_pool(previous, timeout=min(0.5, max(0.0, deadline - time.monotonic())))
        finally:
            client._lifecycle_lock.release()

    # ------------------------------------------------------------------
    # unregister
    # ------------------------------------------------------------------

    def unregister(self, name: str) -> None:
        """Unregister a process by its short (unqualified) name."""
        client = self._client
        deadline = client._deadline(5.0)
        if not client._lifecycle_lock.acquire(timeout=client._remaining(deadline)):
            raise ServerTimeoutError("Timed out waiting to unregister a handler")
        try:
            client._check_connected()
            rm = client._replica_manager
            compound_key = f"{client._client_id}:{name}"
            pool = rm.get_pool(compound_key) if rm is not None else None
            if pool is not None:
                pool.pause()
            try:
                client._request("unregister_process", payload={"process_name": name}, deadline=deadline)
            except BaseException as exc:
                if isinstance(exc, ServerTimeoutError):
                    client._close_connection("Handler unregistration timed out", deadline=deadline)
                elif pool is not None:
                    pool.resume()
                raise
            with client._state_lock:
                client._processes.pop(name, None)
                client._event_handlers.pop(compound_key, None)
            if rm is not None:
                rm.destroy_pool(name, timeout=max(0.0, deadline - time.monotonic()))
        finally:
            client._lifecycle_lock.release()

    # ------------------------------------------------------------------
    # call
    # ------------------------------------------------------------------

    def call(
        self,
        process_id: str,
        response_to: Optional[str] = None,
        _timeout: float = 5.0,
        **data: Any,
    ) -> Any:
        """
        Call a registered process.

        * ``process_id`` contains ``:`` → direct targeting (full ID).
        * ``process_id`` has no ``:``   → short-name; server picks a client
          via round-robin and routes to it.

        * ``response_to`` omitted  → blocks and returns the result.
        * Explicit third-party ``response_to`` returns acceptance metadata;
          that recipient receives the correlated ``app_result`` push.
        * ``response_to`` equal to this client still returns the terminal value.
        """
        return self._client._call_remote("call_process", {
            "process_id": process_id,
            "data": data,
            "response_to": response_to,
            "timeout": _timeout,
        }, _timeout, response_to)

    # ------------------------------------------------------------------
    # broadcast
    # ------------------------------------------------------------------

    def broadcast(
        self,
        process_name: str,
        response_to: Optional[str] = None,
        **data: Any,
    ) -> List[str]:
        """
        Broadcast to every process registered under the given short name.

        Returns the list of ``process_id`` strings that were invoked.
        """
        _ensure_jsonable(data)
        reply = self._client._request(
            "broadcast_process",
            payload={
                "process_name": process_name,
                "data": data,
                "response_to": response_to,
            },
        )
        return list((reply.get("payload") or {}).get("targets", []))

    # ------------------------------------------------------------------
    # list
    # ------------------------------------------------------------------

    def list(self, pattern: Optional[str] = None) -> Dict[str, Any]:
        """
        List all registered processes in the pool.

        Returns a dict mapping ``process_id → { client_id, worker_kind,
        worker_count, queue_depth, ... }``.
        """
        reply = self._client._request(
            "list_processes",
            payload={"pattern": pattern},
        )
        return dict((reply.get("payload") or {}).get("processes", {}))


def _ensure_jsonable(value: Any) -> None:
    import json
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise TypeError("Process data must be JSON-serializable") from exc
