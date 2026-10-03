"""
Integration tests for the server-backed LatZero client.
"""

import threading
from contextlib import ExitStack

import pytest


class TestLatZeroServerMode:
    """End-to-end tests against the local latzero-server."""

    def test_connect_and_basic_buffer_ops(self, latzero_server, unique_pool_name):
        from latzero import LatZero

        client = LatZero(
            "latzero://client-one",
            pool=unique_pool_name,
            host=latzero_server["host"],
            port=latzero_server["port"],
        )
        try:
            client.set("alpha", {"value": 1}, persistent=True)
            assert client.get("alpha") == {"value": 1}
            assert client.exists("alpha")
            assert "alpha" in client.keys()
        finally:
            client.disconnect()

    def test_auth_pool_rejects_wrong_token(self, latzero_server, unique_pool_name):
        from latzero import AuthenticationError, LatZero

        owner = LatZero(
            "latzero://owner",
            pool=unique_pool_name,
            auth_token="secret",
            host=latzero_server["host"],
            port=latzero_server["port"],
        )
        try:
            with pytest.raises(AuthenticationError):
                intruder = LatZero(
                    "latzero://intruder",
                    pool=unique_pool_name,
                    auth_token="wrong",
                    host=latzero_server["host"],
                    port=latzero_server["port"],
                )
                intruder.disconnect()
        finally:
            owner.disconnect()

    def test_switch_pool_changes_namespace(self, latzero_server, unique_pool_name):
        from latzero import LatZero

        other_pool = unique_pool_name + "_two"
        client = LatZero(
            "latzero://switcher",
            pool=unique_pool_name,
            host=latzero_server["host"],
            port=latzero_server["port"],
        )
        try:
            client.set("value", 10)
            client.switch_pool(other_pool)
            assert client.get("value") is None
            client.set("value", 20)
            assert client.get("value") == 20
            client.switch_pool(unique_pool_name)
            assert client.get("value") == 10
        finally:
            client.disconnect()

    def test_buffer_subscriptions_receive_updates(self, latzero_server, unique_pool_name):
        from latzero import LatZero

        received = []
        updated = threading.Event()
        subscriber = LatZero(
            "latzero://subscriber",
            pool=unique_pool_name,
            host=latzero_server["host"],
            port=latzero_server["port"],
        )
        writer = LatZero(
            "latzero://writer",
            pool=unique_pool_name,
            host=latzero_server["host"],
            port=latzero_server["port"],
        )
        try:
            def receive_update(payload):
                received.append(payload)
                updated.set()

            subscriber.on("on_buffer_update", receive_update)
            subscriber.subscribe_buffer("shared")
            writer.set("shared", {"hello": "world"})
            assert updated.wait(2)
            assert received
            assert received[0]["key"] == "shared"
        finally:
            writer.disconnect()
            subscriber.disconnect()

    def test_targeted_app_call(self, latzero_server, unique_pool_name):
        from latzero import LatZero

        callee = LatZero(
            "latzero://app-two",
            pool=unique_pool_name,
            host=latzero_server["host"],
            port=latzero_server["port"],
        )
        caller = LatZero(
            "latzero://app-one",
            pool=unique_pool_name,
            host=latzero_server["host"],
            port=latzero_server["port"],
        )
        try:
            @callee.on_event("math:add")
            def add(x: int, y: int):
                return x + y

            result = caller.call_app("app-two", "math:add", x=7, y=5)
            assert result == 12
        finally:
            caller.disconnect()
            callee.disconnect()

    def test_response_to_third_app(self, latzero_server, unique_pool_name):
        from latzero import LatZero

        app1 = LatZero(
            "latzero://app-one",
            pool=unique_pool_name,
            host=latzero_server["host"],
            port=latzero_server["port"],
        )
        app2 = LatZero(
            "latzero://app-two",
            pool=unique_pool_name,
            host=latzero_server["host"],
            port=latzero_server["port"],
        )
        app3 = LatZero(
            "latzero://app-three",
            pool=unique_pool_name,
            host=latzero_server["host"],
            port=latzero_server["port"],
        )
        received = []
        completed = threading.Event()
        try:
            @app2.on_event("relay:data")
            def relay(value: int):
                return {"tripled": value * 3}

            def receive_result(payload):
                received.append(payload)
                completed.set()

            app3.on("on_app_result", receive_result)
            accepted = app1.call_app("app-two", "relay:data", response_to="app-three", value=3)

            assert completed.wait(2)
            assert accepted["queued"]
            assert received
            assert received[0]["value"] == {"tripled": 9}
            assert received[0]["response_to"] == "app-three"
            assert received[0]["request_id"] == accepted["request_id"]
        finally:
            app3.disconnect()
            app2.disconnect()
            app1.disconnect()


