"""
Server-backed LatZero client for the local TCP server mode.
"""

import ipaddress
import json
import logging
import math
import queue
import select
import socket
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from .process_proxy import ProcessProxy
from .worker import (
    IncomingWorkerPool,
    WorkerKind,
    _application_error,
    _call_sync,
    _default_send_result,
    _json_result_value,
    _validate_callback,
)
from .utils.exceptions import (
    AuthenticationError,
    PoolDisconnectedError,
    ServerConnectionError,
    ServerProtocolError,
    ServerTimeoutError,
)


_logger = logging.getLogger(__name__)


class _PoolRedirect(Exception):
    """Internal join/switch outcome, never an RPC retry instruction."""

    def __init__(self, metadata: dict) -> None:
        super().__init__("Pool owner redirect")
        self.metadata = metadata
        self.manager = None


def _ensure_jsonable(value: Any) -> None:
    """Raise when a server-mode value cannot be encoded as JSON."""
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise TypeError("Server mode only supports JSON-serializable values") from exc


class _CallbackExecutor:
    """Directly consumed bounded callback queue, without an executor backlog."""

    def __init__(self, workers: int, capacity: int, client_id: str) -> None:
        self._condition = threading.Condition()
        self._jobs = queue.Queue(maxsize=capacity)
        self._closed = False
        self._threads: List[threading.Thread] = []
        try:
            for index in range(workers):
                thread = threading.Thread(target=self._run, daemon=True,
                                          name=f"latzero-callback-{client_id}-{index}")
                thread.start()
                self._threads.append(thread)
        except BaseException:
            self.stop()
            raise

    def submit(self, callback: Callable, *args) -> bool:
        with self._condition:
            if self._closed:
                return False
            try:
                self._jobs.put_nowait((callback, args))
            except queue.Full:
                return False
            self._condition.notify()
            return True

    def _run(self) -> None:
        while True:
            with self._condition:
                while self._jobs.empty() and not self._closed:
                    self._condition.wait()
                if self._jobs.empty():
                    return
                callback, args = self._jobs.get_nowait()
            try:
                _call_sync(callback, *args)
            except BaseException:
                _logger.debug("Daemon callback failed", exc_info=True)
            finally:
                self._jobs.task_done()
                del callback, args

    def stop(self, timeout: float = 0.5, final_callback: Optional[Callable] = None) -> None:
        deadline = time.monotonic() + max(0.0, timeout)
        with self._condition:
            if not self._closed:
                self._closed = True
                while not self._jobs.empty():
                    self._jobs.get_nowait()
                    self._jobs.task_done()
                if final_callback is not None:
                    self._jobs.put_nowait((final_callback, ()))
                self._condition.notify_all()
        for thread in self._threads:
            if thread is not threading.current_thread():
                thread.join(timeout=max(0.0, deadline - time.monotonic()))


