# latzero

**Zero-latency, zero-fuss shared memory for Python — dynamic, encrypted, and insanely fast.**

🚀 **170,000+ ops/sec** | ⚡ **0.006ms latency** | 🔒 **AES-256 encryption**

## Overview

**latzero** is a Python package designed to make inter-process communication (IPC) and shared-memory data exchange effortless. Unlike traditional shared memory systems that require fixed buffer sizes and manual serialization, latzero enables developers to:

- Create dynamic shared-memory pools accessible by multiple processes or clients
- Pass any pickleable object directly — no manual encoding/decoding
- Enable optional encryption and authentication for secure multi-process collaboration

latzero is ideal for AI workloads, distributed systems, and low-latency microservices that need real-time shared state management.

## Core Features

**Dynamic Shared Memory Pools**  
No predefined memory size. Pools expand and contract dynamically as new data arrives.

**Multi-Client Access**  
Multiple processes/clients can connect to the same pool simultaneously and share data in real time.

**Auto Cleanup**  
Data can have optional timeouts (`auto_clean=5`), automatically clearing entries after specified seconds.

**Encryption & Authentication**  
Pools can be protected with passwords. If `encryption=True`, the password becomes the encryption key.

**Data-Type Preservation**  
Stored data retains its type (`int`, `str`, `dict`, etc.) across clients.

**High-Performance Batched Writes**  
Use `set_fast()` + `flush()` for 77,000+ writes/sec. Standard `set()` syncs immediately.

**Self-Destructing Pools**  
Pools live only as long as one or more connected processes are active. When all disconnect, the pool is automatically destroyed.

**Pickle + msgpack Serialization**  
Any pickleable Python object can be stored. Use msgpack for 3-5x faster serialization.

**Event Hooks**  
Hooks for client events: `on_connect`, `on_disconnect`, `on_update`, `on_delete`.

**Socket-like Events API**  
RPC-style `emit()` and `call()` for inter-process communication with OS-native signaling (~50μs latency).

**Async Support**  
Full async/await API with `AsyncSharedMemoryPool`.

**CLI Tool**  
Manage pools from command line: `latzero list`, `latzero inspect`, etc.

## Installation

```bash
pip install latzero
```

## Server Mode

LatZero can still run in standalone shared-memory mode, but it can now also
connect to a local TCP server.

Start the server separately:

```bash
latzero-server
```

Then connect from Python:

```python
from latzero import LatZero

client = LatZero("latzero://client-1", pool="alpha")
client.set("user", {"name": "Alice"}, persistent=True)
print(client.get("user"))
```

Server mode uses JSON-over-TCP on `127.0.0.1:14130` by default, supports named
open or auth-guarded pools, explicit buffer subscriptions, targeted app calls,
and optional persistent buffers. Server mode values must be JSON-serializable.

### Daemon Stabilization Notes

- Handler and hook callbacks execute on bounded local thread queues, not on the TCP receive thread. Callback exceptions are isolated; synchronous nested requests can continue receiving ACKs and results.
- All worker kinds, including the legacy `WorkerKind.PROCESS` and `ADAPTIVE` names, execute in threads in this release. They share memory and the GIL; there is no subprocess isolation or CPU-parallel process pool.
- `LatZero(..., callback_workers=4, callback_queue_size=128, max_pending_requests=256, max_frame_bytes=1048576)` exposes protective limits. `process.register(..., max_queue_size=128)` bounds each process backlog. Worker overload produces an application error; a notification queue overflow closes the connection rather than silently dropping frames.
- Request timeouts are fractional seconds and cover send-lock admission, socket sending, ACK, and terminal completion with one monotonic deadline. A partially sent frame fails the connection. Timeout after acceptance does not prove that the handler had no effects; requests are not replayed and failures do not trigger automatic reconnection. The local pod handshake redirect described below is the only automatic transport change.
- Direct/self `call_app` and `process.call` return the handler value and raise `ServerProtocolError` for application errors, as before. A handler returning a dictionary with `value` and `error` still returns that dictionary unchanged. An unserializable handler result is a JSON-safe application error.
- Explicit third-party calls now return acceptance metadata, including `request_id`, rather than the former request-ID string (`call_app`) or `None` (`process.call`). `on_app_result` remains payload-only; the server adds the origin `request_id` for correlation. A `response_to` equal to the calling client still waits for the terminal result.
- Re-registration replaces the function and quiesces its old workers. A successful pool switch unregisters and clears old-pool processes; register them explicitly in the new pool. Running Python functions cannot be forcibly killed, but late replies are fenced to their original registration and connection/pool generation. Further same-name replacement is rejected while older retired workers still execute.
- `AsyncLatZero` remains an executor facade with synchronous construction. It uses Python 3.8-compatible executor APIs. Coroutine callbacks and returned awaitables are explicitly unsupported; native async handler execution is not introduced here.

