"""Pool-affine TCP redirects, with isolated ports and explicit wire barriers."""

import json
import queue
import socket
import threading
from contextlib import ExitStack

import pytest

from latzero import (
    AsyncLatZero,
    AuthenticationError,
    LatZero,
    PoolDisconnectedError,
    ServerConnectionError,
    ServerProtocolError,
    ServerTimeoutError,
)
from latzero import server_client
from tests.test_client_faults import raw_server


def hello(peer):
    request = peer.receive()
    assert request["type"] == "hello"
    assert request["payload"] == {"client_id": request["client_id"],
                                  "capabilities": ["pool_redirect_v1"]}
    peer.ack(request)
    return request


def redirect_message(request, owner_port, router_tcp_port, **changes):
    payload = {
        "protocol": "pool_redirect_v1",
        "host": "127.0.0.1",
        "port": owner_port,
        "ws_port": None,
        "pool": request["pool"],
        "pod_index": 1,
        "pod_count": 2,
        "router_host": "127.0.0.1",
        "router_port": router_tcp_port,
        "router_ws_port": None,
        "cluster_id": "isolated-test-cluster",
    }
    payload.update(changes)
    return dict(type="redirect", request_id=request["request_id"],
                client_id=request["client_id"], pool=request["pool"], payload=payload)


def send_redirect(peer, request, owner_port, router_tcp_port, **changes):
    message = redirect_message(request, owner_port, router_tcp_port, **changes)
    peer.send(message.pop("type"), **message)


def finish(peer):
    request = peer.receive()
    assert request["type"] == "leave_pool"
    peer.ack(request)


def capture_client(monkeypatch):
    clients = []
    original = LatZero._connect

    def connect(self, timeout=5.0):
        clients.append(self)
        return original(self, timeout)

    monkeypatch.setattr(LatZero, "_connect", connect)
    return clients


def assert_closed(client):
    assert client._disconnected
    client._receiver_thread.join(timeout=1)
    assert not client._receiver_thread.is_alive()
    assert client._sock is None
    assert not client._pending
    assert not client._pending_kinds
    for thread in client._callbacks._threads:
        thread.join(timeout=1)
        assert not thread.is_alive()


@pytest.mark.parametrize("entry_host", ["127.0.0.1", "localhost"])
def test_router_join_changes_only_transport_and_preserves_client_auth(entry_host):
    ports = {}
    joined = []
    router_closed = threading.Event()

    def router(peer):
        hello(peer)
        request = peer.receive()
        assert request["type"] == "join_pool"
        joined.append(request)
        send_redirect(peer, request, ports["owner"], ports["router"])
        assert peer.receive() is None
        router_closed.set()

    def owner(peer):
        hello(peer)
        request = peer.receive()
        assert request["type"] == "join_pool"
        joined.append(request)
        peer.ack(request)
        request = peer.receive()
        assert request["type"] == "get_buffer"
        peer.ack(request, {"exists": True, "entry": {"value": "on-owner"}})
        finish(peer)

    with raw_server(owner) as ports["owner"], raw_server(router) as ports["router"]:
        client = LatZero("latzero://redirect-client", "pool", "secret",
                         host=entry_host, port=ports["router"], timeout=1)
        try:
            assert router_closed.wait(1)
            assert client.get("key") == "on-owner"
            assert client._host == entry_host
            assert client._port == ports["router"]
            assert client._transport_endpoint == ("127.0.0.1", ports["owner"])
            assert client._sock.getpeername()[1] == ports["owner"]
            assert client.pool_name == "pool"
            assert client.client_id == "redirect-client"
            assert client._auth_token == "secret"
            assert len(joined) == 2
            assert joined[0]["payload"] == joined[1]["payload"]
            assert joined[1]["payload"] == {"client_id": "redirect-client", "pool": "pool",
                                             "auth_token": "secret"}
            assert joined[0]["request_id"] != joined[1]["request_id"]
            assert not client._pending
        finally:
            client.disconnect()


