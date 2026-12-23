from __future__ import annotations

import asyncio
import errno
import hashlib
import logging
import os
import random
import shutil
import typing
from dataclasses import dataclass, field
from os.path import basename, dirname, join
from re import search
from time import time
from urllib.parse import unquote, urlparse

import aiofiles
import aiofiles.os
import aiohttp

from ._proxy import build_connector, proxy_request_kwargs
from ._security import ensure_url_allowed
from .events import (
    DownloadCancelledEvent, DownloadCompleteEvent, DownloadEvent,
    DownloadFailureEvent, DownloadPausedEvent, DownloadResumedEvent,
    DownloadRetryEvent, DownloadStartEvent, DownloadState,
    DownloadTimeoutEvent, DownloadValidationEvent,
)
from .fetch_info import FetchConfig, URLInfo, URLInfoFetcher
from .progress import Progress

logger = logging.getLogger(__name__)

# Chunk size used when chunk_size <= 0 ("as fast as possible"): bounded so
# a fast connection cannot hand us an arbitrarily large in-memory chunk.
_DEFAULT_CHUNK_SIZE = 256 * 1024

# One lock per output path (process-wide): two downloads writing the
# same file concurrently would interleave/corrupt each other, so they
# serialize instead. Refcounted so the registry does not grow forever.
_path_locks: dict[str, asyncio.Lock] = {}
_path_lock_refs: dict[str, int] = {}


class _PathLock:
    def __init__(self, path: str):
        self.key = os.path.abspath(path)

    async def __aenter__(self):
        lock = _path_locks.get(self.key)
        if lock is None:
            lock = _path_locks[self.key] = asyncio.Lock()
        _path_lock_refs[self.key] = _path_lock_refs.get(self.key, 0) + 1
        self._lock = lock
        await lock.acquire()
        return self

    async def __aexit__(self, *exc):
        self._lock.release()
        refs = _path_lock_refs.get(self.key, 1) - 1
        if refs <= 0:
            _path_lock_refs.pop(self.key, None)
            _path_locks.pop(self.key, None)
        else:
            _path_lock_refs[self.key] = refs


# HTTP statuses worth retrying; other 4xx are terminal.
_RETRYABLE_STATUSES = {408, 425, 429, 500, 502, 503, 504}


@dataclass
class DownloadConfig:
    """
    Configuration class for download behavior and parameters.

    Attributes:
        chunk_size: Size of data chunks to read at once (bytes). Use -1 to
            read with a bounded internal chunk size (256 KiB).
        timeout: HTTP client timeout configuration
        max_retries: Maximum number of retry attempts on failure
        retry_delay: Base delay between retries (exponential backoff)
        resume_downloads: Whether to resume partially downloaded files
        overwrite_existing: Whether to overwrite existing complete files
        validate_ssl: Whether to validate SSL certificates
        headers: Additional HTTP headers to send with requests
        allowed_extensions: Set of allowed file extensions (empty = allow all)
        validate_content_type: Whether to validate response content type
        expected_content_types: Set of expected content type prefixes
        progress_interval: Minimum time between progress updates (seconds)
        progress_kwargs: Progress object kwargs
        auto_create_dirs: Whether to automatically create output directories
        proxy_url: HTTP/HTTPS/SOCKS proxy URL (e.g., 'http://proxy.example.com:8080')
        proxy_auth: Proxy authentication (username, password) tuple
        proxy_headers: Additional headers to send to proxy
        trust_env: Whether to trust environment variables for proxy configuration
        atomic_output: Download into ``<output>.part`` and rename into
            place on completion, so a partial file is never mistaken for
            a finished one. Resume then continues from the .part file.
            Default False keeps the historical direct-write behavior.
        expected_sha256: Optional hex digest; when set, the finished
            file is hashed and a mismatch raises instead of completing.
        allow_private_hosts: Set False to refuse URLs resolving to
            private/loopback/link-local addresses (SSRF guard for
            user-supplied URLs). Default True keeps historical behavior.

    Example:
        >>> config = DownloadConfig(
        ...     chunk_size=16384,
        ...     max_retries=5,
        ...     allowed_extensions={'mp4', 'mkv', 'avi'},
        ...     headers={'User-Agent': 'MyDownloader/1.0'},
        ...     proxy_url='http://proxy.example.com:8080',
        ...     proxy_auth=('username', 'password')
        ... )
    """
    chunk_size: int = -1
    timeout: aiohttp.ClientTimeout = field(default_factory=lambda: aiohttp.ClientTimeout(total=300))
    max_retries: int = 3
    retry_delay: float = 1.0
    resume_downloads: bool = True
    overwrite_existing: bool = False
    validate_ssl: bool = True
    headers: dict = field(default_factory=dict, repr=False)
    allowed_extensions: set = field(default_factory=set)
    validate_content_type: bool = False
    expected_content_types: set = field(default_factory=set)
    progress_interval: float = 1.0
    progress_kwargs: dict = field(default_factory=dict)
    auto_create_dirs: bool = True
    proxy_url: typing.Optional[str] = None
    proxy_auth: typing.Optional[typing.Tuple[str, str]] = field(
        default=None, repr=False)
    proxy_headers: dict = field(default_factory=dict, repr=False)
    trust_env: bool = True
    atomic_output: bool = False
    expected_sha256: typing.Optional[str] = None
    allow_private_hosts: bool = True

    def __post_init__(self):
        # Copy mutable inputs so later caller-side mutation (or sharing
        # one config between downloads) cannot change behavior mid-flight.
        self.headers = dict(self.headers)
        self.proxy_headers = dict(self.proxy_headers)
        self.progress_kwargs = dict(self.progress_kwargs)
        self.allowed_extensions = {
            str(ext).lower().lstrip('.') for ext in self.allowed_extensions}
        self.expected_content_types = {
            str(ct).lower() for ct in self.expected_content_types}
        if self.expected_sha256 is not None:
            digest = str(self.expected_sha256).strip().lower()
            if len(digest) != 64 or any(c not in '0123456789abcdef'
                                         for c in digest):
                raise ValueError("expected_sha256 must be a 64-char hex digest")
            self.expected_sha256 = digest


