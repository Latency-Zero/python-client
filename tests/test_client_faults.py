"""Bounded raw-peer tests independent of the daemon's implementation."""

import json
import queue
import select
import socket
import threading
import time
import weakref
from contextlib import contextmanager

import pytest

from latzero import AuthenticationError, LatZero, PoolDisconnectedError, ServerConnectionError, ServerProtocolError, ServerTimeoutError


class Peer:
    def __init__(self, sock):
        self.sock = sock
        self.reader = sock.makefile("rb")
        self.send_lock = threading.Lock()

    def receive(self):
        raw = self.reader.readline()
        return json.loads(raw) if raw else None

    def send(self, msg_type, request_id=None, payload=None, pool="pool", **fields):
        message = dict(type=msg_type, request_id=request_id, payload=payload or {}, pool=pool, **fields)
        with self.send_lock:
            self.sock.sendall((json.dumps(message) + "\n").encode("utf-8"))

    def ack(self, message, payload=None):
        self.send("ack", message["request_id"], payload, message.get("pool"))

    def handshake(self):
        hello = self.receive()
        assert hello["type"] == "hello"
        self.ack(hello)
        join = self.receive()
        assert join["type"] == "join_pool"
        self.ack(join)

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()
        self.reader.close()


@contextmanager
def raw_server(handler):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    listener.settimeout(3)
    errors = queue.Queue()
    stopped = threading.Event()
    peers = []

    def run():
        peer = None
        try:
            sock, _ = listener.accept()
            sock.settimeout(3)
            peer = Peer(sock)
            peers.append(peer)
            handler(peer)
        except BaseException as exc:
            errors.put(exc)
        finally:
            if peer is not None:
                peer.close()
            stopped.set()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        yield listener.getsockname()[1]
    finally:
        listener.close()
        if not stopped.wait(3) and peers:
            peers[0].close()
        thread.join(timeout=1)
        assert not thread.is_alive(), "Raw peer did not stop"
        if not errors.empty():
            raise errors.get_nowait()


def test_nested_requests_and_callback_exceptions_do_not_block_receiver():
    dispatch = threading.Event()
    done = threading.Event()
    results = queue.Queue()

    def serve(peer):
        peer.handshake()
        assert dispatch.wait(1)
        peer.send("emit_event", payload={"event": "nested", "data": {}})
        nested = peer.receive()
        assert nested["type"] == "list_clients"
        peer.ack(nested, {"clients": ["nested-client"]})
        next_request = peer.receive()
        peer.ack(next_request, {"clients": ["nested-client"]})
        leave = peer.receive()
        peer.ack(leave)

    with raw_server(serve) as port:
        client = LatZero("latzero://nested-client", "pool", port=port, callback_workers=1)
        try:
            @client.on_event("nested")
            def broken():
                raise RuntimeError("Injected callback exception")

            @client.on_event("nested")
            def nested():
                results.put((client.clients(), threading.current_thread().name))
                done.set()

            dispatch.set()
            assert done.wait(1)
            value, thread_name = results.get(timeout=1)
            assert value == ["nested-client"]
            assert thread_name.startswith("latzero-callback-")
            assert client.clients() == ["nested-client"]
        finally:
            client.disconnect()


def test_slow_callback_does_not_hold_ack_or_completion():
    dispatch = threading.Event()
    started = threading.Event()
    release = threading.Event()

    def serve(peer):
        peer.handshake()
        assert dispatch.wait(1)
        peer.send("emit_event", payload={"event": "slow", "data": {}})
        request = peer.receive()
        peer.ack(request, {"clients": ["client"]})
        peer.ack(peer.receive())

    with raw_server(serve) as port:
        client = LatZero("latzero://client", "pool", port=port, callback_workers=1)
        try:
            @client.on_event("slow")
            def slow():
                started.set()
                assert release.wait(2)

            dispatch.set()
            assert started.wait(1)
            assert client._request("list_clients", timeout=0.3)["payload"]["clients"] == ["client"]
        finally:
            release.set()
            client.disconnect()