def test_switch_redirect_uses_join_with_new_auth_and_clears_registrations():
    ports = {}
    old_closed = threading.Event()
    received = []

    def old_owner(peer):
        peer.handshake()
        register = peer.receive()
        assert register["type"] == "register_process"
        peer.ack(register)
        request = peer.receive()
        assert request["type"] == "switch_pool"
        assert request["pool"] == "new"
        assert request["payload"]["auth_token"] == "new-secret"
        send_redirect(peer, request, ports["new"], ports["old"])
        assert peer.receive() is None
        old_closed.set()

    def new_owner(peer):
        hello(peer)
        request = peer.receive()
        assert request["type"] == "join_pool"
        assert request["pool"] == "new"
        assert request["client_id"] == "switcher"
        assert request["payload"] == {"client_id": "switcher", "pool": "new",
                                       "auth_token": "new-secret"}
        peer.ack(request)
        request = peer.receive()
        received.append(request)
        assert request["type"] == "list_clients"
        peer.ack(request, {"clients": ["switcher"]})
        finish(peer)

    with raw_server(new_owner) as ports["new"], raw_server(old_owner) as ports["old"]:
        client = LatZero("latzero://switcher", "old", "old-secret", port=ports["old"])
        try:
            client.process.register(lambda: 1, name="job")
            manager = client._replica_manager
            pool = manager.get_pool("switcher:job")
            client.switch_pool("new", "new-secret", timeout=1)
            assert old_closed.wait(1)
            assert client.pool_name == "new"
            assert client._auth_token == "new-secret"
            assert client._replica_manager is None
            assert not client._processes
            assert "switcher:job" not in client._event_handlers
            assert pool.active_count == 0
            assert client._port == ports["old"]
            assert client.clients() == ["switcher"]
            assert len(received) == 1
        finally:
            client.disconnect()


@pytest.mark.parametrize("operation", ["join", "switch"])
def test_same_pool_ack_keeps_workers_generation_and_pending_routes(operation):
    result = queue.Queue()

    def serve(peer):
        peer.handshake()
        peer.ack(peer.receive())
        request = peer.receive()
        assert request["type"] == ("join_pool" if operation == "join" else "switch_pool")
        peer.ack(request)
        peer.send("call_app", "retained-hop", {"event": "client:job", "data": {}}, client_id="caller")
        reply = peer.receive()
        assert reply["type"] == "app_result"
        result.put(reply)
        finish(peer)

    with raw_server(serve) as port:
        client = LatZero("latzero://client", "pool", port=port)
        try:
            client.process.register(lambda: "retained", name="job")
            manager = client._replica_manager
            pool = manager.get_pool("client:job")
            generation = client._generation
            request_id, pending, _, _ = client._new_pending()
            if operation == "join":
                client._join_pool("pool", None, timeout=1)
            else:
                client.switch_pool("pool", "new-token", timeout=1)
            assert client._generation == generation
            assert client._replica_manager is manager
            assert manager.get_pool("client:job") is pool
            assert client._pending[request_id] is pending
            client._remove_pending(request_id)
            assert result.get(timeout=1)["payload"] == {"value": "retained", "error": None}
        finally:
            client.disconnect()


def test_same_owner_switch_keeps_socket_and_existing_wire_path():
    observed = []

    def serve(peer):
        peer.handshake()
        request = peer.receive()
        observed.append(request["type"])
        assert request["type"] == "switch_pool"
        peer.ack(request)
        request = peer.receive()
        observed.append(request["type"])
        assert request["pool"] == "new"
        peer.ack(request, {"clients": ["client"]})
        finish(peer)

    with raw_server(serve) as port:
        client = LatZero("latzero://client", "old", port=port)
        try:
            sock = client._sock
            transport_generation = client._transport_generation
            client.switch_pool("new", timeout=1)
            assert client._sock is sock
            assert client._transport_generation == transport_generation
            assert client.clients() == ["client"]
            assert observed == ["switch_pool", "list_clients"]
        finally:
            client.disconnect()


def test_redirect_cycle_stops_without_revisiting_entry(monkeypatch):
    clients = capture_client(monkeypatch)
    ports = {}
    calls = []

    def first(peer):
        hello(peer)
        request = peer.receive()
        calls.append("first")
        send_redirect(peer, request, ports["second"], ports["first"])

    def second(peer):
        hello(peer)
        request = peer.receive()
        calls.append("second")
        send_redirect(peer, request, ports["first"], ports["first"])

    with raw_server(first) as ports["first"], raw_server(second) as ports["second"]:
        with pytest.raises(ServerProtocolError, match="cycle"):
            LatZero("latzero://cycle", "pool", port=ports["first"], timeout=1)
        assert calls == ["first", "second"]
        assert_closed(clients[0])


@pytest.mark.parametrize("limit", [1, 4])
def test_redirect_hop_limit_bounds_unique_endpoints(monkeypatch, limit):
    clients = capture_client(monkeypatch)
    ports = []
    visited = []

    def handler(index):
        def serve(peer):
            hello(peer)
            request = peer.receive()
            visited.append(index)
            target = ports[index + 1] if index + 1 < len(ports) else 65000
            send_redirect(peer, request, target, ports[0])
        return serve

    with ExitStack() as stack:
        for index in range(limit + 1):
            ports.append(stack.enter_context(raw_server(handler(index))))
        with pytest.raises(ServerProtocolError, match="hop limit"):
            LatZero("latzero://hops", "pool", port=ports[0], timeout=2,
                    max_redirect_hops=limit)
        assert visited == list(range(limit + 1))
        assert_closed(clients[0])