class AsyncDownloader:
    """
    High-performance async file downloader with resume capability, proxy
    support, and comprehensive event handling.

    Supports downloading files from HTTP/HTTPS URLs with features like:
    - Resume interrupted downloads
    - Progress tracking with callbacks
    - Cancellation and pause/resume
    - File validation (extensions, content types) using URLInfo from fetch_info
    - Automatic retry with exponential backoff (transient failures only)
    - SSL validation control
    - HTTP/HTTPS/SOCKS proxy support
    - Environment proxy configuration
    - Comprehensive event system for monitoring download lifecycle

    Args:
        url: URL to download from
        output_path: Local path to save file (file or directory)
        config: Download configuration options
        progress_callback: Function to call with progress updates
        on_start/on_complete/on_failure/on_timeout/on_retry/on_cancel/
        on_pause/on_resume/on_validation: optional event handlers, sync
        or async, receiving the corresponding event object.

    Example:
        >>> async with AsyncDownloader(
        ...     "https://example.com/video.mp4",
        ...     "./downloads/",
        ...     progress_callback=progress_cb,
        ... ) as downloader:
        ...     file_path = await downloader.start()
    """

    def __init__(
            self,
            url: str,
            output_path: str,
            config: DownloadConfig = None,
            progress_callback: typing.Optional[callable] = None,
            on_start: typing.Optional[typing.Callable] = None,
            on_complete: typing.Optional[typing.Callable] = None,
            on_failure: typing.Optional[typing.Callable] = None,
            on_timeout: typing.Optional[typing.Callable] = None,
            on_retry: typing.Optional[typing.Callable] = None,
            on_cancel: typing.Optional[typing.Callable] = None,
            on_pause: typing.Optional[typing.Callable] = None,
            on_resume: typing.Optional[typing.Callable] = None,
            on_validation: typing.Optional[typing.Callable] = None,
            session: typing.Optional[aiohttp.ClientSession] = None
    ):
        self.url = url
        self.output_path = output_path
        self.config = config or DownloadConfig()
        self.progress = Progress(progress_callback, self.config.progress_interval,
                                 **self.config.progress_kwargs)
        self.state = DownloadState.PENDING
        self.downloaded_bytes = 0
        self.total_bytes = 0
        self.session: aiohttp.ClientSession = None
        self._external_session = session
        self._owns_session = session is None
        self.fetcher: typing.Optional[URLInfoFetcher] = None
        self.cancel_event = asyncio.Event()
        self.pause_event = asyncio.Event()
        self.current_task: asyncio.Task = None
        self.resume_position = 0
        self.url_info: URLInfo = None
        self.start_time: float = 0.0
        self._last_error: typing.Optional[BaseException] = None
        self._cancel_requested = False
        self._resolved_output_path: typing.Optional[str] = None
        self._wrote_file = False

        self.on_start = on_start
        self.on_complete = on_complete
        self.on_failure = on_failure
        self.on_timeout = on_timeout
        self.on_retry = on_retry
        self.on_cancel = on_cancel
        self.on_pause = on_pause
        self.on_resume = on_resume
        self.on_validation = on_validation

    async def _emit_event(self, event: DownloadEvent):
        """Emit an event to the appropriate handler if it exists."""
        handler_map = {
            DownloadStartEvent: self.on_start,
            DownloadCompleteEvent: self.on_complete,
            DownloadFailureEvent: self.on_failure,
            DownloadTimeoutEvent: self.on_timeout,
            DownloadRetryEvent: self.on_retry,
            DownloadCancelledEvent: self.on_cancel,
            DownloadPausedEvent: self.on_pause,
            DownloadResumedEvent: self.on_resume,
            DownloadValidationEvent: self.on_validation,
        }
        handler = handler_map.get(type(event))
        if handler and callable(handler):
            try:
                if asyncio.iscoroutinefunction(handler):
                    await handler(event)
                else:
                    handler(event)
            except asyncio.CancelledError:
                raise
            except Exception:
                # A broken handler must not kill the download, but it
                # should not fail silently either.
                logger.exception("Download event handler failed for %s",
                                 type(event).__name__)

    async def __aenter__(self):
        """Set up one shared HTTP session and fetch URL metadata.

        With an injected ``session=`` the caller's session/pool is
        reused (and not closed here); connector-level config such as
        proxy_url/validate_ssl then belongs to that session, while
        per-request proxy settings still apply.
        """
        await ensure_url_allowed(self.url, self.config.allow_private_hosts)
        if self._external_session is not None:
            self.session = self._external_session
            self._owns_session = False
        else:
            connector = build_connector(self.config.validate_ssl,
                                        self.config.proxy_url,
                                        self.config.proxy_auth)
            self.session = aiohttp.ClientSession(
                connector=connector,
                timeout=self.config.timeout,
                headers=self.config.headers,
                trust_env=self.config.trust_env,
            )
            self._owns_session = True
        try:
            fetch_config = FetchConfig(
                timeout=self.config.timeout,
                headers=self.config.headers,
                validate_ssl=self.config.validate_ssl,
                proxy_url=self.config.proxy_url,
                proxy_auth=self.config.proxy_auth,
                proxy_headers=self.config.proxy_headers,
                trust_env=self.config.trust_env,
                allow_private_hosts=self.config.allow_private_hosts,
            )
            # Share the download session/pool with the metadata fetcher
            # instead of opening a second session per download.
            self.fetcher = URLInfoFetcher(fetch_config, session=self.session)
            self.url_info = await self.fetcher.fetch_info(self.url)
        except BaseException:
            if self._owns_session:
                await self.session.close()
            self.session = None
            raise
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Clean up the HTTP session (unless caller-owned)."""
        if self.session and self._owns_session:
            await self.session.close()
        self.session = None

    def _get_filename_from_response(self, response: aiohttp.ClientResponse) -> str:
        """Extract a sanitized filename from response headers or the URL."""
        if disposition := response.headers.get("Content-Disposition"):
            if match := search(r"filename[*]?=[\"']?([^\"';]+)[\"']?", disposition):
                name = URLInfoFetcher._sanitize_filename(match.group(1))
                if name:
                    return name
        return self._filename_from_url()

    def _filename_from_url(self) -> str:
        path = unquote(urlparse(self.url).path)
        name = URLInfoFetcher._sanitize_filename(basename(path))
        if name:
            return name
        if self.url_info is not None and self.url_info.extension:
            return f"download.{self.url_info.extension}"
        return "download"

    async def _validate_file(self, url_info: URLInfo) -> tuple[bool, str]:
        """Validate file against configured restrictions using URLInfo."""
        if url_info is None:
            return True, ""
        if self.config.allowed_extensions and url_info.extension:
            ext = url_info.extension.lower()
            if ext not in self.config.allowed_extensions:
                await self._emit_event(DownloadValidationEvent(
                    url=self.url, output_path=self.output_path, timestamp=time(),
                    state=self.state, validation_type="extension", is_valid=False,
                    message=f"Extension '{ext}' not allowed"))
                return False, f"Extension '{ext}' not allowed"

        if (self.config.validate_content_type and self.config.expected_content_types
                and url_info.mime_type):
            if not any(ct in url_info.mime_type.lower()
                       for ct in self.config.expected_content_types):
                await self._emit_event(DownloadValidationEvent(
                    url=self.url, output_path=self.output_path, timestamp=time(),
                    state=self.state, validation_type="content_type", is_valid=False,
                    message=f"Content type '{url_info.mime_type}' not allowed"))
                return False, f"Content type '{url_info.mime_type}' not allowed"

        await self._emit_event(DownloadValidationEvent(
            url=self.url, output_path=self.output_path, timestamp=time(),
            state=self.state, validation_type="all", is_valid=True,
            message="File validation passed"))
        return True, ""

    async def _resolve_output_path(self, filename: str) -> str:
        """Resolve directory-vs-file output and create parent dirs."""
        if self._resolved_output_path:
            return self._resolved_output_path
        output = self.output_path
        if output.endswith(('/', os.sep)) or await aiofiles.os.path.isdir(output):
            output = join(output, filename)
        parent = dirname(output)
        if parent and self.config.auto_create_dirs:
            try:
                await aiofiles.os.makedirs(parent, exist_ok=True)
            except OSError as e:
                raise OSError(f"Failed to create directory {parent}: {e}")
        self._resolved_output_path = output
        self.output_path = output
        return output

    def _work_path(self, output_path: str) -> str:
        return output_path + ".part" if self.config.atomic_output else output_path

    async def _existing_size(self, path: str) -> int:
        try:
            if await aiofiles.os.path.exists(path):
                stat = await aiofiles.os.stat(path)
                return stat.st_size
        except OSError:
            pass
        return 0

    async def _plan_resume(self, output_path: str) -> int:
        """Decide the resume offset, enforcing overwrite policy.

        Returns the byte offset to resume from (0 = fresh download).
        Raises FileExistsError for a complete existing file when
        overwrite is disabled, or for a partial file that cannot be
        resumed and may not be overwritten.
        """
        work_path = self._work_path(output_path)
        existing = await self._existing_size(work_path)
        total = self.url_info.size if self.url_info else None

        if self.config.atomic_output:
            # A finished output file already in place counts as existing.
            final_existing = await self._existing_size(output_path)
            if final_existing and not self.config.overwrite_existing:
                raise FileExistsError(f"File already exists: {output_path}")

        if not existing:
            return 0
        if total and existing >= total:
            if not self.config.overwrite_existing:
                raise FileExistsError(f"File already exists: {output_path}")
            return 0  # overwrite from scratch
        # Partial file.
        can_resume = bool(self.config.resume_downloads
                          and self.url_info and self.url_info.supports_resume)
        if can_resume:
            return existing
        if self.config.overwrite_existing or self._wrote_file:
            # _wrote_file: the partial is our own from a failed attempt in
            # this session, so restarting over it needs no permission.
            return 0
        raise FileExistsError(
            f"File already exists (partial, resume unavailable): {output_path}")

    async def _make_request(self, headers: dict = None) -> aiohttp.ClientResponse:
        request_headers = {**self.config.headers, **(headers or {})}
        return await self.session.get(
            self.url, headers=request_headers,
            **proxy_request_kwargs(self.config.proxy_url,
                                   self.config.proxy_auth,
                                   self.config.proxy_headers))

    @staticmethod
    def _is_retryable(error: BaseException) -> bool:
        if isinstance(error, (ValueError, FileExistsError)):
            return False
        if isinstance(error, OSError) and error.errno in (
                errno.ENOSPC, errno.EACCES, errno.EPERM, errno.EROFS):
            return False
        if isinstance(error, aiohttp.ClientResponseError):
            return error.status in _RETRYABLE_STATUSES or error.status >= 500
        return True

    @staticmethod
    def _retry_after(error: BaseException) -> typing.Optional[float]:
        if isinstance(error, aiohttp.ClientResponseError) and error.headers:
            value = error.headers.get('Retry-After')
            if value and value.isdigit():
                return min(float(value), 300.0)
        return None

    async def download(self) -> typing.Optional[str]:
        """
        Execute the download with retry logic and event handling.

        Returns the path to the downloaded file, or None if cancelled.
        Transient failures are retried with exponential backoff (honoring
        Retry-After); terminal failures (validation, existing file, most
        4xx) raise immediately.
        """
        if not self.session:
            raise RuntimeError("Use async context manager or call __aenter__ first")

        for attempt in range(self.config.max_retries + 1):
            try:
                if attempt > 0:
                    self.state = DownloadState.RETRYING
                    delay = self._retry_after(self._last_error)
                    if delay is None:
                        # Exponential backoff with jitter so concurrent
                        # downloads do not retry in lockstep; capped.
                        delay = min(
                            self.config.retry_delay * (2 ** (attempt - 1)),
                            300.0) * random.uniform(0.5, 1.5)
                    await self._emit_event(DownloadRetryEvent(
                        url=self.url, output_path=self.output_path,
                        timestamp=time(), state=self.state, attempt=attempt,
                        max_attempts=self.config.max_retries, delay=delay,
                        last_error=self._last_error))
                    await asyncio.sleep(delay)

                self.state = DownloadState.DOWNLOADING
                return await self._download_file()

            except asyncio.CancelledError:
                raise
            except asyncio.TimeoutError as e:
                self._last_error = e
                await self._emit_event(DownloadTimeoutEvent(
                    url=self.url, output_path=self.output_path, timestamp=time(),
                    state=self.state, timeout_type="total", attempt=attempt + 1,
                    will_retry=attempt < self.config.max_retries))
                if attempt == self.config.max_retries:
                    self.state = DownloadState.FAILED
                    raise
            except Exception as e:
                self._last_error = e
                retryable = self._is_retryable(e)
                will_retry = retryable and attempt < self.config.max_retries
                await self._emit_event(DownloadFailureEvent(
                    url=self.url, output_path=self.output_path, timestamp=time(),
                    state=self.state, error=e, attempt=attempt + 1,
                    will_retry=will_retry))
                if not will_retry:
                    self.state = DownloadState.FAILED
                    raise

    async def _download_file(self) -> typing.Optional[str]:
        """Core download implementation with resume and verification."""
        self.start_time = time()

        filename = (self.url_info.filename if self.url_info else None) \
            or self._filename_from_url()
        filename = URLInfoFetcher._sanitize_filename(filename) or "download"

        valid, error_msg = await self._validate_file(self.url_info)
        if not valid:
            raise ValueError(error_msg)

        output_path = await self._resolve_output_path(filename)
        work_path = self._work_path(output_path)
        # Serialize downloads targeting the same output path (also
        # across separate AsyncDownloader/DownloadManager instances).
        async with _PathLock(output_path):
            return await self._download_locked(output_path, work_path)

    async def _download_locked(self, output_path: str,
                               work_path: str) -> typing.Optional[str]:
        self.resume_position = await self._plan_resume(output_path)
        self._check_disk_space(output_path)

        # At most one internal restart: when the server answers a Range
        # request with a full 200 body or a mismatched Content-Range, we
        # truncate and start over instead of appending corrupt data.
        for restart in range(2):
            headers = {}
            if self.resume_position > 0:
                headers["Range"] = f"bytes={self.resume_position}-"
                # If the resource changed since the partial download,
                # If-Range makes the server send the full body (200),
                # which the restart logic below handles, instead of
                # splicing two different versions together.
                validator = None
                if self.url_info:
                    validator = self.url_info.etag or self.url_info.last_modified
                if validator:
                    headers["If-Range"] = validator
            async with (await self._make_request(headers) as response):
                if response.status == 416 and self.resume_position > 0:
                    total = self.url_info.size if self.url_info else None
                    if total and self.resume_position >= total:
                        self.downloaded_bytes = self.resume_position
                        self.total_bytes = total
                        return await self._finish(output_path, work_path, emit_progress=True)
                    self.resume_position = 0
                    continue
                if response.status not in (200, 206):
                    raise aiohttp.ClientResponseError(
                        request_info=response.request_info,
                        history=response.history,
                        status=response.status,
                        message=response.reason or "",
                        headers=response.headers,
                    )

                if self.resume_position > 0:
                    if response.status == 200:
                        # Server ignored Range: restart from scratch.
                        self.resume_position = 0
                    else:
                        content_range = response.headers.get("Content-Range", "")
                        start = self._parse_range_start(content_range)
                        if start is not None and start != self.resume_position:
                            if restart == 0:
                                self.resume_position = 0
                                continue
                            raise IOError(
                                f"Server returned unexpected Content-Range: "
                                f"{content_range!r}")

                self.total_bytes = self._response_total(response)
                await self._emit_event(DownloadStartEvent(
                    url=self.url, output_path=output_path, timestamp=time(),
                    state=self.state, total_bytes=self.total_bytes))

                mode = "ab" if self.resume_position > 0 else "wb"
                self.downloaded_bytes = self.resume_position
                chunk_size = self.config.chunk_size \
                    if self.config.chunk_size > 0 else _DEFAULT_CHUNK_SIZE

                self._wrote_file = True
                async with aiofiles.open(work_path, mode) as f:
                    async for chunk in response.content.iter_chunked(chunk_size):
                        if self.cancel_event.is_set():
                            return await self._cancelled(output_path)
                        while self.pause_event.is_set():
                            if self.cancel_event.is_set():
                                return await self._cancelled(output_path)
                            await asyncio.sleep(0.1)
                        await f.write(chunk)
                        self.downloaded_bytes += len(chunk)
                        self.progress(self.downloaded_bytes, self.total_bytes)

                if self.cancel_event.is_set():
                    return await self._cancelled(output_path)

                if self.total_bytes and self.downloaded_bytes != self.total_bytes:
                    # Truncated (or overlong) body: retrying resumes from
                    # what is on disk instead of reporting success.
                    raise IOError(
                        f"Incomplete download: got {self.downloaded_bytes} "
                        f"of {self.total_bytes} bytes")

                return await self._finish(output_path, work_path)

        raise IOError("Download failed after range restart")

    def _check_disk_space(self, output_path: str) -> None:
        """Fail fast when the known remaining size cannot fit on disk."""
        total = self.url_info.size if self.url_info else None
        if not total:
            return
        remaining = max(total - self.resume_position, 0)
        parent = dirname(os.path.abspath(output_path))
        try:
            free = shutil.disk_usage(parent).free
        except OSError:
            return
        if free < remaining:
            raise OSError(
                errno.ENOSPC,
                f"Not enough disk space: need {remaining} bytes, "
                f"have {free} free")

    @staticmethod
    def _parse_range_start(content_range: str) -> typing.Optional[int]:
        # "bytes 500-999/1000"
        try:
            unit, _, rest = content_range.partition(' ')
            if unit.lower() != 'bytes':
                return None
            start = rest.split('-', 1)[0].strip()
            return int(start) if start.isdigit() else None
        except (ValueError, IndexError):
            return None

    def _response_total(self, response: aiohttp.ClientResponse) -> int:
        """Authoritative total size: response headers over fetched info."""
        if response.status == 206:
            content_range = response.headers.get("Content-Range", "")
            if "/" in content_range:
                total = content_range.rsplit("/", 1)[-1].strip()
                if total.isdigit():
                    return int(total)
            content_length = response.headers.get("Content-Length")
            if content_length and content_length.isdigit():
                return self.resume_position + int(content_length)
        else:
            content_length = response.headers.get("Content-Length")
            if content_length and content_length.isdigit():
                return int(content_length)
        return (self.url_info.size if self.url_info else None) or 0

    async def _finish(self, output_path: str, work_path: str,
                      emit_progress: bool = False) -> str:
        if self.config.expected_sha256:
            digest = hashlib.sha256()
            async with aiofiles.open(work_path, 'rb') as f:
                while True:
                    chunk = await f.read(1024 * 1024)
                    if not chunk:
                        break
                    digest.update(chunk)
            if digest.hexdigest() != self.config.expected_sha256:
                raise ValueError(
                    "SHA-256 mismatch: downloaded file does not match "
                    "expected_sha256")
        if work_path != output_path:
            await aiofiles.os.replace(work_path, output_path)
        self.state = DownloadState.COMPLETED
        file_size = await self._existing_size(output_path)
        if emit_progress and self.total_bytes and file_size == self.total_bytes:
            self.progress(file_size, self.total_bytes)
        await self._emit_event(DownloadCompleteEvent(
            url=self.url, output_path=output_path, timestamp=time(),
            state=self.state, file_size=file_size,
            duration=time() - self.start_time))
        return output_path

    async def _cancelled(self, output_path: str) -> None:
        self.state = DownloadState.CANCELLED
        await self._emit_event(DownloadCancelledEvent(
            url=self.url, output_path=output_path, timestamp=time(),
            state=self.state, reason="user_cancelled"))
        return None

    def cancel(self):
        """
        Cancel the download.

        Sets the cancel event and cancels the current task if running.
        The download stops at the next chunk boundary (also while paused).
        Partial data stays on disk for a later resume.
        """
        self._cancel_requested = True
        self.cancel_event.set()
        self.pause_event.clear()
        if self.current_task and not self.current_task.done():
            self.current_task.cancel()

    async def pause(self):
        """Pause the download at the next chunk boundary."""
        self.pause_event.set()
        self.state = DownloadState.PAUSED
        await self._emit_event(DownloadPausedEvent(
            url=self.url, output_path=self.output_path, timestamp=time(),
            state=self.state, downloaded_bytes=self.downloaded_bytes))

    async def resume(self):
        """Resume a paused download."""
        self.pause_event.clear()
        self.state = DownloadState.DOWNLOADING
        await self._emit_event(DownloadResumedEvent(
            url=self.url, output_path=self.output_path, timestamp=time(),
            state=self.state, resume_position=self.downloaded_bytes))

    async def start(self) -> typing.Optional[str]:
        """
        Start the download process.

        Returns the file path, or None if cancelled via cancel().
        Cancellation of the calling task itself propagates as
        CancelledError (standard asyncio semantics).
        """
        self.current_task = asyncio.create_task(self.download())
        try:
            return await self.current_task
        except asyncio.CancelledError:
            self.state = DownloadState.CANCELLED
            await self._emit_event(DownloadCancelledEvent(
                url=self.url, output_path=self.output_path, timestamp=time(),
                state=self.state, reason="task_cancelled"))
            if self._cancel_requested:
                return None
            raise


class DownloadManager:
    """
    Manages multiple concurrent downloads with centralized control.

    Args:
        max_concurrent: Maximum number of simultaneous downloads
        max_queued: Optional cap on pending (not yet finished) downloads;
            add_download raises RuntimeError beyond it. Default None
            keeps the historical unbounded queue.
        shared_session: Reuse one HTTP session/connection pool for all
            downloads instead of one session per download. Call
            ``await manager.close()`` when done. Default False keeps
            the historical per-download sessions.

    Example:
        >>> manager = DownloadManager(max_concurrent=3)
        >>> id1 = await manager.add_download("https://example.com/file1.zip", "./downloads/")
        >>> results = await manager.start_all()
    """

    def __init__(self, max_concurrent: int = 5,
                 max_queued: typing.Optional[int] = None,
                 shared_session: bool = False):
        self.max_concurrent = max_concurrent
        self.max_queued = max_queued
        self.shared_session = shared_session
        self.downloads: dict[str, AsyncDownloader] = {}
        self.semaphore = asyncio.Semaphore(max_concurrent)
        self._counter = 0
        self._results: dict[str, typing.Any] = {}
        self._session: typing.Optional[aiohttp.ClientSession] = None

    async def _get_shared_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(
                    limit=max(self.max_concurrent * 2, 10)))
        return self._session

    async def close(self):
        """Close the shared session, if one was created."""
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.close()

    async def add_download(
            self,
            url: str,
            output_path: str,
            config: DownloadConfig = None,
            progress_callback: typing.Optional[callable] = None,
            download_id: str = None,
            **event_handlers
    ) -> str:
        """Add a download to the manager; returns its download ID."""
        if self.max_queued is not None:
            pending = sum(1 for i in self.downloads if i not in self._results)
            if pending >= self.max_queued:
                raise RuntimeError(
                    f"Download queue is full ({self.max_queued} pending)")
        if download_id is None:
            # Monotonic counter: len(downloads) collides after removals.
            while True:
                self._counter += 1
                download_id = f"download_{self._counter}"
                if download_id not in self.downloads:
                    break
        elif download_id in self.downloads:
            raise ValueError(f"Download ID already exists: {download_id}")

        self.downloads[download_id] = AsyncDownloader(
            url, output_path, config, progress_callback, **event_handlers)
        return download_id

    async def start_download(self, download_id: str) -> typing.Optional[str]:
        """Start a specific download by ID."""
        if download_id not in self.downloads:
            raise ValueError(f"Download {download_id} not found")
        if download_id in self._results:
            result = self._results[download_id]
            if isinstance(result, Exception):
                raise result
            return result

        downloader = self.downloads[download_id]
        if self.shared_session and downloader._external_session is None:
            downloader._external_session = await self._get_shared_session()
        async with self.semaphore:
            async with downloader:
                try:
                    result = await downloader.start()
                except Exception as e:
                    self._results[download_id] = e
                    raise
        self._results[download_id] = result
        return result

    async def start_all(self) -> dict[str, typing.Optional[str]]:
        """
        Start all queued downloads concurrently (bounded by
        max_concurrent). Already-finished downloads return their stored
        result instead of downloading again. Failed downloads have their
        exception as the value.
        """
        pending = [i for i in list(self.downloads) if i not in self._results]
        results = {i: self._results[i] for i in self.downloads
                   if i in self._results}
        queue: asyncio.Queue = asyncio.Queue()
        for download_id in pending:
            queue.put_nowait(download_id)

        async def worker():
            while True:
                try:
                    download_id = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                try:
                    results[download_id] = await self.start_download(download_id)
                except Exception as e:
                    results[download_id] = e
                finally:
                    queue.task_done()

        # Bounded worker pool: a huge queue no longer means a huge
        # number of live tasks waiting on the semaphore.
        workers = [asyncio.create_task(worker())
                   for _ in range(min(self.max_concurrent, len(pending)))]
        try:
            await asyncio.gather(*workers)
        except BaseException:
            for w in workers:
                w.cancel()
            raise
        return results

    def cancel_download(self, download_id: str):
        """Cancel a specific download."""
        if download_id in self.downloads:
            self.downloads[download_id].cancel()

    async def pause_download(self, download_id: str):
        """Pause a specific download."""
        if download_id in self.downloads:
            await self.downloads[download_id].pause()

    async def resume_download(self, download_id: str):
        """Resume a paused download."""
        if download_id in self.downloads:
            await self.downloads[download_id].resume()

    def get_download_state(self, download_id: str) -> DownloadState:
        """Get the current state of a download (UNDEFINED if unknown)."""
        if download_id in self.downloads:
            return self.downloads[download_id].state
        return DownloadState.UNDEFINED

    def get_download_progress(self, download_id: str) -> dict:
        """Get progress information for a specific download."""
        if download_id in self.downloads:
            downloader = self.downloads[download_id]
            return {
                'downloaded_bytes': downloader.downloaded_bytes,
                'total_bytes': downloader.total_bytes,
                'progress_percent': (downloader.downloaded_bytes / downloader.total_bytes * 100)
                if downloader.total_bytes > 0 else 0,
                'state': downloader.state.value,
                'url': downloader.url,
                'output_path': downloader.output_path
            }
        return {}

    def get_all_downloads_status(self) -> dict[str, dict]:
        """Get status information for all downloads."""
        return {
            download_id: self.get_download_progress(download_id)
            for download_id in self.downloads
        }

    def remove_download(self, download_id: str):
        """Cancel (if running) and remove a download from tracking."""
        if download_id in self.downloads:
            self.downloads[download_id].cancel()
            del self.downloads[download_id]
            self._results.pop(download_id, None)

    async def cancel_all(self):
        """Cancel all active downloads."""
        for downloader in self.downloads.values():
            downloader.cancel()

    async def pause_all(self):
        """Pause all active downloads."""
        for downloader in self.downloads.values():
            if downloader.state == DownloadState.DOWNLOADING:
                await downloader.pause()

    async def resume_all(self):
        """Resume all paused downloads."""
        for downloader in self.downloads.values():
            if downloader.state == DownloadState.PAUSED:
                await downloader.resume()

    def clear_completed(self):
        """Remove all completed, failed, and cancelled downloads."""
        completed_states = {DownloadState.COMPLETED, DownloadState.FAILED,
                            DownloadState.CANCELLED}
        to_remove = [
            download_id for download_id, downloader in self.downloads.items()
            if downloader.state in completed_states
        ]
        for download_id in to_remove:
            del self.downloads[download_id]
            self._results.pop(download_id, None)