@pytest.mark.parametrize("call_kind", ["app", "process"])
@pytest.mark.parametrize("result_first", [False, True])
def test_terminal_calls_preserve_raw_values_with_either_ack_order(call_kind, result_first):
    value = {"value": 7, "error": {"raw": "not a transport error"}}

    def serve(peer):
        peer.handshake()
        request = peer.receive()
        if not result_first:
            peer.ack(request, {"queued": True})
        peer.send("app_result", request["request_id"], {"value": value, "error": None})
        if result_first:
            peer.ack(request, {"queued": True})
        peer.ack(peer.receive())

    with raw_server(serve) as port:
        client = LatZero("latzero://client", "pool", port=port)
        try:
            if call_kind == "app":
                assert client.call_app("client", "test", response_to="client", timeout=0.5) == value
            else:
                assert client.process.call("client:test", response_to="client", _timeout=0.5) == value
        finally:
            client.disconnect()


def test_send_lock_wait_uses_deadline_and_cleans_pending():
    hold = threading.Event()
    release = threading.Event()

    def serve(peer):
        peer.handshake()
        peer.ack(peer.receive())

    with raw_server(serve) as port:
        client = LatZero("latzero://client", "pool", port=port)

        def lock_writer():
            with client._send_lock:
                hold.set()
                assert release.wait(2)

        thread = threading.Thread(target=lock_writer)
        thread.start()
        try:
            assert hold.wait(1)
            before = time.monotonic()
            with pytest.raises(ServerTimeoutError):
                client._request("list_clients", timeout=0.1)
            assert time.monotonic() - before < 0.5
            assert not client._pending
            assert not client._disconnected
        finally:
            release.set()
            thread.join(timeout=1)
            client.disconnect()


def test_send_is_bounded_when_peer_stops_reading(monkeypatch):
    release = threading.Event()
    first_fragment = threading.Event()
    real_select = select.select

    class FragmentedSocket:
        def __init__(self, sock):
            self.sock = sock

        def send(self, value):
            written = self.sock.send(value[:64])
            first_fragment.set()
            return written

        def __getattr__(self, name):
            return getattr(self.sock, name)

    def blocked_after_fragment(readers, writers, errors, timeout):
        if writers and first_fragment.is_set():
            release.wait(timeout)
            return [], [], []
        return real_select(readers, writers, errors, timeout)

    def serve(peer):
        peer.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        peer.handshake()
        assert release.wait(2)

    with raw_server(serve) as port:
        client = LatZero("latzero://client", "pool", port=port, max_frame_bytes=8 * 1024 * 1024)
        try:
            client._sock = FragmentedSocket(client._sock)
            before = time.monotonic()
            with monkeypatch.context() as patch:
                patch.setattr("latzero.server_client.select.select", blocked_after_fragment)
                with pytest.raises(ServerTimeoutError):
                    client._request("set_buffer", {"value": "x" * 4096}, timeout=0.15)
            assert time.monotonic() - before < 0.6
            assert first_fragment.is_set()
            assert client._disconnected
            assert client._sock is None
            assert not client._pending
        finally:
            release.set()
            client.disconnect()


@pytest.mark.parametrize("failure", ["eof", "invalid_json", "invalid_message"])
def test_eof_and_parse_failures_release_waiters_and_workers(failure):
    dispatch = threading.Event()
    started = threading.Event()
    release = threading.Event()

    def serve(peer):
        peer.handshake()
        peer.ack(peer.receive(), {"registered": True})
        assert dispatch.wait(1)
        peer.send("call_app", "hop", {"event": "client:slow", "data": {}}, client_id="caller")
        assert started.wait(1)
        request = peer.receive()
        assert request["type"] == "list_clients"
        if failure == "invalid_json":
            peer.sock.sendall(b"not-json\n")
        elif failure == "invalid_message":
            peer.sock.sendall(b"[]\n")

    with raw_server(serve) as port:
        client = LatZero("latzero://client", "pool", port=port)
        try:
            @client.process.register
            def slow():
                started.set()
                assert release.wait(2)
                return "late"

            pool = client._replica_manager.get_pool("client:slow")
            workers = list(pool._backend._workers)
            dispatch.set()
            assert started.wait(1)
            with pytest.raises(PoolDisconnectedError):
                client._request("list_clients", timeout=0.5)
            assert client._closed_event.wait(1)
            release.set()
            for worker in workers:
                assert worker.exited.wait(1)
            client._receiver_thread.join(timeout=1)
            assert client._sock is None
            assert not client._pending
            assert client._replica_manager is None
        finally:
            release.set()
            client.disconnect()