The standalone shared-memory measurements below are not daemon performance evidence.

### Pool Pod Redirects

When the daemon is explicitly started with `latzero-server --pods N`, each pool
belongs to one local pod. Connect to the public router endpoint as usual:

```python
client = LatZero("latzero://client-1", pool="alpha", host="127.0.0.1", port=14130,
                 max_redirect_hops=4)
client.switch_pool("beta", auth_token="beta-secret", timeout=5.0)
```

- Redirects are enabled by default. The constructor-only `max_redirect_hops` option accepts integers from 0 to 4; 0 disables capability advertisement and following. `AsyncLatZero` accepts the same option and exposes the same read-only property.
- HELLO advertises `pool_redirect_v1` and still receives a normal ACK. Only a correlated JOIN or SWITCH redirect can select a new socket. The SDK closes the old transport, then sends HELLO and JOIN to the owner with the same client ID and the requested auth token. Routing metadata is not copied into authentication payloads.
- The configured entry host must be numeric loopback or `localhost`, and owner/router metadata must use numeric loopback addresses and valid ports. A remote-configured client cannot be redirected into localhost. Cycles, malformed redirects, and excess hops fail finitely without replay.
- One original connection or switch timeout covers socket establishment, HELLO, JOIN, and every hop. Auth denial, timeout, EOF, or other errors are terminal, not reasons to retry or reconnect. Buffer writes and RPC effects are never replayed.
- Entry host/port remain unchanged; the active owner endpoint is tracked separately. Switching within one owner uses the existing SWITCH protocol. Rejoining the same pool on the same owner preserves workers and pending routes; changing pools clears old process registrations and fences old callbacks/replies, including work blocked behind a writer. Register processes explicitly in the new pool.
- This is local pool affinity, not transparent recovery, live pool migration, or cross-pod RPC. The ordinary non-pod daemon continues using its existing protocol path. The payload-only `on_app_result` hook and direct/self RPC return values are unchanged.

## Quick Start

### Creating a Pool

```python
from latzero import SharedMemoryPool

pool_manager = SharedMemoryPool()
pool_manager.create(
    name="myPool",
    auth=True,
    auth_key="super_secret",
    encryption=True
)
```

### Connecting to a Pool

```python
ipc = pool_manager.connect(
    name="myPool",
    auth_key="super_secret"
)
```

### Basic Operations

```python
# Set values with optional auto-cleanup
ipc.set("key", value, auto_clean=5)

# Retrieve values
result = ipc.get("key")
```

### Type-Safe Example

```python
ipc.set("number", 42)
ipc.set("text", "yo bro")
ipc.set("data", {"a": 1, "b": 2})

print(ipc.get("number"))  # 42 (int)
print(ipc.get("text"))    # "yo bro" (str)
print(ipc.get("data"))    # {"a": 1, "b": 2} (dict)
```

### High-Performance Batched Writes