@pytest.mark.parametrize("field,value", [
    ("protocol", "pool_redirect_v2"), ("protocol", None),
    ("host", "localhost"), ("host", "192.0.2.1"), ("host", "0.0.0.0"),
    ("host", "127.0.0.1.example"), ("host", "127.000.0.1"), ("host", "::1%scope"),
    ("port", 0), ("port", 65536), ("port", True), ("port", "1234"), ("port", 1.5),
    ("pool", "other"), ("pool", None), ("pool", 123),
    ("ws_port", True), ("router_host", "example.com"), ("router_port", False),
    ("router_ws_port", -1), ("pod_index", True), ("pod_index", 2),
    ("pod_count", 0), ("cluster_id", None),
])
def test_malformed_or_unsafe_redirect_never_opens_another_socket(monkeypatch, field, value):
    clients = capture_client(monkeypatch)
    connections = []
    original = socket.create_connection

    def connect(address, *args, **kwargs):
        connections.append(address)
        return original(address, *args, **kwargs)

    monkeypatch.setattr(server_client.socket, "create_connection", connect)

    def serve(peer):
        hello(peer)
        request = peer.receive()
        send_redirect(peer, request, 65000, peer.sock.getsockname()[1], **{field: value})
        assert peer.receive() is None

    with raw_server(serve) as port:
        with pytest.raises((ServerProtocolError, PoolDisconnectedError)):
            LatZero("latzero://invalid", "pool", port=port, timeout=1)
        assert connections == [("127.0.0.1", port)]
        assert_closed(clients[0])


@pytest.mark.parametrize("field,value", [("client_id", "other"), ("pool", "other"),
                                         ("request_id", "unsolicited"), ("request_id", None),
                                         ("type", "not-redirect")])
def test_redirect_envelope_correlation_is_required(monkeypatch, field, value):
    clients = capture_client(monkeypatch)

    def serve(peer):
        hello(peer)
        request = peer.receive()
        message = redirect_message(request, 65000, peer.sock.getsockname()[1])
        message[field] = value
        peer.send(message.pop("type"), **message)

    with raw_server(serve) as port:
        with pytest.raises((ServerProtocolError, PoolDisconnectedError, ServerTimeoutError)):
            LatZero("latzero://correlation", "pool", port=port, timeout=0.5)
        assert_closed(clients[0])


@pytest.mark.parametrize("kind", ["call_app", "call_process", "set_buffer", "hello"])
def test_non_membership_redirect_is_not_retried_or_published(monkeypatch, kind):
    clients = capture_client(monkeypatch)
    requests = []
    hooks = []

    def serve(peer):
        if kind != "hello":
            peer.handshake()
        request = peer.receive()
        requests.append(request)
        assert request["type"] == kind
        send_redirect(peer, request, 65000, peer.sock.getsockname()[1])
        assert peer.receive() is None

    with raw_server(serve) as port:
        if kind == "hello":
            with pytest.raises((ServerProtocolError, PoolDisconnectedError)):
                LatZero("latzero://bogus", "pool", port=port, timeout=1)
        else:
            client = LatZero("latzero://bogus", "pool", port=port)
            client.on("on_app_result", hooks.append)
            try:
                with pytest.raises((ServerProtocolError, PoolDisconnectedError)):
                    if kind == "call_app":
                        client.call_app("worker", "effect", timeout=1)
                    elif kind == "call_process":
                        client.process.call("worker:effect", _timeout=1)
                    else:
                        client.set("effect", 1)
            finally:
                client.disconnect()
        assert len(requests) == 1
        assert hooks == []
        assert_closed(clients[0])


def test_remote_entry_cannot_be_redirected_to_localhost(monkeypatch):
    clients = capture_client(monkeypatch)
    calls = []
    original = socket.create_connection

    def connect(address, *args, **kwargs):
        calls.append(address)
        return original(("127.0.0.1", address[1]), *args, **kwargs)

    monkeypatch.setattr(server_client.socket, "create_connection", connect)

    def serve(peer):
        hello(peer)
        request = peer.receive()
        send_redirect(peer, request, 65000, peer.sock.getsockname()[1])

    with raw_server(serve) as port:
        with pytest.raises((ServerProtocolError, PoolDisconnectedError)):
            LatZero("latzero://remote", "pool", host="remote.example", port=port, timeout=1)
        assert calls == [("remote.example", port)]
        assert_closed(clients[0])