def test_failed_handshake_closes_socket_and_callback_threads():
    closed = threading.Event()

    def serve(peer):
        hello = peer.receive()
        peer.send("error", hello["request_id"], {"code": "bad_hello", "message": "Rejected"})
        assert peer.receive() is None
        closed.set()

    with raw_server(serve) as port:
        with pytest.raises(ServerProtocolError, match="bad_hello"):
            LatZero("latzero://failed-handshake", "pool", port=port, timeout=0.5)
        assert closed.wait(1)
        assert not any(thread.name.startswith("latzero-callback-failed-handshake")
                       for thread in threading.enumerate())


def test_send_failure_closes_connection_and_clears_pending(monkeypatch):
    release = threading.Event()

    def serve(peer):
        peer.handshake()
        assert release.wait(2)

    with raw_server(serve) as port:
        client = LatZero("latzero://client", "pool", port=port)
        try:
            def fail_select(*args):
                raise OSError("Injected send failure")

            with monkeypatch.context() as patch:
                patch.setattr("latzero.server_client.select.select", fail_select)
                with pytest.raises((ServerConnectionError, PoolDisconnectedError)):
                    client._request("list_clients", timeout=0.3)
            assert client._disconnected
            assert not client._pending
        finally:
            release.set()
            client.disconnect()


def test_bounded_callback_admission_closes_instead_of_dropping_notifications():
    dispatch = threading.Event()
    started = threading.Event()
    release = threading.Event()
    overflow = threading.Event()

    def serve(peer):
        peer.handshake()
        assert dispatch.wait(1)
        peer.send("emit_event", payload={"event": "slow", "data": {}})
        assert started.wait(1)
        for _ in range(2):
            peer.send("emit_event", payload={"event": "slow", "data": {}})
        overflow.set()
        assert release.wait(2)

    with raw_server(serve) as port:
        client = LatZero("latzero://client", "pool", port=port,
                         callback_workers=1, callback_queue_size=1)
        try:
            @client.on_event("slow")
            def slow():
                started.set()
                assert release.wait(2)

            dispatch.set()
            assert overflow.wait(1)
            assert client._closed_event.wait(1)
            assert client._disconnected
        finally:
            release.set()
            client.disconnect()


@pytest.mark.parametrize("call_kind", ["app", "process"])
def test_third_party_calls_return_origin_acceptance_not_delivery_ack(call_kind):
    def serve(peer):
        peer.handshake()
        request = peer.receive()
        peer.ack(request, {"delivered": True})
        peer.ack(request, {"queued": True, "response_to": "recipient"})
        peer.ack(peer.receive())

    with raw_server(serve) as port:
        client = LatZero("latzero://client", "pool", port=port)
        try:
            if call_kind == "app":
                accepted = client.call_app("client", "test", response_to="recipient", timeout=0.5)
            else:
                accepted = client.process.call("client:test", response_to="recipient", _timeout=0.5)
            assert accepted["queued"]
            assert accepted["response_to"] == "recipient"
            assert accepted["request_id"]
        finally:
            client.disconnect()


