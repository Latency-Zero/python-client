"""
pytest fixtures for latzero tests.
"""

import asyncio
import queue
import socket
import sys
import threading
import uuid
from pathlib import Path

import pytest


@pytest.fixture
def unique_pool_name():
    """Generate a unique pool name for each test."""
    return f"test_pool_{uuid.uuid4().hex[:8]}"


@pytest.fixture
def pool_manager():
    """Create a SharedMemoryPool instance."""
    from latzero import SharedMemoryPool
    return SharedMemoryPool(auto_cleanup=False)


@pytest.fixture
def pool_with_data(pool_manager, unique_pool_name):
    """Create a pool with some test data."""
    pool_manager.create(unique_pool_name)
    client = pool_manager.connect(unique_pool_name)
    
    # Add test data
    client.set("string_key", "test_value")
    client.set("int_key", 42)
    client.set("float_key", 3.14)
    client.set("list_key", [1, 2, 3])
    client.set("dict_key", {"a": 1, "b": 2})
    
    yield {
        "pool_manager": pool_manager,
        "pool_name": unique_pool_name,
        "client": client,
    }
    
    # Cleanup
    try:
        client.disconnect()
    except Exception:
        pass
    
    try:
        pool_manager.destroy(unique_pool_name)
    except Exception:
        pass


@pytest.fixture
def encrypted_pool(pool_manager, unique_pool_name):
    """Create an encrypted pool."""
    auth_key = "test_secret_key_123"
    pool_name = f"{unique_pool_name}_encrypted"
    
    pool_manager.create(pool_name, auth=True, auth_key=auth_key, encryption=True)
    client = pool_manager.connect(pool_name, auth_key=auth_key)
    
    yield {
        "pool_manager": pool_manager,
        "pool_name": pool_name,
        "client": client,
        "auth_key": auth_key,
    }
    
    try:
        client.disconnect()
    except Exception:
        pass
    
    try:
        pool_manager.destroy(pool_name)
    except Exception:
        pass


def cleanup_test_pools():
    """Cleanup any leftover test pools."""
    from latzero import SharedMemoryPool
    pool = SharedMemoryPool(auto_cleanup=False)
    pools = pool.list_pools()
    
    for name in pools:
        if name.startswith("test_pool_"):
            try:
                pool.destroy(name)
            except Exception:
                pass


def _free_port():
    # The current daemon's WebSocket listener uses TCP port + 1.
    for _ in range(100):
        with socket.socket() as tcp, socket.socket() as websocket:
            tcp.bind(("127.0.0.1", 0))
            port = tcp.getsockname()[1]
            if port in {14129, 14130, 14131, 65535}:
                continue
            try:
                websocket.bind(("127.0.0.1", port + 1))
            except OSError:
                continue
            return port
    raise RuntimeError("Could not reserve isolated daemon test ports")


@pytest.fixture(scope="session")
def latzero_server(tmp_path_factory):
    """Run a local latzero-server instance for integration tests."""
    server_root = Path(__file__).resolve().parents[2] / "latzero-server"
    if str(server_root) not in sys.path:
        sys.path.insert(0, str(server_root))

    from latzero_server import LatZeroServer, ServerConfig

    port = _free_port()
    data_dir = tmp_path_factory.mktemp("python-daemon-state")
    config = ServerConfig(host="127.0.0.1", port=port, data_dir=data_dir)
    server = LatZeroServer(config=config)
    loop = asyncio.new_event_loop()
    ready = threading.Event()
    failures = queue.Queue()

    def run():
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(asyncio.wait_for(server.start(), timeout=5.0))
            ready.set()
            loop.run_forever()
        except BaseException as exc:
            failures.put(exc)
            ready.set()
        finally:
            try:
                loop.run_until_complete(asyncio.wait_for(server.stop(), timeout=5.0))
            except BaseException as exc:
                failures.put(exc)
            tasks = asyncio.all_tasks(loop)
            for task in tasks:
                task.cancel()
            if tasks:
                loop.run_until_complete(asyncio.gather(*tasks, return_exceptions=True))
            loop.run_until_complete(loop.shutdown_asyncgens())
            loop.close()

    thread = threading.Thread(target=run, daemon=True, name="latzero-server-test")
    thread.start()
    try:
        assert ready.wait(timeout=6), "Isolated daemon startup timed out"
        if not failures.empty():
            raise failures.get_nowait()
        yield {"host": config.host, "port": config.port, "data_dir": data_dir}
    finally:
        if not loop.is_closed():
            loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=6)
        assert not thread.is_alive(), "Isolated daemon shutdown timed out"
        if not failures.empty():
            raise failures.get_nowait()