def test_owner_auth_denial_is_terminal_without_router_retry(monkeypatch):
    clients = capture_client(monkeypatch)
    ports = {}
    requests = []

    def router(peer):
        hello(peer)
        request = peer.receive()
        requests.append(request)
        send_redirect(peer, request, ports["owner"], ports["router"])

    def owner(peer):
        hello(peer)
        request = peer.receive()
        requests.append(request)
        assert request["payload"]["auth_token"] == "denied-secret"
        peer.send("error", request["request_id"], {"code": "auth_failed", "message": "Owner denied"})
        assert peer.receive() is None

    with raw_server(owner) as ports["owner"], raw_server(router) as ports["router"]:
        with pytest.raises(AuthenticationError, match="Owner denied") as failure:
            LatZero("latzero://denied", "pool", "denied-secret", port=ports["router"], timeout=1)
        assert "denied-secret" not in str(failure.value)
        assert len(requests) == 2
        assert_closed(clients[0])


@pytest.mark.parametrize("stage", ["hello", "join"])
def test_redirect_owner_eof_cleans_every_generation(monkeypatch, stage):
    clients = capture_client(monkeypatch)
    ports = {}
    receiver_threads = []
    original = LatZero._open_transport

    def open_transport(self, endpoint, deadline):
        original(self, endpoint, deadline)
        receiver_threads.append(self._receiver_thread)

    monkeypatch.setattr(LatZero, "_open_transport", open_transport)

    def router(peer):
        hello(peer)
        request = peer.receive()
        send_redirect(peer, request, ports["owner"], ports["router"])

    def owner(peer):
        if stage == "hello":
            assert peer.receive()["type"] == "hello"
        else:
            hello(peer)
            assert peer.receive()["type"] == "join_pool"

    with raw_server(owner) as ports["owner"], raw_server(router) as ports["router"]:
        with pytest.raises((PoolDisconnectedError, ServerConnectionError)):
            LatZero("latzero://eof-owner", "pool", port=ports["router"], timeout=1)
        assert len(receiver_threads) == 2
        assert_closed(clients[0])
        for thread in receiver_threads:
            thread.join(timeout=1)
            assert not thread.is_alive()


@pytest.mark.parametrize("operation", ["connect", "switch"])
def test_original_deadline_is_shared_by_all_hops(monkeypatch, operation):
    clients = capture_client(monkeypatch)
    ports = {}
    deadlines = []
    created = []
    original_request = LatZero._request
    original_connect = socket.create_connection

    class Clock:
        now = 100.0

        @classmethod
        def monotonic(cls):
            return cls.now

    def request(self, msg_type, *args, **kwargs):
        if operation == "connect" or msg_type in {"switch_pool", "hello", "join_pool"}:
            deadlines.append(kwargs.get("deadline"))
        try:
            return original_request(self, msg_type, *args, **kwargs)
        finally:
            if msg_type in {"hello", "join_pool", "switch_pool"}:
                Clock.now += 0.35

    def connect(address, *args, **kwargs):
        created.append((address, kwargs["timeout"]))
        return original_connect(address, *args, **kwargs)

    def router(peer):
        peer.handshake() if operation == "switch" else hello(peer)
        request = peer.receive()
        assert request["type"] == ("switch_pool" if operation == "switch" else "join_pool")
        send_redirect(peer, request, ports["owner"], ports["router"])

    def owner(peer):
        hello(peer)
        # No JOIN can be sent after the original deadline has elapsed.
        assert peer.receive() is None

    with raw_server(owner) as ports["owner"], raw_server(router) as ports["router"]:
        client = None
        if operation == "switch":
            client = LatZero("latzero://deadline", "old", port=ports["router"])
        with monkeypatch.context() as patch:
            patch.setattr(server_client, "time", Clock)
            patch.setattr(LatZero, "_request", request)
            patch.setattr(server_client.socket, "create_connection", connect)
            with pytest.raises(ServerTimeoutError):
                if operation == "connect":
                    LatZero("latzero://deadline", "pool", port=ports["router"], timeout=1)
                else:
                    # The initial switch consumes the rest of its own deadline.
                    Clock.now = 100.4
                    client.switch_pool("pool", timeout=0.6)
        assert len(set(deadlines)) == 1
        assert deadlines[0] == 101.0
        assert len(created) == (2 if operation == "connect" else 1)
        assert created[-1][1] < 0.4
        assert_closed(clients[0])