def test_one_deadline_covers_send_ack_and_completion(monkeypatch):
    advance = threading.Event()
    from latzero import server_client

    class Clock:
        now = 100.0

        @classmethod
        def monotonic(cls):
            return cls.now

    def serve(peer):
        peer.handshake()
        request = peer.receive()
        peer.ack(request, {"queued": True})
        assert advance.wait(1)
        peer.send("app_result", request["request_id"], {"value": 42, "error": None})
        peer.ack(peer.receive())

    with raw_server(serve) as port:
        client = LatZero("latzero://client", "pool", port=port)
        original_send = LatZero._send_message
        original_wait = LatZero._wait_for_message

        def send(self, message, deadline=None, generation=None):
            sent = original_send(self, message, deadline, generation)
            if message["type"] == "call_app":
                Clock.now += 0.75
            return sent

        def wait(self, request_id, *args, **kwargs):
            self._pending[request_id].get(timeout=1)  # The acceptance ACK.
            Clock.now += 0.5
            advance.set()
            return original_wait(self, request_id, *args, **kwargs)

        try:
            with monkeypatch.context() as patch:
                patch.setattr(server_client, "time", Clock)
                patch.setattr(LatZero, "_send_message", send)
                patch.setattr(LatZero, "_wait_for_message", wait)
                with pytest.raises(ServerTimeoutError):
                    client.call_app("other", "work", timeout=1)
            assert not client._pending
        finally:
            advance.set()
            client.disconnect()


def test_registration_is_ready_before_advertising_and_replacement_rolls_back():
    responses = queue.Queue()
    ready = threading.Event()

    def serve(peer):
        peer.handshake()
        register = peer.receive()
        assert register["type"] == "register_process"
        peer.send("call_app", "early", {"event": "client:job", "data": {}}, client_id="caller")
        result = peer.receive()
        assert result["type"] == "app_result"
        responses.put(result)
        peer.ack(register, {"registered": True})
        peer.ack(result, {"delivered": True})
        rejected = peer.receive()
        assert rejected["type"] == "register_process"
        peer.send("error", rejected["request_id"], {"code": "registration_rejected", "message": "Rejected"})
        assert ready.wait(1)
        peer.send("call_app", "restored", {"event": "client:job", "data": {}}, client_id="caller")
        result = peer.receive()
        responses.put(result)
        peer.ack(result, {"delivered": True})
        leave = peer.receive()
        peer.ack(leave)

    with raw_server(serve) as port:
        client = LatZero("latzero://client", "pool", port=port)
        try:
            client.process.register(lambda: "old", name="job")
            assert responses.get(timeout=1)["payload"] == {"value": "old", "error": None}
            old_pool = client._replica_manager.get_pool("client:job")
            with pytest.raises(ServerProtocolError, match="registration_rejected"):
                client.process.register(lambda: "replacement", name="job")
            assert client._replica_manager.get_pool("client:job") is old_pool
            ready.set()
            assert responses.get(timeout=1)["payload"] == {"value": "old", "error": None}
        finally:
            ready.set()
            client.disconnect()


def test_reregistration_uses_new_function_and_stops_old_pool():
    ready = threading.Event()
    results = queue.Queue()

    def serve(peer):
        peer.handshake()
        for _ in range(2):
            peer.ack(peer.receive(), {"registered": True})
        assert ready.wait(1)
        peer.send("call_app", "updated", {"event": "client:job", "data": {}}, client_id="caller")
        result = peer.receive()
        results.put(result)
        peer.ack(result, {"delivered": True})
        peer.ack(peer.receive())

    with raw_server(serve) as port:
        client = LatZero("latzero://client", "pool", port=port)
        try:
            client.process.register(lambda: "old", name="job")
            old_pool = client._replica_manager.get_pool("client:job")
            client.process.register(lambda: "new", name="job")
            assert old_pool.active_count == 0
            assert client._replica_manager.get_pool("client:job") is not old_pool
            ready.set()
            assert results.get(timeout=1)["payload"] == {"value": "new", "error": None}
        finally:
            ready.set()
            client.disconnect()


