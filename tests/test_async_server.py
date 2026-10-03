"""
Async tests for the server-backed LatZero client.
"""

import asyncio
import threading

import pytest


pytestmark = pytest.mark.asyncio


class TestAsyncLatZero:
    async def test_async_connect_and_get_set(self, latzero_server, unique_pool_name):
        from latzero import AsyncLatZero

        client = AsyncLatZero(
            "latzero://async-client",
            pool=unique_pool_name,
            host=latzero_server["host"],
            port=latzero_server["port"],
        )
        try:
            await client.set("value", {"ok": True})
            assert await client.get("value") == {"ok": True}
        finally:
            await client.disconnect()


async def test_async_facade_works_without_python39_to_thread(latzero_server, unique_pool_name, monkeypatch):
    from latzero import AsyncLatZero

    monkeypatch.delattr(asyncio, "to_thread", raising=False)
    client = AsyncLatZero("latzero://async-py38", unique_pool_name,
                          host=latzero_server["host"], port=latzero_server["port"])
    try:
        await client.namespace("prefix").set("value", 4)
        assert await client.namespace("prefix").get("value") == 4
        raw = {"value": 4, "error": {"raw": True}}
        client.on_event("raw")(lambda: raw)
        assert await client.call_app("async-py38", "raw", timeout=1) == raw
    finally:
        await client.disconnect()


async def test_async_facade_rejects_coroutine_callbacks(latzero_server, unique_pool_name):
    from latzero import AsyncLatZero

    client = AsyncLatZero("latzero://async-callback", unique_pool_name,
                          host=latzero_server["host"], port=latzero_server["port"])
    try:
        async def callback(*args, **kwargs):
            return None

        with pytest.raises(TypeError, match="Coroutine callbacks"):
            client.on("on_app_result", callback)
        with pytest.raises(TypeError, match="Coroutine callbacks"):
            client.on_event("test")(callback)
        threads = []
        client.on_event("sync")(lambda: threads.append(threading.current_thread().name))
        await client.call_app("async-callback", "sync", timeout=1)
        assert threads[0].startswith("latzero-callback-")
    finally:
        await client.disconnect()