def test_redirect_switch_fails_old_pending_and_fences_blocked_callback_result(monkeypatch):
    ports = {}
    dispatch = threading.Event()
    waiting = threading.Event()
    release = threading.Event()
    delivered = threading.Event()
    pending_received = threading.Event()
    failures = queue.Queue()
    received = []
    hooks = []
    hooked = threading.Event()
    original_send = LatZero._send_application_result

    def send_result(self, message, value, error, generation, pool_name):
        if message["request_id"] == "old-hop":
            waiting.set()
            assert release.wait(2)
        result = original_send(self, message, value, error, generation, pool_name)
        delivered.set()
        return result

    monkeypatch.setattr(LatZero, "_send_application_result", send_result)

    def old_owner(peer):
        peer.handshake()
        assert dispatch.wait(1)
        peer.send("call_app", "old-hop", {"event": "job", "data": {}}, pool="old", client_id="caller")
        assert waiting.wait(1)
        request = peer.receive()
        assert request["type"] == "call_process"
        pending_received.set()
        request = peer.receive()
        assert request["type"] == "switch_pool"
        messages = [redirect_message(request, ports["new"], ports["old"]),
                    {"type": "app_result", "request_id": "old-push", "pool": "old",
                     "payload": {"value": "stale", "error": None}}]
        peer.sock.sendall("".join(json.dumps(message) + "\n" for message in messages).encode("utf-8"))

    def new_owner(peer):
        hello(peer)
        join = peer.receive()
        assert join["type"] == "join_pool"
        peer.ack(join)
        assert delivered.wait(2)
        request = peer.receive()
        received.append(request)
        assert request["type"] == "list_clients", "Old callback result crossed transport generation"
        peer.ack(request, {"clients": ["client"]})
        peer.send("app_result", "new-push", {"value": "fresh", "error": None}, pool="new")
        finish(peer)

    with raw_server(new_owner) as ports["new"], raw_server(old_owner) as ports["old"]:
        client = LatZero("latzero://client", "old", port=ports["old"], callback_workers=1)
        client.on_event("job")(lambda: "computed")
        def on_result(payload):
            hooks.append(payload)
            hooked.set()

        client.on("on_app_result", on_result)
        old_sock = client._sock
        old_transport_generation = client._transport_generation

        def call():
            try:
                client.process.call("worker:effect", _timeout=2)
            except BaseException as exc:
                failures.put(exc)

        thread = threading.Thread(target=call)
        try:
            dispatch.set()
            assert waiting.wait(1)
            thread.start()
            assert pending_received.wait(1)
            client.switch_pool("new", timeout=1)
            thread.join(timeout=1)
            assert not thread.is_alive()
            assert isinstance(failures.get(timeout=1), PoolDisconnectedError)
            # A delayed old-generation EOF must not close the owner transport.
            client._close_connection("old EOF", transport_generation=old_transport_generation)
            assert old_sock.fileno() == -1
            assert not client._disconnected
            release.set()
            assert delivered.wait(1)
            assert client.clients() == ["client"]
            assert hooked.wait(1)
            assert hooks == [{"value": "fresh", "error": None}]
            assert not client._pending
            assert len(received) == 1
        finally:
            release.set()
            if thread.ident is not None:
                thread.join(timeout=1)
            client.disconnect()


@pytest.mark.parametrize("value", [-1, 5, True, 1.5, "4", None])
def test_redirect_limit_validation_precedes_socket_creation(value):
    with pytest.raises(ValueError, match="max_redirect_hops"):
        LatZero("latzero://limit", "pool", max_redirect_hops=value)


@pytest.mark.parametrize("facade", [LatZero, AsyncLatZero])
def test_redirect_limit_is_readonly_and_zero_omits_capability(facade):
    def serve(peer):
        request = peer.receive()
        assert request["type"] == "hello"
        assert request["payload"]["capabilities"] == []
        peer.ack(request)
        request = peer.receive()
        peer.ack(request)
        finish(peer)

    with raw_server(serve) as port:
        client = facade("latzero://limit", "pool", port=port, max_redirect_hops=0)
        try:
            assert client.max_redirect_hops == 0
            with pytest.raises(AttributeError):
                client.max_redirect_hops = 1
        finally:
            (client._client if facade is AsyncLatZero else client).disconnect()


def test_disabled_redirect_is_rejected_without_owner_connection(monkeypatch):
    clients = capture_client(monkeypatch)

    def serve(peer):
        request = peer.receive()
        assert request["payload"]["capabilities"] == []
        peer.ack(request)
        request = peer.receive()
        send_redirect(peer, request, 65000, peer.sock.getsockname()[1])

    with raw_server(serve) as port:
        with pytest.raises((ServerProtocolError, PoolDisconnectedError)):
            LatZero("latzero://disabled", "pool", port=port, max_redirect_hops=0)
        assert_closed(clients[0])