@pytest.mark.parametrize("registered", [False, True])
def test_pool_switch_drops_late_worker_reply_and_clears_old_registration(registered):
    dispatch = threading.Event()
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    new_reply = threading.Event()

    def serve(peer):
        peer.handshake()
        if registered:
            peer.ack(peer.receive(), {"registered": True})
        assert dispatch.wait(1)
        event = "client:slow" if registered else "slow"
        peer.send("call_app", "old-hop", {"event": event, "data": {}}, client_id="caller")
        switch = peer.receive()
        assert switch["type"] == "switch_pool"
        peer.ack(switch)
        request = peer.receive()
        assert request["type"] == "list_clients", "A stale worker replied into the new pool"
        assert request["pool"] == "new-pool"
        peer.ack(request, {"clients": ["client"]})
        new_reply.set()
        peer.ack(peer.receive())

    with raw_server(serve) as port:
        client = LatZero("latzero://client", "pool", port=port)
        try:
            def slow():
                started.set()
                try:
                    assert release.wait(2)
                    return "late"
                finally:
                    finished.set()

            if registered:
                client.process.register(slow)
            else:
                client.on_event("slow")(slow)
            dispatch.set()
            assert started.wait(1)
            client.switch_pool("new-pool", timeout=0.4)
            assert client.pool_name == "new-pool"
            assert client._replica_manager is None
            assert not client._processes
            assert "client:slow" not in client._event_handlers
            release.set()
            assert finished.wait(1)
            assert client.clients() == ["client"]
            assert new_reply.wait(1)
        finally:
            release.set()
            client.disconnect()


def test_rejected_pool_switch_resumes_existing_workers():
    dispatched = threading.Event()

    def serve(peer):
        peer.handshake()
        peer.ack(peer.receive(), {"registered": True})
        switch = peer.receive()
        peer.send("error", switch["request_id"], {"code": "auth_failed", "message": "Wrong token"})
        call = peer.receive()
        peer.send("call_app", "original", {"event": "client:job", "data": {}}, client_id="caller")
        result = peer.receive()
        peer.send("app_result", call["request_id"], result["payload"])
        peer.ack(call, {"queued": True})
        peer.ack(peer.receive())
        dispatched.set()

    with raw_server(serve) as port:
        client = LatZero("latzero://client", "pool", port=port)
        try:
            client.process.register(lambda: "old", name="job")
            with pytest.raises(AuthenticationError, match="Wrong token"):
                client.switch_pool("protected", auth_token="wrong", timeout=0.5)
            assert client.pool_name == "pool"
            assert client.process.call("client:job", _timeout=0.5) == "old"
        finally:
            client.disconnect()
        assert dispatched.wait(1)


def test_return_finishing_during_rejected_switch_is_not_lost():
    dispatch = threading.Event()
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    result_received = threading.Event()

    def serve(peer):
        peer.handshake()
        peer.ack(peer.receive(), {"registered": True})
        assert dispatch.wait(1)
        peer.send("call_app", "old-hop", {"event": "client:job", "data": {}}, client_id="caller")
        switch = peer.receive()
        assert switch["type"] == "switch_pool"
        release.set()
        assert finished.wait(1)
        peer.send("error", switch["request_id"], {"code": "auth_failed", "message": "Rejected"})
        result = peer.receive()
        assert result["type"] == "app_result"
        assert result["request_id"] == "old-hop"
        assert result["pool"] == "pool"
        assert result["payload"] == {"value": "retained", "error": None}
        result_received.set()
        peer.ack(peer.receive())

    with raw_server(serve) as port:
        client = LatZero("latzero://client", "pool", port=port)
        try:
            def job():
                started.set()
                assert release.wait(2)
                finished.set()
                return "retained"

            client.process.register(job, max_workers=1)
            dispatch.set()
            assert started.wait(1)
            with pytest.raises(AuthenticationError, match="Rejected"):
                client.switch_pool("other", timeout=0.5)
            assert result_received.wait(1)
        finally:
            release.set()
            client.disconnect()


