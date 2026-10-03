# LatZero Python Client — Process Pool

The **Process Pool** lets any client publish named functions and have other
clients call them by name, without needing to know connection details in
advance.

---

## Quick Start

```python
from latzero import LatZero

client = LatZero("latzero://worker-1", pool="my-pool", host="127.0.0.1", port=14130)
```

The process pool API lives entirely under **`client.process`**.

---

## Registering a Process

### As a decorator (recommended)

```python
@client.process.register
def add(x, y):
    return x + y
# Registered as "worker-1:add"
```

### With an explicit name override

```python
@client.process.register(name="sum_two")
def add(x, y):
    return x + y
# Registered as "worker-1:sum_two"
```

### Direct call (pre-defined function)

```python
def multiply(x, y):
    return x * y

client.process.register(multiply)             # name inferred: "multiply"
client.process.register(multiply, name="mul") # explicit override
```

### Execution and Bounds

Process names are routing identifiers, not operating-system process boundaries.
All current `WorkerKind` backends execute synchronous functions in local threads
and share the GIL. The legacy `PROCESS`/`ADAPTIVE` backend names do not provide
subprocess isolation or CPU-parallel execution. Coroutine callbacks are rejected
at registration, and a returned awaitable becomes an application error.

```python
from latzero import WorkerKind

client.process.register(
    multiply, worker_kind=WorkerKind.THREAD,
    min_workers=1, max_workers=4, max_queue_size=128,
)
```

Workers begin at `min_workers`; scaling changes actual execution concurrency.
Metrics distinguish live `active_workers`, requested `worker_limit`, queued
`queue_depth`, `running_count`, and `completed_count`. A retiring thread finishes
its current function and stops before taking another task. A full queue returns
`WorkerOverloadedError` through the normal application-error result path.

> **Name inference rule** — the function's `__name__` is used automatically.
> Anonymous lambdas must always receive an explicit `name=` argument.

---

## Calling a Process

Process IDs are always **`client_id:process_name`**.

```python
# On a *different* client (or the same one)
caller = LatZero("latzero://caller-1", pool="my-pool")

result = caller.process.call("worker-1:add", x=3, y=4)
print(result)  # 7
```

Keyword arguments after the process ID are forwarded to the function as `**data`.

### Timeout

```python
result = caller.process.call("worker-1:slow_task", _timeout=10.0, prompt="hello")
```

### Triangular routing — send the result to a third client

```python
# caller-1 triggers the work; the result arrives at logger-1 instead
accepted = caller.process.call(
    "worker-1:add",
    response_to="logger-1",   # result is delivered here, not to the caller
    x=3, y=4,
)
# Returns acceptance metadata with accepted["request_id"], not completion.
# "logger-1" receives a payload-only on_app_result hook whose payload
# includes that origin request_id, value, and error.
```

---

## Broadcasting

Call **every** registered instance of a short process name across the pool at once.

```python
# worker-1 and worker-2 both registered "add"
targets = caller.process.broadcast("add", x=3, y=4)
print(targets)  # ["worker-1:add", "worker-2:add"]
```

With result redirect:

```python
caller.process.broadcast("add", response_to="logger-1", x=3, y=4)
```

Broadcast is fire-and-forget at the aggregation level — individual results are
delivered to `response_to` (or the caller) independently.

---

## Listing Processes

```python
# All registered processes in the pool
procs = caller.process.list()
# {"worker-1:add": "worker-1", "worker-2:multiply": "worker-2"}

# Filter by owner
procs = caller.process.list("worker-1")
# {"worker-1:add": "worker-1"}
```

---

## Unregistering a Process

```python
client.process.unregister("add")
# Removes "worker-1:add" from the pool immediately.
```

> **Auto-cleanup** — all processes owned by a client are automatically
> unregistered when the client disconnects.

Re-registering a name replaces the function only after new workers are ready;
explicit server rejection restores the previous function. Unregistering or
switching pools quiesces old work and discards late replies. A successful switch
clears the old process registrations rather than advertising them in the new
pool. Running Python functions cannot be forcibly interrupted; another
same-name replacement is rejected until previously retired workers finish.

---

## Full Example

```python
# ── worker.py ──────────────────────────────────────────────────────────────
from latzero import LatZero
import time

worker = LatZero("latzero://worker-1", pool="demo")

@worker.process.register
def add(x, y):
    return x + y

@worker.process.register
def greet(name):
    return f"Hello, {name}!"

print("Worker ready. Registered processes:")
print(worker.process.list("worker-1"))

# Keep alive
try:
    while True:
        time.sleep(1)
except KeyboardInterrupt:
    worker.disconnect()
```

```python
# ── caller.py ──────────────────────────────────────────────────────────────
from latzero import LatZero

caller = LatZero("latzero://caller-1", pool="demo")

# Simple blocking call
result = caller.process.call("worker-1:add", x=10, y=32)
print(result)   # 42

msg = caller.process.call("worker-1:greet", name="World")
print(msg)      # Hello, World!

# Discover what's available
print(caller.process.list())

caller.disconnect()
```

---

## Error Handling

```python
from latzero.utils.exceptions import ServerProtocolError, ServerTimeoutError

try:
    result = caller.process.call("worker-1:add", x=1, y=2)
except ServerProtocolError as e:
    print(f"Handler raised an error: {e}")
except ServerTimeoutError:
    print("Process did not respond in time.")
```

| Server error code       | Meaning                                            |
|-------------------------|----------------------------------------------------|
| `process_not_found`     | No process with that ID is registered in the pool  |
| `process_owner_offline` | The owning client disconnected before responding   |

Direct/self calls return the raw handler value. Returning an application object
such as `{"value": 1, "error": "data"}` does not reinterpret its fields. Raised
handler exceptions, returned awaitables, and JSON-encoding failures instead
produce the wire application result `{"value": null, "error": {...}}` and raise
`ServerProtocolError` at the existing synchronous call boundary. Transport
`error` messages remain distinct from these application results.

The `_timeout` deadline includes sending and terminal completion. A timeout
after acceptance is an uncertain execution outcome, not proof of cancellation;
the client does not replay or automatically reconnect the call.

---

## API Reference

| Method | Description |
|---|---|
| `client.process.register(fn, *, name=None, worker_kind=WorkerKind.THREAD, min_workers=1, max_workers=10, max_queue_size=128)` | Register a synchronous function. Works as decorator or direct call. |
| `client.process.unregister(name)` | Remove a process registration. |
| `client.process.call(process_id, response_to=None, _timeout=5.0, **data)` | Return terminal value for direct/self routing, or acceptance metadata for an explicit third-party recipient. |
| `client.process.broadcast(process_name, response_to=None, **data)` | Call all processes with matching short name. |
| `client.process.list(pattern=None)` | List registered processes, optionally filtered by owner prefix. |