class LatZero:
    """
    Server-backed LatZero client.

    Usage:
        client = LatZero("latzero://client-1", pool="alpha")
        client.set("key", {"value": 1}, persistent=True)
    """

    __slots__ = (
        "_client_id",
        "_pool_name",
        "_auth_token",
        "_host",
        "_port",
        "_transport_endpoint",
        "_transport_generation",
        "_transport_stop",
        "_max_redirect_hops",
        "_sock",
        "_reader",
        "_send_lock",
        "_state_lock",
        "_state_changed",
        "_lifecycle_lock",
        "_generation",
        "_closed_event",
        "_closing",
        "_switch_target",
        "_callbacks",
        "_max_pending",
        "_max_frame_bytes",
        "_pending",
        "_pending_kinds",
        "_receiver_thread",
        "_running",
        "_disconnected",
        "_dispatch_enabled",
        "_hooks",
        "_event_handlers",
        "_processes",
        "_replica_manager",
        "_retired_pools",
        "_metrics_push_thread",
        "process",
    )

    def __init__(
        self,
        dsn: str,
        pool: str,
        auth_token: Optional[str] = None,
        host: str = "127.0.0.1",
        port: int = 14130,
        timeout: float = 5.0,
        *,
        callback_workers: int = 4,
        callback_queue_size: int = 128,
        max_pending_requests: int = 256,
        max_frame_bytes: int = 1024 * 1024,
        max_redirect_hops: int = 4,
    ):
        parsed = urlparse(dsn)
        if parsed.scheme != "latzero" or not parsed.netloc:
            raise ValueError("DSN must look like latzero://client-id")
        for name, value in (("callback_workers", callback_workers),
                            ("callback_queue_size", callback_queue_size),
                            ("max_pending_requests", max_pending_requests),
                            ("max_frame_bytes", max_frame_bytes)):
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        if (not isinstance(max_redirect_hops, int) or isinstance(max_redirect_hops, bool)
                or not 0 <= max_redirect_hops <= 4):
            raise ValueError("max_redirect_hops must be an integer between 0 and 4")

        self._client_id = parsed.netloc
        self._pool_name = pool
        self._auth_token = auth_token
        self._host = host
        self._port = port
        self._transport_endpoint = (host, port)
        self._transport_generation = 0
        self._transport_stop = threading.Event()
        self._max_redirect_hops = max_redirect_hops
        self._sock = None
        self._reader = None
        self._send_lock = threading.RLock()
        self._state_lock = threading.RLock()
        self._state_changed = threading.Condition(self._state_lock)
        self._lifecycle_lock = threading.RLock()
        self._generation = 0
        self._closed_event = threading.Event()
        self._closing = False
        self._switch_target = None
        self._max_pending = max_pending_requests
        self._max_frame_bytes = max_frame_bytes
        self._pending: Dict[str, "queue.Queue[dict]"] = {}
        self._pending_kinds: Dict[str, Tuple[str, int, str]] = {}
        self._receiver_thread = None
        self._running = False
        self._disconnected = False
        self._dispatch_enabled = True
        self._hooks: Dict[str, List[Callable]] = {}
        self._event_handlers: Dict[str, List[Callable]] = {}
        self._processes: Dict[str, Callable] = {}
        self._replica_manager: Optional["ReplicaManager"] = None
        self._retired_pools: List[IncomingWorkerPool] = []
        self._metrics_push_thread: Optional[threading.Thread] = None
        self.process = ProcessProxy(self)
        self._callbacks = _CallbackExecutor(callback_workers, callback_queue_size, self._client_id)
        try:
            self._connect(timeout=timeout)
        except BaseException:
            self._close_connection("Client handshake failed")
            raise
        if self._hooks.get("on_connect"):
            self._callbacks.submit(self._emit, "on_connect", self._pool_name)

    def _connect(self, timeout: float = 5.0) -> None:
        deadline = self._deadline(timeout)
        with self._lifecycle_lock:
            try:
                self._establish_pool(self._pool_name, self._auth_token,
                                     (self._host, self._port), deadline)
            except BaseException:
                self._close_connection("Client handshake failed", deadline=deadline)
                raise

    def _open_transport(self, endpoint: Tuple[str, int], deadline: float) -> None:
        self._remaining(deadline)
        with self._state_lock:
            if self._disconnected:
                raise PoolDisconnectedError("Client is disconnected")
            if self._sock is not None:
                raise ServerConnectionError("A client transport is already open")
            previous = self._receiver_thread
        if previous is not None and previous is not threading.current_thread():
            previous.join(timeout=self._remaining(deadline))
        sock = None
        try:
            hosts = ["127.0.0.1", "::1"] if endpoint[0].lower() == "localhost" else [endpoint[0]]
            for index, host in enumerate(hosts):
                try:
                    sock = socket.create_connection((host, endpoint[1]), timeout=self._remaining(deadline))
                    break
                except OSError:
                    if index == len(hosts) - 1:
                        raise
            sock.setblocking(False)
            if not self._send_lock.acquire(timeout=self._remaining(deadline)):
                raise ServerTimeoutError("Timed out installing the client transport")
            try:
                with self._state_lock:
                    if self._disconnected:
                        raise PoolDisconnectedError("Client is disconnected")
                    self._sock = sock
                    peer = sock.getpeername()
                    self._transport_endpoint = (peer[0], peer[1])
                    self._transport_generation += 1
                    transport_generation = self._transport_generation
                    self._transport_stop = threading.Event()
                    stop = self._transport_stop
                    self._running = True
                    self._closing = True
            finally:
                self._send_lock.release()
        except OSError as exc:
            if sock is not None:
                sock.close()
            raise ServerConnectionError(
                f"Could not connect to latzero server at {endpoint[0]}:{endpoint[1]}"
            ) from exc
        except BaseException:
            if sock is not None:
                sock.close()
            raise

        self._receiver_thread = threading.Thread(
            target=self._receiver_loop,
            args=(sock, transport_generation, stop),
            daemon=True,
            name=f"latzero-server-client-{self._client_id}",
        )
        self._receiver_thread.start()

    def _establish_pool(self, pool: str, auth_token: Optional[str], endpoint: Tuple[str, int],
                        deadline: float, redirect: Optional[_PoolRedirect] = None) -> None:
        visited = {self._endpoint_key(endpoint, pool)}
        hops = 0
        routing = None
        while True:
            if redirect is not None:
                if redirect.manager is not None:
                    redirect.manager.destroy_all(timeout=0)
                metadata = redirect.metadata
                current_routing = tuple(metadata[name] for name in (
                    "cluster_id", "pod_count", "router_host", "router_port", "router_ws_port"))
                if routing is not None and current_routing != routing:
                    raise ServerProtocolError("Pool redirect routing metadata changed")
                routing = current_routing
                target = (redirect.metadata["host"], redirect.metadata["port"])
                key = self._endpoint_key(target, pool)
                if hops >= self._max_redirect_hops:
                    raise ServerProtocolError("Pool redirect hop limit exceeded")
                if key in visited:
                    raise ServerProtocolError("Pool redirect cycle detected")
                visited.add(key)
                hops += 1
                endpoint = target
            self._open_transport(endpoint, deadline)
            visited.add(self._endpoint_key(self._transport_endpoint, pool))
            capabilities = ["pool_redirect_v1"] if self._max_redirect_hops else []
            self._request("hello", pool=pool,
                          payload={"client_id": self._client_id, "capabilities": capabilities},
                          deadline=deadline, allow_closing=True)
            try:
                self._join_pool(pool, auth_token, deadline=deadline, allow_closing=True)
            except _PoolRedirect as exc:
                redirect = exc
            else:
                return

    @staticmethod
    def _endpoint_key(endpoint: Tuple[str, int], pool: str) -> tuple:
        host, port = endpoint
        try:
            host = str(ipaddress.ip_address(host))
        except ValueError:
            pass
        return host, port, pool

    def _validate_redirect(self, message: dict, pool: str) -> dict:
        def loopback(host, allow_localhost=False):
            if not isinstance(host, str) or "%" in host:
                return False
            if allow_localhost and host.lower() == "localhost":
                return True
            try:
                address = ipaddress.ip_address(host)
            except ValueError:
                return False
            # Python 3.8 versions accepted ambiguous leading-zero IPv4 forms.
            return address.is_loopback and (address.version != 4 or str(address) == host)

        def port(value):
            return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 65535

        metadata = message.get("payload")
        fields = {"protocol", "host", "port", "ws_port", "pool", "pod_index", "pod_count",
                  "router_host", "router_port", "router_ws_port", "cluster_id"}
        if (not self._max_redirect_hops or not loopback(self._host, allow_localhost=True)
                or message.get("client_id") != self._client_id
                or not isinstance(pool, str) or not pool or message.get("pool") != pool
                or not isinstance(metadata, dict) or not fields.issubset(metadata)
                or metadata.get("protocol") != "pool_redirect_v1"
                or metadata.get("pool") != pool
                or not loopback(metadata.get("host")) or not port(metadata.get("port"))
                or not loopback(metadata.get("router_host")) or not port(metadata.get("router_port"))
                or any(metadata.get(name) is not None and not port(metadata[name])
                       for name in ("ws_port", "router_ws_port"))
                or not isinstance(metadata.get("pod_count"), int)
                or isinstance(metadata.get("pod_count"), bool) or metadata["pod_count"] < 1
                or not isinstance(metadata.get("pod_index"), int)
                or isinstance(metadata.get("pod_index"), bool)
                or not 0 <= metadata["pod_index"] < metadata["pod_count"]
                or not isinstance(metadata.get("cluster_id"), str) or not metadata["cluster_id"]):
            raise ServerProtocolError("Invalid or unsafe pool redirect")
        # Routing metadata is not copied into HELLO/JOIN or authentication errors.
        return {name: metadata[name] for name in fields}

    def _start_metrics_push(self) -> None:
        """Start a background thread that periodically sends worker metrics
        to the server and runs local auto-scaling checks."""
        with self._state_lock:
            self._check_connected()
            if self._metrics_push_thread is not None and self._metrics_push_thread.is_alive():
                return
            self._metrics_push_thread = threading.Thread(
                target=self._metrics_push_loop,
                daemon=True,
                name=f"latzero-metrics-push-{self._client_id}",
            )
            try:
                self._metrics_push_thread.start()
            except BaseException:
                self._metrics_push_thread = None
                raise

    def _metrics_push_loop(self) -> None:
        """
        Every ~1 second:
          1. Run local auto-scaling on each worker pool.
          2. Push aggregate metrics to the server (``worker_metrics``).
        """
        while not self._closed_event.wait(1.0):
            try:
                with self._state_lock:
                    if self._closing or self._disconnected:
                        continue
                    manager = self._replica_manager
                    generation = self._generation
                    pool_name = self._pool_name
                if manager is not None:
                    manager.check_local_autoscale()
                    metrics = manager.get_all_metrics()
                    if metrics:
                        try:
                            self._request(
                                "worker_metrics",
                                pool=pool_name,
                                payload={"metrics": metrics},
                                timeout=2.0,
                                expected_generation=generation,
                            )
                        except Exception:
                            pass
            except Exception:
                pass

    def _join_pool(self, pool: str, auth_token: Optional[str], timeout: float = 5.0,
                    deadline: Optional[float] = None, allow_closing: bool = False) -> None:
        self._request(
            "join_pool",
            pool=pool,
            payload={
                "client_id": self._client_id,
                "pool": pool,
                "auth_token": auth_token,
            },
            timeout=timeout,
            deadline=deadline,
            allow_closing=allow_closing,
        )
        self._pool_name = pool
        self._auth_token = auth_token

    def __enter__(self) -> "LatZero":
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
        self.disconnect()
        return False

    def __del__(self):
        if not getattr(self, "_disconnected", True):
            try:
                self.disconnect()
            except Exception:
                pass

    @property
    def pool_name(self) -> str:
        return self._pool_name

    @property
    def client_id(self) -> str:
        return self._client_id

    @property
    def max_redirect_hops(self) -> int:
        """Constructor-only local pod redirect limit; zero disables redirects."""
        return self._max_redirect_hops

    def _check_connected(self) -> None:
        with self._state_lock:
            if self._disconnected or not self._running or self._sock is None:
                raise PoolDisconnectedError("Client is disconnected")

    def _next_request_id(self) -> str:
        return str(uuid.uuid4())

    @staticmethod
    def _deadline(timeout: float) -> float:
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be a positive finite number of seconds")
        return time.monotonic() + timeout

    @staticmethod
    def _remaining(deadline: float) -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ServerTimeoutError("Request deadline expired")
        return remaining

    def _send_message(self, message: dict, deadline: Optional[float] = None,
                       generation: Optional[int] = None, worker_context=None) -> bool:
        if deadline is None:
            deadline = self._deadline(5.0)
        encoded = (json.dumps(message, separators=(",", ":"), ensure_ascii=True,
                              allow_nan=False) + "\n").encode("utf-8")
        if len(encoded) > self._max_frame_bytes:
            raise ServerProtocolError("Outgoing frame exceeds max_frame_bytes")
        if generation is not None and message.get("type") == "app_result":
            while True:
                with self._state_changed:
                    while generation == self._generation and self._closing and not self._disconnected:
                        self._state_changed.wait(timeout=self._remaining(deadline))
                    if generation != self._generation or self._disconnected:
                        return False
                    if worker_context is not None and not worker_context.active:
                        return False
                if not self._send_lock.acquire(timeout=min(0.1, self._remaining(deadline))):
                    continue
                with self._state_lock:
                    if self._closing:
                        self._send_lock.release()
                        continue
                break
        elif not self._send_lock.acquire(timeout=self._remaining(deadline)):
            raise ServerTimeoutError("Timed out waiting to send a server request")
        failed = None
        transport_generation = None
        try:
            with self._state_lock:
                if generation is not None and generation != self._generation:
                    return False
                if worker_context is not None and not worker_context.active:
                    return False
                if (generation is not None and self._closing
                        and message.get("type") not in {"hello", "join_pool", "switch_pool", "leave_pool", "app_result"}):
                    raise PoolDisconnectedError("Client is changing pools or disconnecting")
                self._check_connected()
                sock = self._sock
                transport_generation = self._transport_generation
            view = memoryview(encoded)
            while view:
                try:
                    if self._closed_event.is_set():
                        raise PoolDisconnectedError("Client is disconnected")
                    with self._state_lock:
                        if transport_generation != self._transport_generation:
                            if len(view) != len(encoded):
                                raise OSError("Transport changed during a partial send")
                            return False
                    _, writable, exceptional = select.select([], [sock], [sock],
                                                               min(0.1, self._remaining(deadline)))
                    if exceptional:
                        raise OSError("Socket failed while sending")
                    if not writable:
                        continue
                    with self._state_lock:
                        if ((generation is not None and generation != self._generation)
                                or (worker_context is not None and not worker_context.active)):
                            if len(view) != len(encoded):
                                raise OSError("Pool generation changed during a partial send")
                            return False
                        written = sock.send(view)
                    if written == 0:
                        raise OSError("Socket closed while sending")
                    view = view[written:]
                except (BlockingIOError, InterruptedError):
                    continue
        except ServerTimeoutError as exc:
            failed = exc
            raise
        except (OSError, ValueError) as exc:
            failed = exc
            raise ServerConnectionError("Connection failed while sending a server request") from exc
        finally:
            self._send_lock.release()
            if failed is not None:
                # A partially sent frame must never be reused on this connection.
                self._close_connection("Connection failed while sending", deadline=deadline,
                                       transport_generation=transport_generation)
        return True

    def _new_pending(self, allow_closing: bool = False, *, msg_type: str = "",
                     pool: Optional[str] = None,
                     expected_generation: Optional[int] = None) -> Tuple[str, "queue.Queue[dict]", int, str]:
        with self._state_lock:
            self._check_connected()
            if expected_generation is not None and expected_generation != self._generation:
                raise PoolDisconnectedError("Connection changed before request admission")
            if self._closing and not allow_closing:
                raise PoolDisconnectedError("Client is changing pools or disconnecting")
            if len(self._pending) >= self._max_pending:
                raise ServerProtocolError("Too many pending server requests")
            request_id = self._next_request_id()
            pending: "queue.Queue[dict]" = queue.Queue(maxsize=4)
            self._pending[request_id] = pending
            self._pending_kinds[request_id] = (msg_type, self._transport_generation,
                                               pool if pool is not None else self._pool_name)
            return request_id, pending, self._generation, self._pool_name

    def _remove_pending(self, request_id: str) -> None:
        with self._state_lock:
            self._pending.pop(request_id, None)
            self._pending_kinds.pop(request_id, None)

    def _request(
        self,
        msg_type: str,
        payload: Optional[dict] = None,
        pool: Optional[str] = None,
        timeout: float = 5.0,
        *,
        deadline: Optional[float] = None,
        allow_closing: bool = False,
        expected_generation: Optional[int] = None,
    ) -> dict:
        if deadline is None:
            deadline = self._deadline(timeout)
        request_id, pending, generation, current_pool = self._new_pending(
            allow_closing, msg_type=msg_type, pool=pool, expected_generation=expected_generation)
        try:
            if msg_type in {"join_pool", "switch_pool"}:
                with self._state_lock:
                    self._switch_target = (request_id, pool, (payload or {}).get("auth_token"))
            if not self._send_message({
                "type": msg_type,
                "request_id": request_id,
                "client_id": self._client_id,
                "pool": pool if pool is not None else current_pool,
                "payload": payload or {},
            }, deadline=deadline, generation=generation):
                raise PoolDisconnectedError("Request belongs to an old pool generation")
            return self._wait_for_message(request_id, expected_types={"ack"},
                                          deadline=deadline, pending=pending)
        finally:
            self._remove_pending(request_id)
            if msg_type in {"join_pool", "switch_pool"}:
                with self._state_lock:
                    if self._switch_target is not None and self._switch_target[0] == request_id:
                        self._switch_target = None

    def _wait_for_message(self, request_id: str, timeout: float = 5.0,
                          expected_types: Optional[set] = None, *,
                          deadline: Optional[float] = None,
                          pending: Optional["queue.Queue[dict]"] = None) -> dict:
        if pending is None:
            with self._state_lock:
                pending = self._pending.get(request_id)
        if pending is None:
            raise ServerProtocolError(f"Unknown pending request: {request_id}")
        if deadline is None:
            deadline = self._deadline(timeout)
        expected_types = expected_types or {"ack"}

        while True:
            try:
                reply = pending.get(timeout=self._remaining(deadline))
            except queue.Empty as exc:
                raise ServerTimeoutError(f"Timed out waiting for server response: {request_id}") from exc

            if isinstance(reply, _PoolRedirect):
                raise reply
            if reply.get("type") == "error":
                self._raise_server_error(reply)
            if reply.get("type") in expected_types:
                return reply

    def _raise_server_error(self, message: dict) -> None:
        payload = message.get("payload") or {}
        code = payload.get("code", "server_error")
        text = payload.get("message", "Unknown server error")
        if code == "auth_failed":
            raise AuthenticationError(text)
        if code == "connection_closed":
            raise PoolDisconnectedError(text)
        if code == "timeout":
            raise ServerTimeoutError(text)
        raise ServerProtocolError(f"{code}: {text}")

    def _receiver_loop(self, sock, transport_generation: int, stop: threading.Event) -> None:
        buffer = bytearray()
        try:
            while not stop.is_set():
                try:
                    readable, _, exceptional = select.select([sock], [], [sock], 0.2)
                    if exceptional:
                        break
                    if not readable:
                        continue
                    raw = sock.recv(65536)
                except (BlockingIOError, InterruptedError):
                    continue
                except (OSError, ValueError):
                    break
                if not raw:
                    break
                buffer.extend(raw)
                del raw
                while True:
                    end = buffer.find(b"\n")
                    if end < 0:
                        if len(buffer) > self._max_frame_bytes:
                            raise ServerProtocolError("Incoming frame exceeds max_frame_bytes")
                        break
                    if end + 1 > self._max_frame_bytes:
                        raise ServerProtocolError("Incoming frame exceeds max_frame_bytes")
                    frame = bytes(buffer[:end])
                    del buffer[:end + 1]
                    message = json.loads(frame.decode("utf-8"))
                    if (not isinstance(message, dict) or not isinstance(message.get("type"), str)
                            or (message.get("payload") is not None and not isinstance(message["payload"], dict))
                            or (message.get("request_id") is not None and not isinstance(message["request_id"], str))):
                        raise ServerProtocolError("Invalid server message")
                    request_id = message.get("request_id")
                    with self._state_lock:
                        if (transport_generation != self._transport_generation
                                or self._sock is not sock or self._disconnected):
                            return
                        pending_queue = self._pending.get(request_id) if request_id else None
                        pending_kind = self._pending_kinds.get(request_id)
                        if message["type"] == "redirect":
                            if (pending_queue is None or pending_kind is None
                                    or pending_kind[0] not in {"join_pool", "switch_pool"}
                                    or pending_kind[1] != transport_generation):
                                raise ServerProtocolError("Unexpected pool redirect")
                            redirect = _PoolRedirect(self._validate_redirect(message, pending_kind[2]))
                        if (message["type"] == "ack" and pending_kind is not None
                                and pending_kind[0] in {"join_pool", "switch_pool"}
                                and pending_kind[1] == transport_generation
                                and self._switch_target is not None
                                and self._switch_target[0] == request_id):
                            # Commit affinity before reading frames following the switch ACK.
                            if self._pool_name != self._switch_target[1]:
                                self._generation += 1
                                self._replica_manager = None
                                for name in self._processes:
                                    self._event_handlers.pop(f"{self._client_id}:{name}", None)
                                self._processes.clear()
                                self._fail_pending("Pool membership changed", keep=request_id)
                            self._pool_name = self._switch_target[1]
                            self._auth_token = self._switch_target[2]
                            self._closing = False
                            self._state_changed.notify_all()
                        generation = self._generation
                        current_pool = self._pool_name
                    if message["type"] == "redirect":
                        redirect.manager = self._detach_transport("Pool owner redirected", keep=request_id,
                                                                  transport_generation=transport_generation)
                        pending_queue.put_nowait(redirect)
                        return
                    if (pending_queue is not None and
                            (message["type"] in {"ack", "error"}
                             or (message["type"] == "app_result" and pending_kind is not None
                                 and pending_kind[0] in {"", "call_app", "call_process"}))):
                        pending_queue.put_nowait(message)
                    elif message["type"] not in {"ack", "error"}:
                        self._dispatch_message(message, generation, current_pool)
                    del message, frame, pending_queue
        except Exception:
            _logger.debug("Daemon receive loop failed", exc_info=True)
        finally:
            self._close_connection("Connection to latzero server was closed",
                                   transport_generation=transport_generation)

    def _detach_transport(self, reason: str, keep: str, transport_generation: int):
        """Seal a redirected socket without stopping the client's callback executor."""
        with self._state_lock:
            if self._disconnected or transport_generation != self._transport_generation:
                return None
            self._running = False
            self._closing = True
            self._generation += 1
            self._transport_generation += 1
            self._transport_stop.set()
            manager, self._replica_manager = self._replica_manager, None
            if manager is not None:
                with manager._lock:
                    pools = list(manager._pools.values())
                for pool in pools:
                    pool._ctx.active = False
                    if pool not in self._retired_pools:
                        self._retired_pools.append(pool)
            for name in self._processes:
                self._event_handlers.pop(f"{self._client_id}:{name}", None)
            self._processes.clear()
            self._fail_pending(reason, keep=keep)
            self._state_changed.notify_all()
        with self._send_lock:
            sock, self._sock = self._sock, None
            self._shutdown_socket(sock)
        return manager

    @staticmethod
    def _shutdown_socket(sock) -> None:
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass

    def _dispatch_message(self, message: dict, generation: Optional[int] = None,
                          pool_name: Optional[str] = None) -> None:
        """Reader-side admission only; no user callback or socket write here."""
        with self._state_lock:
            if generation is None:
                generation = self._generation
            if pool_name is None:
                pool_name = self._pool_name
            if generation != self._generation or self._closing or not self._dispatch_enabled:
                return
            manager = self._replica_manager
        incoming_pool = message.get("pool") or pool_name
        if incoming_pool != pool_name:
            return
        if message.get("type") == "call_app" and manager is not None:
            payload = message.get("payload") or {}
            pool = manager.get_pool(payload.get("event", ""))
            with self._state_lock:
                if generation != self._generation or self._closing or self._disconnected:
                    return
                if pool is not None and pool.submit(message.get("request_id"), message.get("client_id", ""),
                                                    payload.get("data", {})):
                    return
            if pool is not None:
                error = {"type": "WorkerOverloadedError", "message": "Handler queue is full"}
                if self._callbacks.submit(self._send_application_result, message, None, error,
                                          generation, incoming_pool):
                    return
                raise ServerProtocolError("Callback queue is full")
        if not self._callbacks.submit(self._run_dispatch, message, generation, incoming_pool):
            # Notifications are not lossy: fail the connection if they cannot be admitted.
            raise ServerProtocolError("Callback queue is full")

    def _run_dispatch(self, message: dict, generation: int, pool_name: str) -> None:
        with self._state_lock:
            if generation != self._generation or self._closing or not self._dispatch_enabled:
                return

        msg_type = message.get("type")
        payload = message.get("payload") or {}

        if msg_type == "presence_update":
            self._emit("on_presence", payload, generation=generation)
            return

        if msg_type == "buffer_update":
            operation = payload.get("operation")
            entry = payload.get("entry") or {}
            key = payload.get("key")
            if operation == "delete":
                self._emit("on_delete", key, generation=generation)
            else:
                self._emit("on_update", key, entry.get("value"), generation=generation)
            self._emit("on_buffer_update", payload, generation=generation)
            return

        if msg_type == "emit_event":
            self._invoke_event_handlers(payload.get("event", ""), payload.get("data", {}),
                                        generation=generation)
            return

        if msg_type == "call_app":
            self._handle_incoming_app_call(message, payload, generation, pool_name)
            return

        if msg_type == "app_result":
            self._emit("on_app_result", payload, generation=generation)
            return

        if msg_type == "process_scale":
            action = payload.get("action")
            process_name = payload.get("process_name")
            count = payload.get("count", 1)
            if self._replica_manager is None:
                return
            if action == "up":
                self._replica_manager.scale_up(process_name, count)
            elif action == "down":
                self._replica_manager.scale_down(process_name, count)
            return

    def _handle_incoming_app_call(self, message: dict, payload: dict,
                                   generation: int, pool_name: str) -> None:
        """Execute fallback handlers on a callback worker, never the reader."""
        event = payload.get("event", "")
        data = payload.get("data", {})
        try:
            result = _json_result_value(self, message.get("request_id"), pool_name,
                                         self._invoke_event_handlers(event, data, expect_result=True,
                                                                     generation=generation))
        except BaseException as exc:
            self._send_application_result(message, None, _application_error(exc), generation, pool_name)
        else:
            self._send_application_result(message, result, None, generation, pool_name)

    def _send_application_result(self, message: dict, value: Any, error: Optional[dict],
                                  generation: int, pool_name: str) -> None:
        _default_send_result(self, message.get("request_id"), message.get("client_id", ""),
                             pool_name, value, error, generation)

    def _send_worker_result(self, message: dict, context, deadline: Optional[float] = None) -> bool:
        return self._send_message(message, generation=context.generation,
                                  deadline=deadline, worker_context=context)

    def _invoke_event_handlers(self, event: str, data: dict, expect_result: bool = False, *,
                                generation: Optional[int] = None):
        with self._state_lock:
            handlers = list(self._event_handlers.get(event, []))
        result = None
        for handler in handlers:
            with self._state_lock:
                if generation is not None and (generation != self._generation or self._closing):
                    break
            try:
                result = _call_sync(handler, **data)
            except BaseException:
                if expect_result:
                    raise
                _logger.debug("Daemon event handler failed", exc_info=True)
        if expect_result:
            return result
        return None

    def on(self, event: str, callback: Callable) -> None:
        _validate_callback(callback)
        with self._state_lock:
            self._hooks.setdefault(event, []).append(callback)

    def off(self, event: str, callback: Optional[Callable] = None) -> None:
        with self._state_lock:
            if event not in self._hooks:
                return
            if callback is None:
                del self._hooks[event]
            else:
                self._hooks[event] = [handler for handler in self._hooks[event] if handler != callback]

    def _emit(self, event: str, *args, generation: Optional[int] = None, **kwargs) -> None:
        with self._state_lock:
            callbacks = list(self._hooks.get(event, []))
        for callback in callbacks:
            with self._state_lock:
                if generation is not None and (generation != self._generation or self._closing):
                    break
            try:
                _call_sync(callback, *args, **kwargs)
            except BaseException:
                _logger.debug("Daemon lifecycle hook failed", exc_info=True)

    def switch_pool(self, pool: str, auth_token: Optional[str] = None, timeout: float = 5.0) -> None:
        deadline = self._deadline(timeout)
        if not self._lifecycle_lock.acquire(timeout=self._remaining(deadline)):
            raise ServerTimeoutError("Timed out waiting for a client lifecycle transition")
        manager = None
        try:
            self._check_connected()
            if pool == self._pool_name and auth_token == self._auth_token:
                return
            with self._state_lock:
                self._closing = True
                manager = self._replica_manager
                previous_pool = self._pool_name
                endpoint = self._transport_endpoint
            # Finish any frame already in progress before sending the switch.
            if not self._send_lock.acquire(timeout=self._remaining(deadline)):
                self._close_connection("Pool switch could not quiesce socket writes", deadline=deadline)
                raise ServerTimeoutError("Timed out quiescing socket writes")
            self._send_lock.release()
            if manager is not None:
                manager.pause_all()
            try:
                try:
                    self._request("switch_pool", pool=pool,
                                  payload={"client_id": self._client_id, "pool": pool,
                                           "auth_token": auth_token},
                                  deadline=deadline, allow_closing=True)
                except _PoolRedirect as redirect:
                    try:
                        self._establish_pool(pool, auth_token, endpoint, deadline, redirect)
                    except BaseException:
                        self._close_connection("Redirected pool switch failed", deadline=deadline)
                        raise
            except ServerTimeoutError:
                # A lost switch ACK leaves membership uncertain, so do not reuse the socket.
                self._close_connection("Pool switch timed out", deadline=deadline)
                raise
            except BaseException:
                if manager is not None and not self._disconnected:
                    manager.resume_all()
                raise
            else:
                if manager is not None:
                    if previous_pool == pool and self._replica_manager is manager:
                        manager.resume_all()
                    else:
                        manager.destroy_all(timeout=max(0.0, deadline - time.monotonic()))
        finally:
            if manager is not None and self._replica_manager is not manager:
                manager.destroy_all(timeout=0)
            with self._state_lock:
                self._closing = False
                self._state_changed.notify_all()
            self._lifecycle_lock.release()

    def _fail_pending(self, reason: str, keep: Optional[str] = None) -> None:
        with self._state_lock:
            pending = [(key, value) for key, value in self._pending.items() if key != keep]
            self._pending = {key: value for key, value in self._pending.items() if key == keep}
            self._pending_kinds = {key: value for key, value in self._pending_kinds.items() if key == keep}
        for _, inbox in pending:
            error = {"type": "error", "payload": {"code": "connection_closed", "message": reason}}
            try:
                inbox.put_nowait(error)
            except queue.Full:
                # Keep definitive replies received before EOF, with room for
                # a disconnect error if these were only duplicate ACKs.
                replies = {}
                while True:
                    try:
                        reply = inbox.get_nowait()
                        key = type(reply) if isinstance(reply, _PoolRedirect) else reply.get("type")
                        replies.setdefault(key, reply)
                    except queue.Empty:
                        break
                for reply in list(replies.values())[:3]:
                    inbox.put_nowait(reply)
                inbox.put_nowait(error)

    def _close_connection(self, reason: str, deadline: Optional[float] = None, *,
                           generation: Optional[int] = None,
                           transport_generation: Optional[int] = None) -> None:
        if deadline is None:
            deadline = time.monotonic() + 0.5
        with self._state_lock:
            if (self._disconnected
                    or (generation is not None and generation != self._generation)
                    or (transport_generation is not None and transport_generation != self._transport_generation)):
                return
            self._running = False
            self._disconnected = True
            self._closing = True
            self._generation += 1
            self._transport_generation += 1
            self._transport_stop.set()
            self._closed_event.set()
            self._state_changed.notify_all()
            manager = self._replica_manager
            self._replica_manager = None
            self._processes.clear()
            self._event_handlers.clear()
            pool_name = self._pool_name
            self._fail_pending(reason)
        # The writer observes _closed_event within one select slice; frames and
        # socket teardown are serialized by the same lock.
        with self._send_lock:
            sock, self._sock = self._sock, None
            self._shutdown_socket(sock)
        if manager is not None:
            manager.destroy_all(timeout=max(0.0, deadline - time.monotonic()))
        with self._state_lock:
            retired, self._retired_pools = self._retired_pools, []
        for pool in retired:
            pool.stop(timeout=max(0.0, deadline - time.monotonic()))
        self._callbacks.stop(timeout=max(0.0, deadline - time.monotonic()),
                             final_callback=lambda: self._emit("on_disconnect", pool_name))
        thread = self._metrics_push_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
        self._metrics_push_thread = None

    def disconnect(self) -> None:
        deadline = time.monotonic() + 1.0
        if not self._lifecycle_lock.acquire(timeout=self._remaining(deadline)):
            self._close_connection("Client disconnected", deadline=deadline)
            return
        try:
            if self._disconnected:
                return
            with self._state_lock:
                self._closing = True
            try:
                try:
                    self._request("leave_pool", payload={}, deadline=deadline, allow_closing=True)
                except Exception:
                    pass
            finally:
                self._close_connection("Client disconnected", deadline=deadline)
        finally:
            self._lifecycle_lock.release()
        thread = self._receiver_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=0.5)

    def set(
        self,
        key: str,
        value: Any,
        auto_clean: Optional[int] = None,
        persistent: bool = False,
    ) -> None:
        _ensure_jsonable(value)
        self._request(
            "set_buffer",
            payload={
                "key": key,
                "value": value,
                "ttl": auto_clean,
                "persistent": persistent,
            },
        )

    def get(self, key: str, default: Any = None) -> Any:
        reply = self._request("get_buffer", payload={"key": key})
        payload = reply.get("payload") or {}
        if not payload.get("exists"):
            return default
        entry = payload.get("entry") or {}
        return entry.get("value", default)

    def delete(self, key: str) -> bool:
        reply = self._request("delete_buffer", payload={"key": key})
        return bool((reply.get("payload") or {}).get("deleted"))

    def exists(self, key: str) -> bool:
        reply = self._request("get_buffer", payload={"key": key})
        return bool((reply.get("payload") or {}).get("exists"))

    def keys(self, pattern: Optional[str] = None) -> List[str]:
        reply = self._request("list_buffers", payload={"pattern": pattern})
        return list((reply.get("payload") or {}).get("keys", []))

    def clients(self) -> List[str]:
        reply = self._request("list_clients", payload={})
        return list((reply.get("payload") or {}).get("clients", []))

    def values(self, pattern: Optional[str] = None) -> List[Any]:
        return [self.get(key) for key in self.keys(pattern)]

    def items(self, pattern: Optional[str] = None) -> List[Tuple[str, Any]]:
        return [(key, self.get(key)) for key in self.keys(pattern)]

    def mset(self, data: dict, auto_clean: Optional[int] = None, persistent: bool = False) -> None:
        for key, value in data.items():
            self.set(key, value, auto_clean=auto_clean, persistent=persistent)

    def mget(self, keys: List[str]) -> Dict[str, Any]:
        return {key: self.get(key) for key in keys}

    def delete_many(self, keys: List[str]) -> int:
        deleted = 0
        for key in keys:
            if self.delete(key):
                deleted += 1
        return deleted

    def size(self) -> int:
        return len(self.keys())

    def stats(self) -> dict:
        return {
            "name": self._pool_name,
            "client_id": self._client_id,
            "server_mode": True,
            "key_count": self.size(),
        }

    def scan(self, cursor: int = 0, count: int = 100) -> Tuple[int, List[str]]:
        keys = self.keys()
        end = min(cursor + count, len(keys))
        next_cursor = end if end < len(keys) else 0
        return next_cursor, keys[cursor:end]

    def subscribe_buffer(self, key: str) -> None:
        self._request("subscribe_buffer", payload={"key": key})

    def unsubscribe_buffer(self, key: str) -> None:
        self._request("unsubscribe_buffer", payload={"key": key})

    def on_event(self, event: str, **options):
        def decorator(func: Callable) -> Callable:
            _validate_callback(func)
            with self._state_lock:
                self._event_handlers.setdefault(event, []).append(func)
            return func

        return decorator

    def emit_event(
        self,
        event: str,
        target_client_id: Optional[str] = None,
        response_to: Optional[str] = None,
        **data,
    ) -> None:
        _ensure_jsonable(data)
        self._request(
            "emit_event",
            payload={
                "event": event,
                "data": data,
                "target_client_id": target_client_id,
                "response_to": response_to,
            },
        )

    def call_event(
        self,
        event: str,
        target_client_id: Optional[str] = None,
        _timeout: float = 5.0,
        response_to: Optional[str] = None,
        **data,
    ):
        if not target_client_id:
            raise ValueError("Server mode call_event requires target_client_id")
        return self.call_app(
            target_client_id=target_client_id,
            event=event,
            timeout=_timeout,
            response_to=response_to,
            **data,
        )

    def call_app(
        self,
        target_client_id: str,
        event: str,
        timeout: float = 5.0,
        response_to: Optional[str] = None,
        **data,
    ):
        return self._call_remote("call_app", {
            "target_client_id": target_client_id,
            "event": event,
            "data": data,
            "response_to": response_to,
            "timeout": timeout,
        }, timeout, response_to)

    def _call_remote(self, msg_type: str, payload: dict, timeout: float,
                      response_to: Optional[str]):
        deadline = self._deadline(timeout)
        _ensure_jsonable(payload)
        request_id, pending, generation, pool_name = self._new_pending(msg_type=msg_type)
        try:
            if not self._send_message({"type": msg_type, "request_id": request_id,
                                       "client_id": self._client_id, "pool": pool_name,
                                       "payload": payload}, deadline=deadline, generation=generation):
                raise PoolDisconnectedError("Call belongs to an old pool generation")
            if response_to and response_to != self._client_id:
                while True:
                    ack = self._wait_for_message(request_id, expected_types={"ack"},
                                                 deadline=deadline, pending=pending)
                    metadata = ack.get("payload") or {}
                    # Legacy self-call result submission also has an ACK; it
                    # is not acceptance of the originating call.
                    if metadata.get("delivered") and not metadata.get("queued"):
                        continue
                    return dict(metadata, request_id=request_id)
            # Completion is sufficient even if a result precedes its ACK.
            result = self._wait_for_message(request_id, expected_types={"app_result"},
                                            deadline=deadline, pending=pending)
        finally:
            self._remove_pending(request_id)
        payload = result.get("payload") or {}
        if payload.get("error"):
            raise ServerProtocolError(str(payload["error"]))
        return payload.get("value")

    def emit_app(
        self,
        target_client_id: str,
        event: str,
        response_to: Optional[str] = None,
        **data,
    ) -> None:
        self.emit_event(
            event=event,
            target_client_id=target_client_id,
            response_to=response_to,
            **data,
        )

    def listen(self) -> None:
        self._dispatch_enabled = True

    def stop_events(self) -> None:
        self._dispatch_enabled = False

    def event_emitter(self, namespace: str = "") -> "ServerEventEmitter":
        return ServerEventEmitter(self, namespace)

    def namespace(self, prefix: str) -> "ServerNamespacedClient":
        return ServerNamespacedClient(self, prefix)