def test_unregister_cancels_queued_work_and_suppresses_late_completion():
    dispatch = threading.Event()
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    queued = threading.Event()
    calls = []
    replies = queue.Queue()

    def serve(peer):
        peer.handshake()
        peer.ack(peer.receive(), {"registered": True})
        assert dispatch.wait(1)
        peer.send("call_app", "running", {"event": "client:job", "data": {"value": 1}}, client_id="caller")
        assert started.wait(1)
        peer.send("call_app", "queued", {"event": "client:job", "data": {"value": 2}}, client_id="caller")
        queued.set()
        unregister = peer.receive()
        assert unregister["type"] == "unregister_process"
        peer.ack(unregister)
        replies.put(peer.receive())
        replies.put(peer.receive())
        release.set()
        assert finished.wait(1)
        request = peer.receive()
        assert request["type"] == "list_clients", "Stopped handler sent a late completion"
        peer.ack(request, {"clients": ["client"]})
        peer.ack(peer.receive())

    with raw_server(serve) as port:
        client = LatZero("latzero://client", "pool", port=port)
        try:
            def job(value):
                calls.append(value)
                started.set()
                try:
                    assert release.wait(2)
                    return value
                finally:
                    finished.set()

            client.process.register(job, max_workers=1, max_queue_size=2)
            dispatch.set()
            assert started.wait(1)
            assert queued.wait(1)
            client.process.unregister("job")
            results = [replies.get(timeout=1), replies.get(timeout=1)]
            assert {result["request_id"] for result in results} == {"running", "queued"}
            assert all(result["payload"]["error"]["type"] == "WorkerStoppedError" for result in results)
            assert calls == [1]
            assert client.clients() == ["client"]
            assert "job" not in client._processes
        finally:
            release.set()
            client.disconnect()


def test_pending_admission_is_bounded_before_send():
    requested = threading.Event()
    release = threading.Event()
    failures = queue.Queue()

    def serve(peer):
        peer.handshake()
        request = peer.receive()
        requested.set()
        assert release.wait(1)
        peer.ack(request, {"clients": ["client"]})
        leave = peer.receive()
        assert leave["type"] == "leave_pool"
        peer.ack(leave)

    with raw_server(serve) as port:
        client = LatZero("latzero://client", "pool", port=port, max_pending_requests=1)

        def first_request():
            try:
                client._request("list_clients", timeout=1)
            except BaseException as exc:
                failures.put(exc)

        thread = threading.Thread(target=first_request)
        thread.start()
        try:
            assert requested.wait(1)
            with pytest.raises(ServerProtocolError, match="Too many pending"):
                client._request("list_clients", timeout=0.1)
            assert len(client._pending) == 1
        finally:
            release.set()
            thread.join(timeout=1)
            client.disconnect()
        assert failures.empty()


@pytest.mark.parametrize("kind", ["app", "process"])
def test_encoding_failure_is_application_error_and_next_call_still_works(kind):
    dispatch = threading.Event()
    completed = threading.Event()

    def serve(peer):
        peer.handshake()
        if kind == "process":
            peer.ack(peer.receive(), {"registered": True})
        assert dispatch.wait(1)
        event = "client:job" if kind == "process" else "job"
        for request_id, data in (("invalid", {"invalid": True}), ("valid", {"invalid": False})):
            peer.send("call_app", request_id, {"event": event, "data": data}, client_id="caller")
            result = peer.receive()
            assert result["request_id"] == request_id
            if request_id == "invalid":
                assert result["payload"]["value"] is None
                assert result["payload"]["error"]["type"] == "TypeError"
            else:
                assert result["payload"] == {"value": {"value": 4, "error": "raw"}, "error": None}
        completed.set()
        peer.ack(peer.receive())
        peer.ack(peer.receive())

    with raw_server(serve) as port:
        client = LatZero("latzero://client", "pool", port=port)
        try:
            def job(invalid):
                return object() if invalid else {"value": 4, "error": "raw"}

            if kind == "process":
                client.process.register(job)
            else:
                client.on_event("job")(job)
            dispatch.set()
            assert completed.wait(1)
            # A protocol barrier follows both result transmissions.
            assert client._request("list_clients", timeout=1)["type"] == "ack"
        finally:
            client.disconnect()