@pytest.mark.parametrize("worker_kind", ["thread", "process", "adaptive"])
def test_registered_worker_replace_unserialize_and_unregister(latzero_server, unique_pool_name, worker_kind):
    from latzero import LatZero, ServerProtocolError, WorkerKind

    with ExitStack() as stack:
        worker = stack.enter_context(LatZero("latzero://registered-worker", unique_pool_name,
                                            host=latzero_server["host"], port=latzero_server["port"]))
        caller = stack.enter_context(LatZero("latzero://registered-caller", unique_pool_name,
                                            host=latzero_server["host"], port=latzero_server["port"]))
        kind = WorkerKind(worker_kind)
        worker.process.register(lambda x: x + 1, name="job", worker_kind=kind,
                                min_workers=1, max_workers=2, max_queue_size=2)
        assert caller.process.call("registered-worker:job", _timeout=1, x=4) == 5
        assert worker.process.call("registered-worker:job", response_to="registered-worker",
                                   _timeout=1, x=5) == 6

        old_pool = worker._replica_manager.get_pool("registered-worker:job")
        raw = {"value": 9, "error": {"application_data": True}}
        worker.process.register(lambda x: raw, name="job", worker_kind=kind)
        assert old_pool.active_count == 0
        assert caller.process.call("job", _timeout=1, x=0) == raw

        worker.process.register(lambda: object(), name="invalid", worker_kind=kind)
        with pytest.raises(ServerProtocolError, match="TypeError"):
            caller.process.call("registered-worker:invalid", _timeout=1)
        assert caller.process.call("job", _timeout=1, x=0) == raw

        worker.process.unregister("job")
        assert "registered-worker:job" not in caller.process.list()
        assert worker._replica_manager.get_pool("registered-worker:job") is None


def test_registered_worker_third_party_hook_is_correlated(latzero_server, unique_pool_name):
    from latzero import LatZero

    received = []
    completed = threading.Event()
    with ExitStack() as stack:
        clients = [stack.enter_context(LatZero(f"latzero://{name}", unique_pool_name,
                                              host=latzero_server["host"], port=latzero_server["port"]))
                   for name in ("origin", "worker", "recipient")]
        origin, worker, recipient = clients
        worker.process.register(lambda x: x * 3, name="job")

        def on_result(payload):
            received.append(payload)
            completed.set()

        recipient.on("on_app_result", on_result)
        accepted = origin.process.call("worker:job", response_to="recipient", _timeout=1, x=4)
        assert accepted["queued"]
        assert completed.wait(1)
        assert received[0]["request_id"] == accepted["request_id"]
        assert received[0]["value"] == 12


def test_nested_process_request_and_event_callback_keep_receive_thread_free(latzero_server, unique_pool_name):
    from latzero import LatZero

    with ExitStack() as stack:
        worker = stack.enter_context(LatZero("latzero://worker", unique_pool_name,
                                            host=latzero_server["host"], port=latzero_server["port"]))
        caller = stack.enter_context(LatZero("latzero://caller", unique_pool_name,
                                            host=latzero_server["host"], port=latzero_server["port"]))
        worker.set("shared", 7)
        worker.process.register(lambda: worker.get("shared"), name="nested")
        assert caller.process.call("worker:nested", _timeout=1) == 7
        worker.on_event("nested")(lambda: worker.clients())
        assert set(caller.call_app("worker", "nested", timeout=1)) == {"worker", "caller"}
