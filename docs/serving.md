# Serving: `ServerPolicy`, the accept loop, background tasks

**English** | [Русский](serving.ru.md)

This page covers what happens **around** a `Router` once you have one:
binding a socket and running the accept loop, the knobs that make that loop
production-shaped (keep-alive, deadlines, body caps, admission control),
streaming/SSE responses, and FastAPI-`BackgroundTasks`-style deferred work.

Source: [`src/net/serve.nv`](../src/net/serve.nv),
[`src/net/config.nv`](../src/net/config.nv), [`src/net/servernet.nv`](../src/net/servernet.nv),
[`src/serve/serve.nv`](../src/serve/serve.nv), [`src/background.nv`](../src/background.nv).

---

## Contents

- [Layers: `polaris.net` vs `polaris.serve`](#layers-polarisnet-vs-polarisserve)
- [`ServerPolicy`](#serverpolicy)
- [Running the accept loop](#running-the-accept-loop)
- [HTTPS](#https)
- [Streaming and SSE](#streaming-and-sse)
- [Background tasks](#background-tasks)
- [The `Log` effect](#the-log-effect)
- [Related documents](#related-documents)

---

## Layers: `polaris.net` vs `polaris.serve`

The wire layer (`polaris.net` — accept loop, keep-alive, deadlines, body-size
cap, chunked decode) **never** imports `Router`/routing (a lower layer never
depends on a higher one) — `serve`/`serve_connection`/`handle_connection`
there take a plain `fn([]u8) -> ServerResponse` byte-level callback instead.
`polaris.serve.serve_router`/`.handle_connection_router` are the thin
`Router`-taking convenience wrappers almost every application actually
calls — the ones used throughout this doc set.

## `ServerPolicy`

```nova
test "serving: ServerPolicy documented defaults + fluent tuning" {
    ro p = ServerPolicy.new()
    assert(p.max_inflight() == 16)
    assert(p.reject_with_503() == true)
    assert(p.max_requests_per_conn() == 100)
    assert(p.max_body_bytes() == 1048576)

    mut q = ServerPolicy.new()
    q.max_inflight(64).max_body_bytes(4 * 1024 * 1024)
    assert(q.max_inflight() == 64)
    assert(q.max_body_bytes() == 4194304)
}
```

Every accept-loop/connection knob lives on one fluent `value` record:

| Knob | Default | Meaning |
|---|---|---|
| `max_inflight` | 16 | connections handled concurrently before admission rejects |
| `reject_with_503` | `true` | an over-budget accept gets a real `503` (vs. a bare close) |
| `max_requests_per_conn` | 100 | requests served on one keep-alive connection before forced `Connection: close` |
| `handshake_deadline` | 5s | TLS handshake budget |
| `write_idle_timeout` | disabled | Maximum wait per TLS socket write |
| `max_header_bytes` | 65536 | request line and headers including the final CRLF, excess returns 431 |
| `header_deadline` / `read_deadline` | 5s / 5s | slowloris mitigation — header block / body read, each its own window |
| `idle_deadline` | 60s | how long an open keep-alive connection may sit idle |
| `max_body_bytes` | 1 MiB | request body cap — exceeding it is `413`, never an unbounded buffer grow |
| `max_multipart_parts`/`_part_size`/`_total_bytes` | 256 / 8 MiB / 32 MiB | forwarded to `Multipart.from_request`, see [handlers-response.md](handlers-response.md#multipartform-data) |
| `panic_response` | `InternalError500` | what a caught handler panic answers with |

Every field has a `@x()` getter and a fluent `mut @x(v) -> @` setter — chain
several on one `mut` binding, as `q` does above.

## Running the accept loop

```nova
fn serving_main(consume listener TcpListener, consume single TcpStream, app Router) Net Time Detach -> () {
    serve_router(listener, app, ServerPolicy.new())
    ro _ = handle_connection_router(single, app)
}
```

- **`serve_router(listener, router, policy)`** — the reusable accept loop:
  bind once, `detach` a fiber per accepted connection (bounded-concurrent,
  admission-gated by `max_inflight` via a `Semaphore`), each connection
  loops reading governed requests (`ServerPolicy`'s deadlines/body-cap/
  chunked-decode already applied) and serving them keep-alive. A transient
  `accept()` error backs off briefly and keeps looping rather than taking
  the whole server down; an over-admission accept optionally answers a real
  `503` (`policy.reject_with_503()`). Needs `Net`, `Time` (for the
  deadlines), and `Detach` (it spawns orphan fibers per connection).
- **`handle_connection_router(stream, router)`** — single-shot
  `Connection: close`, one request per already-accepted connection. No
  keep-alive/deadlines/policy — the low-level building block `serve_router`
  is built from, useful when you already own the accept loop yourself (a
  test harness, an embedding host).

A caught handler panic is answered per `policy.panic_response()`
(`InternalError500` by default — an honest `500`, keeping the connection
alive for the *next* request if both sides had agreed to keep-alive) and
logged through the ambient [`Log` effect](#the-log-effect) (stdout by
default, redirectable in tests — see below).

See [`overview.md`](overview.md#minimal-server) for the minimal end-to-end
`main()` this function's own doc-comment abbreviates.

## HTTPS

With Oracle 0.1.17, add the following lines under `[dependencies]` in the
application's `nova.toml`, even for a plain HTTP server. The linker needs
both direct dependencies to include the native TLS and compression functions.

```toml
tls = { git = "https://github.com/nv-lang/nova-tls", version = ">=0.3.4, <0.4.0" }
compress = { git = "https://github.com/nv-lang/nova-compress", version = "0.2" }
```

Call from a function with `Net Time Detach`. The server consumes a bound
`TcpListener`. Supply a `tls.ServerConfig`, a `Router` and an optional
`CancelToken` for shutdown.

```nova
import polaris.serve.{serve_router_tls}
import polaris.net.{ServerPolicy}
import std.time.duration

mut policy = ServerPolicy.new()
policy.max_inflight(32)
policy.handshake_deadline(5.to_seconds())
policy.max_header_bytes(65536)
policy.max_body_bytes(33554432)
policy.read_deadline(10.to_seconds())
policy.idle_deadline(30.to_seconds())
policy.max_requests_per_conn(100)
serve_router_tls(listener, tls_cfg, app, policy, stop: Some(stop))
```

The runtime closes TCP when a pending read is cancelled. If a deadline
expires inside `Net.read`, the server aborts TLS without further writes.
A missing `close_notify` signals possible truncation. Only a fully framed
HTTP message can be used after such a disconnect. A 408 response
is not guaranteed. Partial requests never reach the handler.

One absolute handshake deadline covers both reads and writes. It ends
before HTTP. On normal close the server allows one second to flush
`close_notify` and never retries after cancellation. A single owner writes
the response and closes TLS. This budget does not limit response streaming.

One slot covers the handshake through connection close. Overload closes
TCP before TLS without a plaintext 503. Cancelling `stop` stops acceptance
and allows `graceful_drain` for existing connections, as in `serve_router`.

Offer only HTTP/1.1 via ALPN or leave the list empty. Requests are sequential.
Set `max_requests_per_conn(1)` for one request per connection. The idle clock
runs until the first byte, followed by separate header and body deadlines.
The example bounds the decoded body at 32 MiB for Content-Length and chunked
requests. The writer sends `StreamBody` responses incrementally. Raw TCP
upgrade hooks are unavailable over TLS. The existing `serve_tls(addr,
tls_cfg, app)` still handles one request per connection.

Set `policy.write_idle_timeout(5.to_seconds())` to bound each socket write
during HTTPS responses. The server starts a new budget for the next piece
after a successful write. The limit covers interim replies, headers, body
chunks and the final chunk. It excludes time spent waiting for the producer.
On expiry the server aborts the connection without retrying the write or
sending a TLS alert. A nonpositive duration disables the limit. Plain HTTP
is unchanged.

### Rotating the certificate and key

Use `serve_router_tls_with_config` to update credentials without rebinding the
listener. Each connection calls `current` once after admission and before its
handshake. Rejected connections skip the call. Existing sessions keep their
configuration, including later requests on a keep-alive connection.

Prepare `ro current = current_pair(pairs)` before starting the server fibers.
Two listeners can share the same source. Give each listener a separate
`CancelToken` because a token binds to only one live scope. Each listener
has its own admission limit.

The provider runs in the connection fiber. Keep I/O out of it. Validate the
new pair in the application before calling `pairs.install(cert, key)` on a
mutable source. On failure, keep the previous pair. This example copies both
buffers under one lock and releases the lock before the handshake.

```nova
import std.net.{TcpListener}
import std.runtime.sync.{Mutex}
import tls.{ServerConfig}
import polaris.{Router}
import polaris.net.{ServerPolicy}
import polaris.serve.{serve_router_tls_with_config}

#share
type PairSource priv {
    ro lock Mutex
    #guarded_by(lock) mut cert []u8
    #guarded_by(lock) mut key []u8
}

fn PairSource.new(cert []u8, key []u8) -> PairSource => {
    lock: Mutex.new(), cert: cert.clone(), key: key.clone()
}

fn PairSource mut @install(cert []u8, key []u8) {
    consume g = @lock.lock()
    @cert = cert.clone()
    @key = key.clone()
}

fn PairSource @get() -> ServerConfig {
    consume g = @lock.lock()
    ServerConfig.new(@cert.clone(), @key.clone())
}

fn current_pair(view PairSource) -> fn() forbid Exclusive -> ServerConfig => || view.get()

fn start(consume listener TcpListener, current fn() forbid Exclusive -> ServerConfig,
         stop CancelToken, app Router, policy ServerPolicy) Net Time Detach {
    serve_router_tls_with_config(listener, current, app, policy, stop: Some(stop))
}
```

## Streaming and SSE

```nova
test "serving: SSE — text/event-stream headers + event/data framing" {
    mut r = Router[()].new()
    r.get("/events", fn(req ServerRequest) -> ServerResponse {
        ro chunks [][]u8 = [sse_event("tick", "1"), sse_event("done", "bye")]
        ServerResponse.sse(StreamBody.from_chunks(chunks))
    })!!
    ro wire = serve_once(r, get_req("/events"))
    ro s = wire_str(wire)
    assert(s.contains("content-type: text/event-stream"))
    assert(s.contains("event: tick\ndata: 1\n\n"))
    assert(s.ends_with("0\r\n\r\n"))
}
```

`ServerResponse.stream(status, headers, producer)` builds a
`Transfer-Encoding: chunked` response for any body whose total length isn't
known ahead of time; `.sse(producer)` is the `text/event-stream`
specialization (sets the standard no-cache headers). `StreamBody` is a pull
source — `stream_body(f)` wraps a closure returning `Option[[]u8]` (`None` =
end of stream; the body may block the calling fiber, e.g. a `ChanReader.recv()`
loop, which under the M:N runtime parks only that connection's fiber, not
the whole event loop); `StreamBody.from_chunks(list)` (used above) is the
convenience form over a pre-built, finite chunk list. `sse_event(event, data)`
formats one SSE wire event.

The live socket writer pushes each chunk with its own `write_all` — true
incremental delivery, with write-backpressure coming for free from the
existing `Net.write` park-on-full-buffer behavior (no bespoke flow-control
mechanism). `serve_once` (used in the test above, and everywhere else in
this doc set) fully **drains** the producer into one buffer instead — the
resulting wire bytes are byte-identical to what a live client receives, just
materialized eagerly rather than pushed incrementally, which is exactly what
makes it usable in a socket-free test.

## Background tasks

```nova
test "serving: BackgroundTasks run AFTER the response, in FIFO order" {
    mut order []int = []
    mut bg = BackgroundTasks.new()
    bg.add(|| { order.push(1) })
    bg.add(|| { order.push(2) })
    assert(bg.task_count() == 2)
    bg.drain() // the connection driver calls this once the response bytes are on the wire
    assert(order.len() == 2)
    assert(order[0] == 1)
    assert(order[1] == 2)
}
```

FastAPI's `BackgroundTasks`, built entirely on the language's own
`spawn`/`supervised` — no special machinery underneath: background tasks
behave exactly like ordinary concurrent Nova code. `bg.add(task)` queues a `fn() -> ()`, FIFO;
`resp.background(bg)` (a `mut @background(tasks) -> @` fluent setter on
`ServerResponse`) attaches the collector to a response. The connection
driver (`handle_connection`/`serve_connection`) calls `@drain()` **after**
the response bytes are fully written to the client — queued work never adds
handler latency. Tasks run **one at a time**, each in its own `supervised`
scope: a panicking task is contained (logged through the ambient
[`Log` effect](#the-log-effect), stdout by default), does not stop tasks
queued after it, and does not crash the process.

## The `Log` effect

```nova
test "serving: Log — info/error lines captured, no stdout scraping" {
    mut lines []str = []
    with Log = capture_log(lines) {
        Log.info("hello")
        Log.error("boom")
    }
    assert(lines.len() == 2)
    assert(lines[0] == "hello")
    assert(lines[1] == "boom")
}
```

`Log` (`src/log.nv`) is the ONE ambient logging capability this package
uses — `info` for routine lines (the [`log` battery](batteries.md#log)'s
per-request line), `error` for failures a human should see (a background
task's panic/throw above, and a handler panic caught by recover-500). It
replaced three independent hand-rolled sink copies (`BackgroundTasks`'s own
`@emit`/`@sink`, the `log` battery's own `emit`/`@sink`,
`ServerPolicy`'s own `panic_emit`/`@panic_sink`) — Plan 222.20 §Q3.

Production code never installs a handler explicitly: `real_log()` is
`#default_handler` (D431) — both levels go to stdout, lazily, on first
ambient use. Tests redirect with `with Log = capture_log(lines) { ... }`
(`lines` is a `Vec[str]`, appended to IN CALL ORDER — no stdout scraping).
Every call site in this package (`BackgroundTasks.@drain()`, the `log`
battery's `log_apply`, `run_request`'s recover-500 path) calls
`Log.info`/`Log.error` as a **raw effect op**, not through a Log-declaring
named function — `--strict-effects` does not check a raw op against the
caller's own effect row, so none of those functions carry `Log` in their
signature; only `Time`/`Net`/whatever else they already needed shows up
there.

## Related documents

**Full example:** [`examples/09-graceful`](../examples/09-graceful) — `ServerPolicy`'s knobs and `BackgroundTasks` running for real (see also [`01-hello`](../examples/01-hello) for the minimal accept-loop shape and [`07-sse-stream`](../examples/07-sse-stream) for streaming/SSE).

- [handlers-response.md](handlers-response.md) — `ServerResponse`, the value `serve_router` ultimately writes
- [errors.md](errors.md) — how a caught panic and `HttpError`s differ in shape
- [roadmap.md](roadmap.md) — the graceful-shutdown deadline-drain for background tasks (not wired yet)
- [`src/net/`](../src/net), [`src/serve/serve.nv`](../src/serve/serve.nv), [`src/background.nv`](../src/background.nv), [`src/background_test.nv`](../src/background_test.nv)