def test_worker_preparation_failure_rolls_back_without_advertising(monkeypatch):
    def serve(peer):
        peer.handshake()
        leave = peer.receive()
        assert leave["type"] == "leave_pool"
        peer.ack(leave)

    with raw_server(serve) as port:
        client = LatZero("latzero://client", "pool", port=port)
        original_start = threading.Thread.start

        def fail_worker_start(thread):
            if thread.name.startswith("latzero-worker-"):
                raise RuntimeError("Injected worker startup fault")
            return original_start(thread)

        try:
            with monkeypatch.context() as patch:
                patch.setattr(threading.Thread, "start", fail_worker_start)
                with pytest.raises(RuntimeError, match="startup fault"):
                    client.process.register(lambda: 1, name="job")
            assert not client._processes
            assert "client:job" not in client._event_handlers
            assert client._replica_manager is None
        finally:
            client.disconnect()


def test_idle_callback_executor_releases_callback_arguments():
    from latzero.server_client import _CallbackExecutor

    class Argument:
        pass

    executor = _CallbackExecutor(1, 1, "release")
    freed = threading.Event()
    processed = threading.Event()
    value = Argument()
    reference = weakref.ref(value, lambda ref: freed.set())
    try:
        assert executor.submit(lambda argument: processed.set(), value)
        del value
        assert processed.wait(1)
        assert freed.wait(1)
        assert reference() is None
    finally:
        executor.stop()


def test_worker_queue_overload_returns_application_error_without_blocking_reader():
    dispatch = threading.Event()
    started = threading.Event()
    release = threading.Event()
    rejected = threading.Event()
    completed = threading.Event()
    received = queue.Queue()

    def serve(peer):
        peer.handshake()
        peer.ack(peer.receive(), {"registered": True})
        assert dispatch.wait(1)
        peer.send("call_app", "running", {"event": "client:job", "data": {"value": 1}}, client_id="caller")
        assert started.wait(1)
        for request_id, value in (("queued", 2), ("excess", 3)):
            peer.send("call_app", request_id, {"event": "client:job", "data": {"value": value}}, client_id="caller")
        result = peer.receive()
        assert result["request_id"] == "excess"
        assert result["payload"]["value"] is None
        assert result["payload"]["error"]["type"] == "WorkerOverloadedError"
        rejected.set()
        request = peer.receive()
        assert request["type"] == "list_clients"
        peer.ack(request, {"clients": ["client"]})
        assert release.wait(2)
        for _ in range(2):
            received.put(peer.receive())
        completed.set()
        peer.ack(peer.receive())

    with raw_server(serve) as port:
        client = LatZero("latzero://client", "pool", port=port)
        try:
            def job(value):
                if value == 1:
                    started.set()
                    assert release.wait(2)
                return value

            client.process.register(job, max_workers=1, max_queue_size=1)
            dispatch.set()
            assert rejected.wait(1)
            pool = client._replica_manager.get_pool("client:job")
            assert pool.running_count == 1
            assert pool.queue_depth == 1
            assert client._request("list_clients", timeout=0.5)["payload"]["clients"] == ["client"]
            release.set()
            assert completed.wait(1)
            results = [received.get(timeout=1), received.get(timeout=1)]
            assert {result["request_id"] for result in results} == {"running", "queued"}
            assert not client._disconnected
        finally:
            release.set()
            client.disconnect()


@pytest.mark.parametrize("reply_type", ["ack", "app_result"])
def test_eof_does_not_overwrite_already_received_terminal_reply(reply_type):
    def serve(peer):
        peer.handshake()
        request = peer.receive()
        payload = {"clients": ["client"]} if reply_type == "ack" else {"value": "complete", "error": None}
        peer.send(reply_type, request["request_id"], payload)

    with raw_server(serve) as port:
        client = LatZero("latzero://client", "pool", port=port)
        try:
            request_id, pending, generation, pool = client._new_pending()
            client._send_message({"type": "call_app", "request_id": request_id,
                                  "pool": pool, "payload": {}}, generation=generation)
            assert client._closed_event.wait(1)
            reply = client._wait_for_message(request_id, expected_types={reply_type}, timeout=0.5,
                                             pending=pending)
            assert reply["type"] == reply_type
        finally:
            client.disconnect()