class ServerNamespacedClient:
    """Namespaced wrapper around the server-backed LatZero client."""

    __slots__ = ("_client", "_prefix")

    def __init__(self, client: LatZero, prefix: str):
        self._client = client
        self._prefix = prefix + ":"

    def _key(self, key: str) -> str:
        return self._prefix + key

    def set(
        self,
        key: str,
        value: Any,
        auto_clean: Optional[int] = None,
        persistent: bool = False,
    ) -> None:
        self._client.set(self._key(key), value, auto_clean=auto_clean, persistent=persistent)

    def get(self, key: str, default: Any = None) -> Any:
        return self._client.get(self._key(key), default)

    def delete(self, key: str) -> bool:
        return self._client.delete(self._key(key))

    def exists(self, key: str) -> bool:
        return self._client.exists(self._key(key))

    def keys(self, pattern: Optional[str] = None) -> List[str]:
        prefix = self._prefix + (pattern or "")
        keys = self._client.keys(prefix)
        return [key[len(self._prefix):] for key in keys if key.startswith(self._prefix)]

    def mset(self, data: dict, auto_clean: Optional[int] = None, persistent: bool = False) -> None:
        for key, value in data.items():
            self.set(key, value, auto_clean=auto_clean, persistent=persistent)

    def mget(self, keys: List[str]) -> Dict[str, Any]:
        return {key: self.get(key) for key in keys}

    def increment(self, key: str, delta: int = 1) -> int:
        current = self.get(key, 0)
        if not isinstance(current, (int, float)):
            raise TypeError(f"Cannot increment non-numeric value: {type(current)}")
        updated = current + delta
        self.set(key, updated)
        return updated

    def decrement(self, key: str, delta: int = 1) -> int:
        return self.increment(key, -delta)


