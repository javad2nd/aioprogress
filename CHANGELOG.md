# Changelog

## 0.2.3

Public API is unchanged from 0.2.2.3 (the PyPI release consumers pin);
this release syncs the PyPI-only `Progress.call()` back into the
repository and fixes correctness bugs underneath. New options are
additive and opt-in.

### Fixed
- `Progress` speed/ETA were off by exactly the `interval` factor
  (e.g. 10x at `interval=10`): `last_edit` was overwritten before the
  division. Async callbacks are now coalesced (latest update wins)
  instead of piling up as unbounded tasks, and creating `Progress`
  outside a running loop no longer calls `asyncio.get_event_loop()`.
- `fetch_info` no longer downloads the whole file into memory when a
  server ignores the Range header: the partial GET reads at most
  `partial_size` bytes, and it is skipped entirely when HEAD already
  returned filename, size and a specific MIME type. A rejected HEAD
  (403/405) now falls back to partial GET, and a 206 response sets
  `supports_resume`.
- Resume works with default settings again (the existing-file check ran
  before the resume offset was computed and raised `FileExistsError`
  for partial files). A Range request answered with a full 200 body or
  a mismatched `Content-Range` restarts cleanly instead of appending
  corrupt data; truncated downloads fail (and resume on retry) instead
  of reporting `COMPLETED`.
- Bare-filename output paths and not-yet-existing output directories
  work.
- Server-supplied filenames are sanitized (no path traversal via
  `Content-Disposition`).
- Retries only happen for transient failures (timeouts, connection
  errors, 408/429/5xx, honoring `Retry-After`); validation errors,
  existing files and other 4xx raise immediately.
- Cancel works while paused; cancelling the calling task propagates
  `CancelledError` instead of being swallowed. Event-handler errors
  are logged instead of silently swallowed.
- One shared HTTP session/connection pool per download (metadata fetch
  and download), bounded internal chunk size when `chunk_size=-1`.
- `DownloadManager` auto IDs no longer collide after removals,
  duplicate explicit IDs raise, and finished downloads are not
  re-downloaded by a second `start_all()`.
- Speed tester: connector created lazily and recreated after `close()`
  (reuse works), duration tests are not killed by the default total
  timeout, progress callbacks throttled, 4xx not retried, continuous
  monitoring respects its deadline.
- Packaging: `requires-python >=3.9` (was `>=3.7`, which the code never
  satisfied), dependency floors for aiohttp/aiofiles, SOCKS support as
  the `aioprogress[socks]` extra.

### Added
- Audit hardening (2026-12-23, still 0.2.3, API/defaults unchanged):
  same-output-path downloads serialize process-wide instead of
  interleaving writes; config reprs redact proxy auth/headers;
  resume sends If-Range (ETag/Last-Modified) so a changed resource
  restarts instead of splicing versions; disk-space precheck with
  terminal ENOSPC/permission errors; retry backoff jitter + cap;
  DownloadManager uses a bounded worker pool, with opt-in
  `max_queued` and `shared_session` (+ `close()`); AsyncDownloader
  accepts an injected `session=`; opt-in `expected_sha256`
  verification; opt-in SSRF guard `allow_private_hosts=False` on
  DownloadConfig/FetchConfig; Progress uses a monotonic clock with
  opt-in `speed_smoothing` EMA; `py.typed` and `aioprogress[magic]`
  extra.
- `DownloadConfig(atomic_output=True)` (opt-in): download into
  `<output>.part` and rename into place on completion.
- `SyncProgress` (sync `__call__`, sync callbacks only) and
  `AsyncProgress` (async `__call__`, awaitable instance for
  libraries like Pyrogram) alongside the hybrid `Progress`.
- `Progress.reset()`, `FetchConfig.proxy_headers`, optional shared
  `session=` for `URLInfoFetcher`.
- Speed-test and event classes exported from the package root.
- Test suite (`python -m unittest discover -s tests`) running against
  a local server.