def test_localhost_cycle_uses_actual_numeric_transport_endpoint(monkeypatch):
    clients = capture_client(monkeypatch)
    connections = []
    original = socket.create_connection

    def connect(address, *args, **kwargs):
        connections.append(address)
        return original(("127.0.0.1", address[1]), *args, **kwargs)

    monkeypatch.setattr(server_client.socket, "create_connection", connect)

    def serve(peer):
        hello(peer)
        request = peer.receive()
        port = peer.sock.getsockname()[1]
        send_redirect(peer, request, port, port)

    with raw_server(serve) as port:
        with pytest.raises(ServerProtocolError, match="cycle"):
            LatZero("latzero://localhost-cycle", "pool", host="localhost", port=port)
        assert connections == [("127.0.0.1", port)]
        assert_closed(clients[0])


def test_failed_redirected_switch_auth_does_not_restore_old_owner():
    ports = {}

    def old_owner(peer):
        peer.handshake()
        request = peer.receive()
        assert request["type"] == "switch_pool"
        send_redirect(peer, request, ports["new"], ports["old"])

    def new_owner(peer):
        hello(peer)
        request = peer.receive()
        assert request["type"] == "join_pool"
        peer.send("error", request["request_id"], {"code": "auth_failed", "message": "Owner denied"})
        assert peer.receive() is None

    with raw_server(new_owner) as ports["new"], raw_server(old_owner) as ports["old"]:
        client = LatZero("latzero://switch-auth", "old", port=ports["old"])
        try:
            with pytest.raises(AuthenticationError, match="Owner denied"):
                client.switch_pool("new", "denied", timeout=1)
            assert_closed(client)
            assert client._port == ports["old"]
            assert client.pool_name == "old"
        finally:
            client.disconnect()


def test_redirect_timeout_before_following_does_not_open_owner_or_leak(monkeypatch):
    clients = capture_client(monkeypatch)
    connections = []
    original = socket.create_connection
    original_wait = LatZero._wait_for_message

    class Clock:
        now = 100.0

        @classmethod
        def monotonic(cls):
            return cls.now

    def connect(address, *args, **kwargs):
        connections.append(address)
        return original(address, *args, **kwargs)

    def wait(self, request_id, *args, **kwargs):
        try:
            return original_wait(self, request_id, *args, **kwargs)
        except server_client._PoolRedirect:
            Clock.now = 102.0
            raise

    def serve(peer):
        hello(peer)
        request = peer.receive()
        send_redirect(peer, request, 65000, peer.sock.getsockname()[1])

    with raw_server(serve) as port:
        monkeypatch.setattr(server_client, "time", Clock)
        monkeypatch.setattr(server_client.socket, "create_connection", connect)
        monkeypatch.setattr(LatZero, "_wait_for_message", wait)
        with pytest.raises(ServerTimeoutError):
            LatZero("latzero://expired-hop", "pool", port=port, timeout=1)
        assert connections == [("127.0.0.1", port)]
        assert_closed(clients[0])


def test_redirect_owner_connection_failure_is_not_retried(monkeypatch):
    clients = capture_client(monkeypatch)
    connections = []
    original = socket.create_connection

    def connect(address, *args, **kwargs):
        connections.append(address)
        if len(connections) > 1:
            raise OSError("Injected owner connection refusal")
        return original(address, *args, **kwargs)

    monkeypatch.setattr(server_client.socket, "create_connection", connect)

    def serve(peer):
        hello(peer)
        request = peer.receive()
        send_redirect(peer, request, 65000, peer.sock.getsockname()[1])

    with raw_server(serve) as port:
        with pytest.raises(ServerConnectionError):
            LatZero("latzero://refused-owner", "pool", port=port)
        assert connections == [("127.0.0.1", port), ("127.0.0.1", 65000)]
        assert_closed(clients[0])


@pytest.mark.parametrize("kind", ["event", "result", "buffer"])
def test_redirect_fences_later_callbacks_after_old_callback_was_blocked(kind):
    ports = {}
    dispatch = threading.Event()
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    stale = []

    def block(*args, **kwargs):
        started.set()
        assert release.wait(2)

    def tail(*args, **kwargs):
        finished.set()

    def old_owner(peer):
        peer.handshake()
        assert dispatch.wait(1)
        if kind == "event":
            peer.send("emit_event", payload={"event": "old", "data": {}}, pool="old")
        elif kind == "result":
            peer.send("app_result", "old-result", {"value": "old", "error": None}, pool="old")
        else:
            peer.send("buffer_update", payload={"operation": "set", "key": "key",
                                                "entry": {"value": "old"}}, pool="old")
        assert started.wait(1)
        request = peer.receive()
        send_redirect(peer, request, ports["new"], ports["old"])

    def new_owner(peer):
        hello(peer)
        request = peer.receive()
        assert request["type"] == "join_pool"
        peer.ack(request)
        finish(peer)

    with raw_server(new_owner) as ports["new"], raw_server(old_owner) as ports["old"]:
        client = LatZero("latzero://callbacks", "old", port=ports["old"], callback_workers=1)
        try:
            if kind == "event":
                client.on_event("old")(block)
                client.on_event("old")(lambda: stale.append("old"))
            elif kind == "result":
                client.on("on_app_result", block)
                client.on("on_app_result", stale.append)
            else:
                client.on("on_update", block)
                client.on("on_buffer_update", stale.append)
            dispatch.set()
            assert started.wait(1)
            assert client._callbacks.submit(tail)
            client.switch_pool("new", timeout=1)
            release.set()
            assert finished.wait(1)
            assert stale == []
        finally:
            release.set()
            client.disconnect()