class ServerEventEmitter:
    """Namespaced event emitter for the server-backed client."""

    __slots__ = ("_client", "_namespace")

    def __init__(self, client: LatZero, namespace: str = ""):
        self._client = client
        self._namespace = namespace

    def _event(self, event: str) -> str:
        if not self._namespace:
            return event
        return f"{self._namespace}:{event}"

    def on(self, event: str, **options):
        return self._client.on_event(self._event(event), **options)

    def emit(self, event: str, **data) -> None:
        self._client.emit_event(self._event(event), **data)

    def call(self, event: str, target_client_id: Optional[str] = None, _timeout: float = 5.0, **data):
        return self._client.call_event(
            self._event(event),
            target_client_id=target_client_id,
            _timeout=_timeout,
            **data,
        )


# ---------------------------------------------------------------------------
# ReplicaManager - local worker pools
# ---------------------------------------------------------------------------


class ReplicaManager:
    """
    Manages local ``IncomingWorkerPool`` instances for scalable registered
    processes. All backends run threads inside the current client, with
    no separate TCP connections or OS subprocesses.

    The server sends ``process_scale`` commands; this class translates
    them into ``IncomingWorkerPool.scale_up() / scale_down()`` calls.

    Pool lookups use the compound key ``"client_id:process_name"``
    (e.g. ``"worker-1:add"``) so that incoming ``call_app`` messages
    can be routed to the correct local worker pool.
    """

    __slots__ = ("_client", "_pools", "_lock")

    def __init__(self, client: "LatZero") -> None:
        self._client = client
        self._pools: Dict[str, "IncomingWorkerPool"] = {}
        self._lock = threading.Lock()

    def setup_pool(self, process_name: str, fn: Callable,
                    worker_kind: WorkerKind = WorkerKind.THREAD,
                    min_workers: int = 1,
                    max_workers: int = 10,
                    max_queue_size: int = 128) -> Optional[IncomingWorkerPool]:
        """
        Create an ``IncomingWorkerPool`` for the given process name and
        register it so incoming ``call_app`` messages are routed here.
        """
        compound_key = f"{self._client._client_id}:{process_name}"
        with self._client._state_lock:
            self._client._retired_pools = [pool for pool in self._client._retired_pools if pool.active_count]
            if any(pool._ctx.process_name == compound_key for pool in self._client._retired_pools):
                raise ServerProtocolError("Previous workers for this process are still running")
        pool = IncomingWorkerPool(
            client=self._client,
            fn=fn,
            process_name=compound_key,
            pool_name=self._client._pool_name,
            worker_kind=worker_kind,
            min_workers=min_workers,
            max_workers=max_workers,
            max_queue_size=max_queue_size,
        )
        with self._client._state_lock:
            if self._client._disconnected or pool._ctx.generation != self._client._generation:
                pool.stop(timeout=0)
                raise PoolDisconnectedError("Connection changed while preparing workers")
            with self._lock:
                previous = self._pools.get(compound_key)
                if previous is not None:
                    previous.pause()
                self._pools[compound_key] = pool
        return previous

    def restore_pool(self, process_name: str, previous: Optional[IncomingWorkerPool]) -> None:
        compound_key = f"{self._client._client_id}:{process_name}"
        with self._lock:
            replacement = self._pools.pop(compound_key, None)
            if previous is not None:
                self._pools[compound_key] = previous
        if replacement is not None:
            self.retire_pool(replacement)

    def retire_pool(self, pool: IncomingWorkerPool, timeout: float = 1.0) -> None:
        pool.stop(timeout=timeout)
        with self._client._state_lock:
            if pool.active_count and pool not in self._client._retired_pools:
                self._client._retired_pools.append(pool)

    def get_pool(self, compound_key: str) -> Optional["IncomingWorkerPool"]:
        """Look up a pool by its compound key (``client_id:process_name``)."""
        with self._lock:
            return self._pools.get(compound_key)

    def scale_up(self, process_name: str, count: int = 1) -> None:
        """Add workers to the pool for the given short process name."""
        compound_key = f"{self._client._client_id}:{process_name}"
        with self._lock:
            pool = self._pools.get(compound_key)
        if pool is not None:
            pool.scale_up(count)

    def scale_down(self, process_name: str, count: int = 1) -> None:
        """Remove workers from the pool for the given short process name."""
        compound_key = f"{self._client._client_id}:{process_name}"
        with self._lock:
            pool = self._pools.get(compound_key)
        if pool is not None:
            pool.scale_down(count)

    def destroy_pool(self, process_name: str, timeout: float = 1.0) -> None:
        """Stop and remove a pool by its short process name."""
        compound_key = f"{self._client._client_id}:{process_name}"
        with self._lock:
            pool = self._pools.pop(compound_key, None)
        if pool is not None:
            self.retire_pool(pool, timeout=timeout)

    def destroy_all(self, timeout: float = 1.0) -> None:
        """Stop every pool (called during parent disconnect)."""
        with self._lock:
            pools = dict(self._pools)
            self._pools.clear()
        deadline = time.monotonic() + max(0.0, timeout)
        for pool in pools.values():
            try:
                self.retire_pool(pool, timeout=max(0.0, deadline - time.monotonic()))
            except Exception:
                pass

    def pause_all(self) -> None:
        with self._lock:
            pools = list(self._pools.values())
        for pool in pools:
            pool.pause()

    def resume_all(self) -> None:
        with self._lock:
            pools = list(self._pools.values())
        for pool in pools:
            pool.resume()

    def get_all_metrics(self) -> List[dict]:
        """Aggregate metrics from every pool for the server push."""
        with self._lock:
            pools = list(self._pools.values())
        return [p.get_metrics() for p in pools]

    def check_local_autoscale(self) -> None:
        """Trigger local auto-scaling on every pool."""
        with self._lock:
            pools = list(self._pools.values())
        for p in pools:
            try:
                p.check_local_autoscale()
            except Exception:
                pass