def test_retired_handler_cannot_send_result_waiting_behind_writer(monkeypatch):
    dispatch = threading.Event()
    waiting = threading.Event()
    stopped = threading.Event()

    def serve(peer):
        peer.handshake()
        peer.ack(peer.receive(), {"registered": True})
        assert dispatch.wait(1)
        peer.send("call_app", "obsolete", {"event": "client:job", "data": {}}, client_id="caller")
        request = peer.receive()
        assert request["type"] == "list_clients", "Retired worker result escaped its generation fence"
        peer.ack(request, {"clients": ["client"]})
        peer.ack(peer.receive())

    original = LatZero._send_worker_result

    def send_worker_result(self, message, context, deadline=None):
        waiting.set()
        assert stopped.wait(1)
        return original(self, message, context, deadline)

    with raw_server(serve) as port:
        client = LatZero("latzero://client", "pool", port=port)
        try:
            client.process.register(lambda: "obsolete", name="job")
            pool = client._replica_manager.get_pool("client:job")
            workers = list(pool._backend._workers)
            with monkeypatch.context() as patch:
                patch.setattr(LatZero, "_send_worker_result", send_worker_result)
                with client._send_lock:
                    dispatch.set()
                    assert waiting.wait(1)
                    pool.stop(timeout=0)
                    stopped.set()
                for worker in workers:
                    assert worker.exited.wait(1)
            assert client.clients() == ["client"]
        finally:
            stopped.set()
            client.disconnect()


def test_repeated_replacement_is_rejected_until_previous_workers_exit():
    dispatch = threading.Event()
    started = threading.Event()
    release = threading.Event()
    canceled = threading.Event()

    def serve(peer):
        peer.handshake()
        peer.ack(peer.receive(), {"registered": True})
        assert dispatch.wait(1)
        peer.send("call_app", "old-work", {"event": "client:job", "data": {}}, client_id="caller")
        replacement = peer.receive()
        assert replacement["type"] == "register_process"
        peer.ack(replacement, {"registered": True})
        result = peer.receive()
        assert result["payload"]["error"]["type"] == "WorkerStoppedError"
        canceled.set()
        next_registration = peer.receive()
        assert next_registration["type"] == "register_process"
        peer.ack(next_registration, {"registered": True})
        peer.ack(peer.receive())

    with raw_server(serve) as port:
        client = LatZero("latzero://client", "pool", port=port)
        try:
            def job():
                started.set()
                assert release.wait(2)
                return "old"

            client.process.register(job, max_workers=1)
            old_pool = client._replica_manager.get_pool("client:job")
            workers = list(old_pool._backend._workers)
            dispatch.set()
            assert started.wait(1)
            client.process.register(lambda: "new", name="job", max_workers=1)
            assert canceled.wait(1)
            with pytest.raises(ServerProtocolError, match="Previous workers"):
                client.process.register(lambda: "too-soon", name="job", max_workers=1)
            assert len(client._retired_pools) == 1
            release.set()
            for worker in workers:
                assert worker.exited.wait(1)
            client.process.register(lambda: "after-exit", name="job", max_workers=1)
            assert not client._retired_pools
        finally:
            release.set()
            client.disconnect()


def test_callback_coroutines_rejected_without_registration_side_effects():
    def serve(peer):
        peer.handshake()
        request = peer.receive()
        assert request["type"] == "leave_pool"
        peer.ack(request)

    async def callback(**data):
        return data

    with raw_server(serve) as port:
        client = LatZero("latzero://client", "pool", port=port)
        try:
            for register in (lambda: client.on("on_update", callback),
                             lambda: client.on_event("test")(callback),
                             lambda: client.process.register(callback)):
                with pytest.raises(TypeError, match="Coroutine callbacks"):
                    register()
            assert not client._processes
            assert client._replica_manager is None
        finally:
            client.disconnect()