def test_matching_app_result_push_does_not_consume_ordinary_ack_waiter():
    ready = threading.Event()
    results = queue.Queue()

    def serve(peer):
        peer.handshake()
        request = peer.receive()
        peer.send("app_result", request["request_id"], {"value": "push", "error": None})
        assert ready.wait(1)
        peer.ack(request, {"clients": ["client"]})
        finish(peer)

    with raw_server(serve) as port:
        client = LatZero("latzero://client", "pool", port=port)
        try:
            def on_result(payload):
                results.put(payload)
                ready.set()

            client.on("on_app_result", on_result)
            assert client.clients() == ["client"]
            assert results.get(timeout=1) == {"value": "push", "error": None}
        finally:
            client.disconnect()


@pytest.mark.asyncio
async def test_async_facade_follows_join_and_switch_redirects():
    ports = {}

    def router(peer):
        hello(peer)
        request = peer.receive()
        send_redirect(peer, request, ports["old"], ports["router"])

    def old_owner(peer):
        hello(peer)
        request = peer.receive()
        peer.ack(request)
        request = peer.receive()
        assert request["type"] == "switch_pool"
        send_redirect(peer, request, ports["new"], ports["router"])

    def new_owner(peer):
        hello(peer)
        request = peer.receive()
        assert request["type"] == "join_pool"
        assert request["payload"]["auth_token"] == "new-secret"
        peer.ack(request)
        request = peer.receive()
        assert request["type"] == "get_buffer"
        peer.ack(request, {"exists": True, "entry": {"value": 42}})
        finish(peer)

    with raw_server(new_owner) as ports["new"], raw_server(old_owner) as ports["old"], raw_server(router) as ports["router"]:
        client = AsyncLatZero("latzero://async-redirect", "old", port=ports["router"], max_redirect_hops=2)
        try:
            assert client.max_redirect_hops == 2
            await client.switch_pool("new", "new-secret", timeout=1)
            assert await client.get("value") == 42
            assert client._client._port == ports["router"]
        finally:
            await client.disconnect()


@pytest.mark.parametrize("field,value", [("cluster_id", "different-cluster"), ("pod_count", 3),
                                         ("router_port", 65000), ("router_ws_port", 65000)])
def test_routing_metadata_cannot_change_mid_chain(monkeypatch, field, value):
    clients = capture_client(monkeypatch)
    ports = {}
    connections = []
    original = socket.create_connection

    def connect(address, *args, **kwargs):
        connections.append(address)
        return original(address, *args, **kwargs)

    monkeypatch.setattr(server_client.socket, "create_connection", connect)

    def router(peer):
        hello(peer)
        request = peer.receive()
        send_redirect(peer, request, ports["owner"], ports["router"])

    def owner(peer):
        hello(peer)
        request = peer.receive()
        send_redirect(peer, request, 65001, ports["router"], **{field: value})

    with raw_server(owner) as ports["owner"], raw_server(router) as ports["router"]:
        with pytest.raises(ServerProtocolError, match="metadata changed"):
            LatZero("latzero://metadata", "pool", port=ports["router"])
        assert connections == [("127.0.0.1", ports["router"]), ("127.0.0.1", ports["owner"])]
        assert_closed(clients[0])


def test_redirect_receive_path_does_not_destroy_workers_or_run_user_callbacks(monkeypatch):
    ports = {}
    stopped = []
    original = server_client.ReplicaManager.destroy_all

    def destroy(self, timeout=1.0):
        stopped.append(threading.current_thread().name)
        return original(self, timeout)

    monkeypatch.setattr(server_client.ReplicaManager, "destroy_all", destroy)

    def old_owner(peer):
        peer.handshake()
        peer.ack(peer.receive())
        request = peer.receive()
        send_redirect(peer, request, ports["new"], ports["old"])

    def new_owner(peer):
        hello(peer)
        request = peer.receive()
        peer.ack(request)
        finish(peer)

    with raw_server(new_owner) as ports["new"], raw_server(old_owner) as ports["old"]:
        client = LatZero("latzero://worker-reader", "old", port=ports["old"])
        try:
            client.process.register(lambda: 1, name="job")
            client.switch_pool("new", timeout=1)
            assert stopped
            assert all(not name.startswith("latzero-server-client-") for name in stopped)
        finally:
            client.disconnect()


