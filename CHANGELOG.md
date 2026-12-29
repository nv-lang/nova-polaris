# Polaris release notes

## 0.4.0

- Upgrade Oracle, its standard library and runtime together to 0.1.20.
  Projects on Oracle 0.1.19 should keep Polaris 0.3.2 and its lock file.
- Update direct dependencies to HTTP 0.5, TLS 0.5 and Compress 0.4,
  then run `nova update` in each project and commit its lock file.
- Declare or handle `Log` when serving requests or using logging middleware.
  Session dispatch requires both `Random` and `SessionStore`.
- Use `session_for[E]` and `require_jwt_for[E]` to compose middleware
  with other router effects. The original `session` and `require_jwt`
  factories remain available. See [the authentication example](examples/05-auth/src/main.nv).

## 0.3.2

- Declare the generic JSON response receiver as `gen[Serialize]` for
  Oracle 0.1.19 (D514). The response format and the priority of concrete
  implementations are unchanged.

## 0.3.1

- Require HTTP 0.4.1 for explicit deadline conversion.

## 0.3.0

- Requires Nova Oracle 0.1.19. Projects using Oracle 0.1.18 can stay on
  Polaris 0.2.14 with its locked dependencies.
- Request handlers must support execution on worker threads. Propagate
  `forbid SameThread` through middleware and handler factories.
- Rate limiting now protects the shared table during concurrent requests.
- WebSocket close finishes receiver ownership after closing the stream.
- Updated to HTTP 0.4, TLS 0.4 and Compress 0.3.

## 0.2.14

- Added `serve_router_tls_with_config` and `serve_secure_with_config` for
  rotation without rebinding. Each admitted connection takes one snapshot.
  Existing sessions keep their configuration. Validate new credentials before
  publishing them and use a separate stop token for each listener.
- Added optional `ServerPolicy.write_idle_timeout` for fixed and streaming
  TLS responses. Each completed socket write renews the timeout. A stalled
  connection is aborted without retry. Producer pauses do not use the budget.
  The timeout is disabled by default.
- Requires `tls >= 0.3.4, <0.4.0` for `TlsStream.write_all_idle`.

## 0.2.13

- Added `serve_router_tls` and `serve_secure`: governed HTTP/1.1 over TLS on a
  bound listener, with the same request policy and stop/drain semantics as
  `serve_router`. One admission slot covers the handshake through connection
  close; an overloaded server closes TCP without a plaintext 503.
- Added `ServerPolicy.handshake_deadline` (5 s by default) and
  `ServerPolicy.max_header_bytes` (64 KiB by default; excess returns 431).
- A cancelled transport write now stops a governed response after confirmed
  progress only: TLS plaintext may already be consumed before a failed flush.
- Requires `tls >= 0.3.3` for `TlsStream.accept_until`. `http` and `compress`
  pins are unchanged. On Oracle 0.1.17, declare both TLS and compress
  directly in the application manifest for native linking, including HTTP-only servers. See docs/serving.md.

## 0.2.12

- Updated the network read path and twelve smoke-test timeout handlers
  for Oracle 0.1.17 (#2332). Each handler now exits its `with` block using
  `interrupt ()`. The read path records the timeout before exiting so callers
  can still distinguish a deadline from a read error.
- Public signatures and default timeouts are unchanged.

## 0.2.11

- Declared the existing `Time` and `Random` effects on the middleware closures
  in `require_jwt`, `session`, access logging and rate limiting for Oracle
  0.1.17 (#2149). Public signatures
  and dependency versions are unchanged.
- Updated the auth and mini-service examples to return read-only JWT secret
  bytes. The mini-service looks up users and articles under its mutex, keeps
  the first matching slug, and copies only the requested page. A nonpositive
  limit returns an empty page.