```python
with pool_manager.connect("myPool", auth_key="super_secret") as client:
    # Use set_fast() for batched writes (100x faster)
    for i in range(1000):
        client.set_fast(f"key_{i}", {"value": i})

    # Flush to persist all writes
    client.flush()

    # Reads are always instant
    print(client.get("key_0"))  # {'value': 0}
```

### Events API (Socket-like IPC)

latzero provides a socket.io-style events API for RPC and fire-and-forget messaging:

```python
from latzero import SharedMemoryPool

pm = SharedMemoryPool()
pm.create("my_pool")

with pm.connect("my_pool") as ipc:
    # Register event handler
    @ipc.on_event("compute:multiply")
    def multiply(x: int, y: int) -> int:
        return x * y

    # Start background listener
    ipc.listen()

    # Fire-and-forget emit
    ipc.emit_event("user:login", username="alice")

    # RPC call with response (~50μs latency)
    result = ipc.call_event("compute:multiply", x=7, y=6, _timeout=1.0)
    print(result)  # 42

    # Namespaced emitters
    compute = ipc.event_emitter("compute")

    @compute.on("add")
    def add(a: int, b: int) -> int:
        return a + b

    compute.listen()
    result = compute.call("add", a=10, b=5)  # 15
```

## System Architecture

### Core Components

**Memory Controller**  
Manages shared memory segments dynamically.

**Pool Registry**  
Tracks all active pools via metadata.

**Encryption Layer**  
AES-GCM encryption for secure reads/writes.

**Data Layer (Pickle Serializer)**  
Automatic serialization with zlib compression.

**IPC Protocol**  
Uses `multiprocessing.shared_memory` for communication.

**Auto-Reclaim Daemon**  
Monitors idle pools and clears them when unused.

## Security Model

| Concern             | Mechanism                                                             |
| ------------------- | --------------------------------------------------------------------- |
| Unauthorized access | Password-based authentication                                         |
| Data leakage        | AES-256 encryption when `encryption=True`                             |
| Data tampering      | Integrity checked using HMAC                                          |
| Memory persistence  | Pools are ephemeral; memory is released after last client disconnects |

## Performance

| Operation                | Throughput           | Latency  |
| ------------------------ | -------------------- | -------- |
| `set_fast()` (batched)   | **77,000+ ops/sec**  | ~0.01ms  |
| `get()`                  | **287,000+ ops/sec** | ~0.003ms |
| `set()` (immediate sync) | 600 ops/sec          | ~1.6ms   |
| Mixed workload           | **146,000+ ops/sec** | ~0.007ms |

### vs Other Methods

| Method       | Throughput          | Speedup       |
| ------------ | ------------------- | ------------- |
| **latzero**  | **170,000 ops/sec** | —             |
| Raw Socket   | 5,277 ops/sec       | 32x faster    |
| HTTP (Flask) | 133 ops/sec         | 1,280x faster |

## Examples

Check the `examples/` directory for usage demos:

- `simple_pool.py` - Basic pool operations
- `encrypted_pool.py` - Secure pool with encryption
- `multi_client_demo.py` - Concurrent multi-client access
- `events_demo.py` - Socket-like events API demo

## Dependencies

- `multiprocessing.shared_memory`
- `cryptography` (for AES)
- `pickle`, `zlib`
- `threading`, `multiprocessing`
- `psutil` (for process detection)

## Roadmap

**Phase 1:** Core shared memory pools + pickle serialization  
**Phase 2:** Auth + encryption  
**Phase 3:** Dynamic memory expansion + auto-clean  
**Phase 4:** Performance optimization + PyPI release  
**Phase 5:** Real-time event hooks, WebSocket bridges

## Use Cases

- AI agents sharing memory
- Game servers syncing states
- Local caching for microservices
- High-speed analytics pipelines
- Multi-agent orchestration systems

## About

latzero makes shared-memory IPC as easy as Redis, without the network overhead. Fast, simple, encrypted, ephemeral — a zero-latency memory layer for Python developers.

**Created by BRAHMAI**  
https://brahmai.in