def test_redirect_reconnect_receiver_start_failure_closes_new_socket(monkeypatch):
    ports = {}
    receiver_count = []
    original = threading.Thread.start

    def start(thread):
        if thread.name.startswith("latzero-server-client-start-fault"):
            receiver_count.append(thread)
            if len(receiver_count) == 2:
                raise RuntimeError("Injected owner receiver startup fault")
        return original(thread)

    def router(peer):
        hello(peer)
        request = peer.receive()
        send_redirect(peer, request, ports["owner"], ports["router"])

    def owner(peer):
        assert peer.receive() is None

    clients = capture_client(monkeypatch)
    with raw_server(owner) as ports["owner"], raw_server(router) as ports["router"]:
        monkeypatch.setattr(threading.Thread, "start", start)
        with pytest.raises(RuntimeError, match="startup fault"):
            LatZero("latzero://start-fault", "pool", port=ports["router"])
        client = clients[0]
        assert client._disconnected
        assert client._sock is None
        assert not client._pending
        assert not client._pending_kinds
        receiver_count[0].join(timeout=1)
        assert not receiver_count[0].is_alive()
        assert receiver_count[1].ident is None
        for thread in client._callbacks._threads:
            thread.join(timeout=1)
            assert not thread.is_alive()


def test_localhost_entry_is_resolved_as_numeric_loopback(monkeypatch):
    original = socket.create_connection
    attempts = []

    def connect(address, *args, **kwargs):
        attempts.append(address)
        if address[0] == "127.0.0.1":
            raise OSError("IPv4 listener absent")
        assert address[0] == "::1"
        return original(("127.0.0.1", address[1]), *args, **kwargs)

    monkeypatch.setattr(server_client.socket, "create_connection", connect)

    def serve(peer):
        peer.handshake()
        finish(peer)

    with raw_server(serve) as port:
        client = LatZero("latzero://localhost", "pool", host="localhost", port=port)
        try:
            assert attempts == [("127.0.0.1", port), ("::1", port)]
            assert client._host == "localhost"
        finally:
            client.disconnect()


def test_worker_metrics_from_old_generation_cannot_reach_new_owner(monkeypatch):
    ports = {}
    started = threading.Event()
    release = threading.Event()
    resumed = threading.Event()
    original = LatZero._request

    def request(self, msg_type, *args, **kwargs):
        if msg_type == "worker_metrics":
            started.set()
            assert release.wait(2)
            try:
                return original(self, msg_type, *args, **kwargs)
            finally:
                resumed.set()
        return original(self, msg_type, *args, **kwargs)

    class MetricsGate:
        turns = 0

        def wait(self, timeout):
            self.turns += 1
            return self.turns > 1

    monkeypatch.setattr(LatZero, "_request", request)

    def old_owner(peer):
        peer.handshake()
        peer.ack(peer.receive())
        request = peer.receive()
        assert request["type"] == "switch_pool"
        send_redirect(peer, request, ports["new"], ports["old"])

    def new_owner(peer):
        hello(peer)
        request = peer.receive()
        peer.ack(request)
        assert resumed.wait(2)
        request = peer.receive()
        assert request["type"] == "list_clients", "Old worker metrics crossed owner generation"
        peer.ack(request, {"clients": ["client"]})
        finish(peer)

    with raw_server(new_owner) as ports["new"], raw_server(old_owner) as ports["old"]:
        client = LatZero("latzero://client", "old", port=ports["old"])
        gate = MetricsGate()
        thread = None
        try:
            with monkeypatch.context() as patch:
                patch.setattr(LatZero, "_start_metrics_push", lambda self: None)
                client.process.register(lambda: 1, name="job")
            closed_event = client._closed_event
            client._closed_event = gate
            thread = threading.Thread(target=client._metrics_push_loop)
            thread.start()
            assert started.wait(1)
            client._closed_event = closed_event
            client.switch_pool("new", timeout=1)
            release.set()
            assert resumed.wait(1)
            assert client.clients() == ["client"]
            assert not client._pending
        finally:
            release.set()
            client._closed_event = closed_event
            client.disconnect()
            if thread is not None:
                thread.join(timeout=2)
                assert not thread.is_alive()
