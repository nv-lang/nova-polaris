# Polaris release notes

## 0.2.11

- Declared the existing `Time` and `Random` effects on the middleware closures
  in `require_jwt`, `session`, access logging and rate limiting for Oracle
  0.1.17 (#2149). Public signatures
  and dependency versions are unchanged.
- Updated the auth and mini-service examples to return read-only JWT secret
  bytes. The mini-service looks up users and articles under its mutex, keeps
  the first matching slug, and copies only the requested page. A nonpositive
  limit returns an empty page.
