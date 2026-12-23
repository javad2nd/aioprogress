from __future__ import annotations

import asyncio
import typing
import mimetypes
from urllib.parse import urlparse, unquote
from re import search, IGNORECASE
from os.path import basename, splitext
from dataclasses import dataclass, field
from enum import Enum
import aiohttp

from ._proxy import build_connector, proxy_request_kwargs
from ._security import ensure_url_allowed


class FetchMethod(Enum):
    """
    Enumeration of different methods used to fetch URL information.

    Methods:
        HEAD_REQUEST: Using HTTP HEAD request (fastest, least data)
        PARTIAL_GET: Using HTTP GET with Range header (small download)
        CONTENT_DISPOSITION: From Content-Disposition header
        URL_PARSING: From URL path analysis
        CONTENT_SNIFFING: From actual content analysis
        MIME_DATABASE: From system MIME type database
        EXTENSION_OVERRIDE: Override generic MIME based on file extension
        MAGIC_BYTES: Detection using file signature magic bytes
    """
    HEAD_REQUEST = "head_request"
    PARTIAL_GET = "partial_get"
    CONTENT_DISPOSITION = "content_disposition"
    URL_PARSING = "url_parsing"
    CONTENT_SNIFFING = "content_sniffing"
    MIME_DATABASE = "mime_database"
    EXTENSION_OVERRIDE = "extension_override"
    MAGIC_BYTES = "magic_bytes"


@dataclass
class URLInfo:
    """
    Comprehensive information about a URL's target resource.

    Attributes:
        url: Original URL
        filename: Detected filename
        size: File size in bytes (None if unknown)
        extension: File extension without dot
        mime_type: MIME type (e.g., 'video/mp4')
        content_type: Full Content-Type header value
        supports_resume: Whether server supports partial content requests
        last_modified: Last-Modified header value
        etag: ETag header value
        server: Server header value
        content_encoding: Content-Encoding header value
        fetch_methods: Set of methods used to gather this information
        headers: All response headers received
        redirect_url: Final URL after redirects (if any)
        status_code: HTTP status code received
        confidence_score: Confidence level of MIME type detection (0.0-1.0)
    """
    url: str
    filename: typing.Optional[str] = None
    size: typing.Optional[int] = None
    extension: typing.Optional[str] = None
    mime_type: typing.Optional[str] = None
    content_type: typing.Optional[str] = None
    supports_resume: bool = False
    last_modified: typing.Optional[str] = None
    etag: typing.Optional[str] = None
    server: typing.Optional[str] = None
    content_encoding: typing.Optional[str] = None
    fetch_methods: set = field(default_factory=set)
    headers: dict = field(default_factory=dict)
    redirect_url: typing.Optional[str] = None
    status_code: typing.Optional[int] = None
    confidence_score: float = 0.0


@dataclass
class FetchConfig:
    """
    Configuration for URL information fetching behavior.

    Attributes:
        timeout: HTTP request timeout
        max_redirects: Maximum number of redirects to follow
        user_agent: User-Agent header to send
        headers: Additional headers to send
        use_head_request: Whether to try HEAD request first
        use_partial_get: Whether to try partial GET request
        partial_size: Size of partial content to fetch for analysis (bytes)
        enable_content_sniffing: Whether to analyze actual content
        enable_magic_bytes: Whether to use magic byte signatures for detection
        validate_ssl: Whether to validate SSL certificates
        proxy_url: HTTP/HTTPS/SOCKS proxy URL
        proxy_auth: Proxy authentication tuple
        trust_env: Whether to trust environment proxy settings
        libmagic_available: Whether python-magic is available for content sniffing
        force_extension_detection: Override generic MIME types with extension-based detection

    Example:
        >>> config = FetchConfig(
        ...     timeout=aiohttp.ClientTimeout(total=30),
        ...     user_agent='URLInfoFetcher/2.0',
        ...     use_head_request=True,
        ...     enable_content_sniffing=True,
        ...     enable_magic_bytes=True,
        ...     partial_size=16384
        ... )
    """
    timeout: aiohttp.ClientTimeout = field(default_factory=lambda: aiohttp.ClientTimeout(total=30))
    max_redirects: int = 10
    user_agent: str = "URLInfoFetcher/2.0"
    headers: dict = field(default_factory=dict, repr=False)
    use_head_request: bool = True
    use_partial_get: bool = True
    partial_size: int = 16384
    enable_content_sniffing: bool = True
    enable_magic_bytes: bool = True
    validate_ssl: bool = True
    proxy_url: typing.Optional[str] = None
    proxy_auth: typing.Optional[typing.Tuple[str, str]] = field(default=None, repr=False)
    proxy_headers: dict = field(default_factory=dict, repr=False)
    trust_env: bool = True
    allow_private_hosts: bool = True
    libmagic_available: bool = field(init=False)
    force_extension_detection: bool = True

    def __post_init__(self):
        """Check if python-magic is available for content sniffing."""
        try:
            import magic
            self.libmagic_available = True
        except ImportError:
            self.libmagic_available = False


class URLInfoFetcher:
    """
    High-performance async URL information fetcher with multiple detection methods.

    Fetches comprehensive metadata about URLs including filename, size, MIME type,
    and more using various detection strategies for maximum accuracy and fallback support.

    Detection Methods:
    1. HTTP HEAD request - Fast, minimal data transfer
    2. Partial GET request - Small content sample for analysis
    3. Content-Disposition header parsing
    4. URL path analysis and parsing
    5. Content sniffing with libmagic (if available)
    6. Magic byte signature detection
    7. Extension-based MIME override for generic types
    8. System MIME type database lookup

    Args:
        config: Configuration options for fetching behavior

    Example:
        >>> # Basic usage
        >>> fetcher = URLInfoFetcher()
        >>> async with fetcher:
        ...     info = await fetcher.fetch_info("https://example.com/video.mp4")
        ...     print(f"File: {info.filename}")
        ...     print(f"Size: {info.size} bytes")
        ...     print(f"Type: {info.mime_type}")

        >>> # With custom configuration
        >>> config = FetchConfig(
        ...     use_head_request=True,
        ...     enable_content_sniffing=True,
        ...     enable_magic_bytes=True,
        ...     proxy_url='http://proxy.example.com:8080'
        ... )
        >>> fetcher = URLInfoFetcher(config)
        >>> async with fetcher:
        ...     info = await fetcher.fetch_info(url)

        >>> # Batch processing
        >>> urls = ["https://example.com/file1.zip", "https://example.com/file2.pdf"]
        >>> async with fetcher:
        ...     results = await fetcher.fetch_multiple(urls)
        ...     for url, info in results.items():
        ...         print(f"{url}: {info.filename} ({info.size} bytes)")
    """

    MAGIC_BYTES_SIGNATURES = {
        b'\x1A\x45\xDF\xA3': ('video/webm', 'webm', 1.0),
        b'\x00\x00\x00\x18ftypmp4': ('video/mp4', 'mp4', 1.0),
        b'\x00\x00\x00\x20ftypiso': ('video/mp4', 'mp4', 0.9),
        b'ftypisom': ('video/mp4', 'mp4', 0.9),
        b'ftypM4V': ('video/mp4', 'mp4', 0.9),
        b'ftypmp42': ('video/mp4', 'mp4', 0.9),
        b'\x00\x00\x00\x14ftypqt': ('video/quicktime', 'mov', 1.0),
        b'FLV\x01': ('video/x-flv', 'flv', 1.0),
        b'\x47\x40': ('video/mp2t', 'ts', 0.7),
        b'OggS': ('application/ogg', 'ogg', 0.9),
        b'\xFF\xFB': ('audio/mpeg', 'mp3', 0.8),
        b'\xFF\xF3': ('audio/mpeg', 'mp3', 0.8),
        b'\xFF\xF2': ('audio/mpeg', 'mp3', 0.8),
        b'ID3': ('audio/mpeg', 'mp3', 0.9),
        b'fLaC': ('audio/flac', 'flac', 1.0),
        b'\x89PNG\r\n\x1a\n': ('image/png', 'png', 1.0),
        b'\xFF\xD8\xFF': ('image/jpeg', 'jpg', 1.0),
        b'GIF87a': ('image/gif', 'gif', 1.0),
        b'GIF89a': ('image/gif', 'gif', 1.0),
        b'BM': ('image/bmp', 'bmp', 0.9),
        b'%PDF': ('application/pdf', 'pdf', 1.0),
        b'PK\x03\x04': ('application/zip', 'zip', 0.8),
        b'PK\x05\x06': ('application/zip', 'zip', 0.8),
        b'PK\x07\x08': ('application/zip', 'zip', 0.8),
        b'Rar!\x1a\x07\x00': ('application/x-rar-compressed', 'rar', 1.0),
        b'\x37\x7A\xBC\xAF\x27\x1C': ('application/x-7z-compressed', '7z', 1.0),
        b'\x1f\x8b\x08': ('application/gzip', 'gz', 1.0),
        b'MZ': ('application/x-msdownload', 'exe', 0.8),
        b'\x7fELF': ('application/x-executable', 'elf', 1.0),
        b'\xca\xfe\xba\xbe': ('application/java-vm', 'class', 1.0),
    }

    EXTENSION_MIME_OVERRIDE = {
        'mkv': 'video/x-matroska',
        'webm': 'video/webm',
        'mp4': 'video/mp4',
        'avi': 'video/x-msvideo',
        'mov': 'video/quicktime',
        'wmv': 'video/x-ms-wmv',
        'flv': 'video/x-flv',
        'mpg': 'video/mpeg',
        'mpeg': 'video/mpeg',
        '3gp': 'video/3gpp',
        'ts': 'video/mp2t',
        'm4v': 'video/mp4',
        'mp3': 'audio/mpeg',
        'wav': 'audio/wav',
        'flac': 'audio/flac',
        'aac': 'audio/aac',
        'ogg': 'audio/ogg',
        'wma': 'audio/x-ms-wma',
        'm4a': 'audio/mp4',
        'opus': 'audio/opus',
        'zip': 'application/zip',
        'rar': 'application/x-rar-compressed',
        '7z': 'application/x-7z-compressed',
        'tar': 'application/x-tar',
        'gz': 'application/gzip',
        'bz2': 'application/x-bzip2',
        'exe': 'application/x-msdownload',
        'msi': 'application/x-msi',
        'deb': 'application/x-debian-package',
        'rpm': 'application/x-rpm',
        'dmg': 'application/x-apple-diskimage',
        'iso': 'application/x-iso9660-image',
        'torrent': 'application/x-bittorrent',
        'apk': 'application/vnd.android.package-archive',
    }

    def __init__(self, config: FetchConfig = None,
                 session: typing.Optional[aiohttp.ClientSession] = None):
        """
        Initialize the URL info fetcher.

        Args:
            config: Configuration options. Uses defaults if None.
            session: Existing session to reuse (not closed by the fetcher).
                Lets callers share one connection pool between fetching
                metadata and downloading.
        """
        self.config = config or FetchConfig()
        self.session: aiohttp.ClientSession = session
        self._owns_session = session is None

    def _request_headers(self, extra: typing.Optional[dict] = None) -> dict:
        # A user-supplied User-Agent wins over the configured default.
        headers = {'User-Agent': self.config.user_agent, **self.config.headers}
        if extra:
            headers.update(extra)
        return headers

    def _request_kwargs(self) -> dict:
        return {
            'allow_redirects': True,
            'max_redirects': self.config.max_redirects,
            **proxy_request_kwargs(self.config.proxy_url,
                                   self.config.proxy_auth,
                                   self.config.proxy_headers),
        }

    async def __aenter__(self):
        """Async context manager entry. Sets up HTTP session with proxy support."""
        if self.session is None or self.session.closed:
            connector = build_connector(self.config.validate_ssl,
                                        self.config.proxy_url,
                                        self.config.proxy_auth)
            self.session = aiohttp.ClientSession(
                connector=connector,
                timeout=self.config.timeout,
                trust_env=self.config.trust_env,
            )
            self._owns_session = True
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """Async context manager exit. Cleans up HTTP session if owned."""
        if self.session and self._owns_session:
            await self.session.close()
            self.session = None

    @staticmethod
    def _sanitize_filename(filename: typing.Optional[str]) -> typing.Optional[str]:
        """Strip any directory components from a server-supplied filename.

        Content-Disposition / URL filenames are untrusted: without this,
        ``../../etc/x`` or an absolute path would escape the download
        directory when joined onto it.
        """
        if not filename:
            return None
        name = unquote(filename).replace('\\', '/').rsplit('/', 1)[-1]
        name = ''.join(ch for ch in name if ch.isprintable()).strip().strip('.')
        if not name:
            return None
        if len(name) > 255:
            stem, dot, ext = name.rpartition('.')
            name = (stem[:255 - len(ext) - 1] + dot + ext) if dot else name[:255]
        return name

    def _extract_filename_from_url(self, url: str) -> typing.Optional[str]:
        """
        Extract filename from URL path.

        Args:
            url: URL to analyze

        Returns:
            Extracted filename or None if not found
        """
        try:
            parsed = urlparse(url)
            path = unquote(parsed.path)
            filename = basename(path)

            filename = self._sanitize_filename(filename)
            if filename and '.' in filename:
                return filename
        except Exception:
            pass
        return None

    def _extract_filename_from_disposition(self, disposition: str) -> typing.Optional[str]:
        """
        Extract filename from Content-Disposition header.

        Args:
            disposition: Content-Disposition header value

        Returns:
            Extracted filename or None if not found
        """
        if not disposition:
            return None

        patterns = [
            r"filename\*=UTF-8''([^;]+)",
            r"filename\*=([^;]+)",
            r'filename="([^"]+)"',
            r"filename=([^;]+)",
        ]

        for pattern in patterns:
            if match := search(pattern, disposition, IGNORECASE):
                filename = self._sanitize_filename(match.group(1).strip().strip('"'))
                if filename:
                    return filename

        return None

    def _get_extension_from_filename(self, filename: str) -> typing.Optional[str]:
        """
        Extract file extension from filename.

        Args:
            filename: Filename to analyze

        Returns:
            File extension without dot, or None if not found
        """
        if not filename:
            return None

        _, ext = splitext(filename.lower())
        return ext[1:] if ext else None

    def _get_mime_from_extension(self, extension: str) -> typing.Optional[str]:
        """
        Get MIME type from file extension using system database and custom overrides.

        Args:
            extension: File extension (without dot)

        Returns:
            MIME type or None if not found
        """
        if not extension:
            return None

        extension = extension.lower()

        if extension in self.EXTENSION_MIME_OVERRIDE:
            return self.EXTENSION_MIME_OVERRIDE[extension]

        mime_type, _ = mimetypes.guess_type(f"file.{extension}")
        return mime_type

    def _parse_content_type(self, content_type: str) -> typing.Tuple[typing.Optional[str], typing.Optional[str]]:
        """
        Parse Content-Type header to extract MIME type and charset.

        Args:
            content_type: Content-Type header value

        Returns:
            Tuple of (mime_type, charset)
        """
        if not content_type:
            return None, None

        parts = content_type.split(';')
        mime_type = parts[0].strip().lower()
        charset = None

        for part in parts[1:]:
            if 'charset=' in part:
                charset = part.split('charset=')[1].strip()
                break

        return mime_type, charset

    def _detect_mime_from_magic_bytes(self, content: bytes) -> typing.Tuple[
        typing.Optional[str], typing.Optional[str], float]:
        """
        Detect MIME type using magic byte signatures.

        Args:
            content: Binary content to analyze

        Returns:
            Tuple of (mime_type, extension, confidence_score)
        """
        if not content or not self.config.enable_magic_bytes:
            return None, None, 0.0

        for signature, (mime_type, extension, confidence) in self.MAGIC_BYTES_SIGNATURES.items():
            if content.startswith(signature):
                return mime_type, extension, confidence

        if len(content) >= 12 and content[4:8] == b'ftyp':
            brand = content[8:12].decode('ascii', 'ignore').strip().lower()
            if brand.startswith('qt'):
                return 'video/quicktime', 'mov', 0.95
            if brand.startswith('m4'):
                return 'video/mp4', 'm4v', 0.95
            return 'video/mp4', 'mp4', 0.9

        for signature in [b'RIFF']:
            if content.startswith(signature):
                if b'WEBPVP8' in content[:20]:
                    return 'image/webp', 'webp', 0.9
                elif b'AVI ' in content[:12]:
                    return 'video/avi', 'avi', 0.9
                elif b'WAVE' in content[:12]:
                    return 'audio/wav', 'wav', 0.9

        return None, None, 0.0

    def _analyze_content_with_magic(self, content: bytes) -> typing.Tuple[typing.Optional[str], typing.Optional[str]]:
        """
        Analyze content using python-magic library.

        Args:
            content: Binary content to analyze

        Returns:
            Tuple of (mime_type, description)
        """
        if not self.config.libmagic_available or not content:
            return None, None

        try:
            import magic
            mime_type = magic.from_buffer(content, mime=True)
            description = magic.from_buffer(content)

            return mime_type, description
        except Exception:
            return None, None

    def _should_override_generic_mime(self, mime_type: str, extension: str) -> bool:
        """
        Determine if a generic MIME type should be overridden based on file extension.

        Args:
            mime_type: Current MIME type
            extension: File extension

        Returns:
            True if MIME type should be overridden
        """
        generic_mimes = {
            'application/octet-stream',
            'application/binary',
            'binary/octet-stream',
            'application/unknown',
            'unknown/unknown'
        }

        return (
                self.config.force_extension_detection and
                mime_type in generic_mimes and
                extension in self.EXTENSION_MIME_OVERRIDE
        )

    def _guess_filename_from_mime(self, mime_type: str, url: str) -> typing.Optional[str]:
        """
        Generate a reasonable filename based on MIME type and URL.

        Args:
            mime_type: MIME type of the content
            url: Original URL

        Returns:
            Generated filename or None
        """
        if not mime_type:
            return None

        mime_extensions = {
            'text/html': 'html',
            'text/plain': 'txt',
            'application/json': 'json',
            'application/pdf': 'pdf',
            'application/zip': 'zip',
            'image/jpeg': 'jpg',
            'image/png': 'png',
            'image/gif': 'gif',
            'video/mp4': 'mp4',
            'video/webm': 'webm',
            'video/x-matroska': 'mkv',
            'audio/mpeg': 'mp3',
            'audio/wav': 'wav',
        }

        extension = mime_extensions.get(mime_type.lower())
        if extension:
            parsed = urlparse(url)
            base_name = basename(parsed.path) or "download"

            if '.' in base_name:
                base_name = splitext(base_name)[0]

            return f"{base_name}.{extension}"

        return None

    async def _try_head_request(self, url: str) -> typing.Tuple[URLInfo, bool]:
        """
        Try to fetch URL info using HTTP HEAD request.

        Args:
            url: URL to analyze

        Returns:
            Tuple of (URLInfo object, success_flag)
        """
        info = URLInfo(url=url)

        try:
            async with self.session.head(
                    url, headers=self._request_headers(),
                    **self._request_kwargs()) as response:
                info.status_code = response.status
                info.headers = dict(response.headers)
                info.redirect_url = str(response.url) if str(response.url) != url else None

                if response.status >= 400:
                    return info, False

                try:
                    info.size = int(response.headers.get('Content-Length', 0)) or None
                except (TypeError, ValueError):
                    info.size = None
                info.content_type = response.headers.get('Content-Type')
                info.mime_type, _ = self._parse_content_type(info.content_type)
                info.last_modified = response.headers.get('Last-Modified')
                info.etag = response.headers.get('ETag')
                info.server = response.headers.get('Server')
                info.content_encoding = response.headers.get('Content-Encoding')
                info.supports_resume = 'bytes' in response.headers.get(
                    'Accept-Ranges', '').lower()

                disposition = response.headers.get('Content-Disposition')
                if disposition:
                    info.filename = self._extract_filename_from_disposition(disposition)
                    info.fetch_methods.add(FetchMethod.CONTENT_DISPOSITION)

                info.fetch_methods.add(FetchMethod.HEAD_REQUEST)
                info.confidence_score = 0.5 if info.mime_type else 0.0
                return info, True

        except Exception:
            return info, False

    async def _try_partial_get(self, url: str, existing_info: URLInfo) -> typing.Tuple[URLInfo, bool]:
        """
        Try to fetch additional info using partial GET request with enhanced MIME detection.

        Args:
            url: URL to analyze
            existing_info: Previously gathered information

        Returns:
            Tuple of (updated URLInfo object, success_flag)
        """
        headers = {'Range': f'bytes=0-{self.config.partial_size - 1}'}

        try:
            async with self.session.get(
                    url, headers=self._request_headers(headers),
                    **self._request_kwargs()) as response:
                if response.status not in (200, 206):
                    if existing_info.status_code is None:
                        existing_info.status_code = response.status
                    return existing_info, False

                existing_info.headers.update(dict(response.headers))
                existing_info.status_code = response.status
                existing_info.redirect_url = (
                    str(response.url) if str(response.url) != url else None)
                if response.status == 206:
                    # A partial response proves Range support even when the
                    # HEAD response carried no Accept-Ranges header.
                    existing_info.supports_resume = True
                if not existing_info.filename:
                    disposition = response.headers.get('Content-Disposition')
                    if disposition:
                        existing_info.filename = \
                            self._extract_filename_from_disposition(disposition)
                        if existing_info.filename:
                            existing_info.fetch_methods.add(
                                FetchMethod.CONTENT_DISPOSITION)
                if not existing_info.mime_type:
                    existing_info.content_type = response.headers.get('Content-Type')
                    existing_info.mime_type, _ = self._parse_content_type(
                        existing_info.content_type)

                # Read at most partial_size bytes. Servers that ignore the
                # Range header answer 200 with the whole body; reading it
                # all would download the entire file into memory.
                content = b''
                async for chunk in response.content.iter_chunked(8192):
                    content += chunk
                    if len(content) >= self.config.partial_size:
                        content = content[:self.config.partial_size]
                        break

                if content:
                    magic_mime, magic_ext, magic_confidence = self._detect_mime_from_magic_bytes(content)

                    if magic_mime and magic_confidence > existing_info.confidence_score:
                        existing_info.mime_type = magic_mime
                        if magic_ext and not existing_info.extension:
                            existing_info.extension = magic_ext
                        existing_info.confidence_score = magic_confidence
                        existing_info.fetch_methods.add(FetchMethod.MAGIC_BYTES)

                    if self.config.enable_content_sniffing:
                        libmagic_mime, description = self._analyze_content_with_magic(content)
                        if libmagic_mime and not existing_info.mime_type:
                            existing_info.mime_type = libmagic_mime
                            existing_info.confidence_score = 0.8
                            existing_info.fetch_methods.add(FetchMethod.CONTENT_SNIFFING)

                if response.status == 206:
                    content_range = response.headers.get('Content-Range', '')
                    if '/' in content_range:
                        total_size = content_range.split('/')[-1].strip()
                        if total_size.isdigit():
                            existing_info.size = int(total_size)
                elif existing_info.size is None:
                    try:
                        existing_info.size = int(
                            response.headers.get('Content-Length', 0)) or None
                    except (TypeError, ValueError):
                        pass

                existing_info.fetch_methods.add(FetchMethod.PARTIAL_GET)
                return existing_info, True

        except Exception:
            return existing_info, False

    def _needs_partial_get(self, info: URLInfo, head_ok: bool) -> bool:
        """Partial GET only when HEAD left something worth probing for.

        Skipping it when HEAD already gave filename, size and a specific
        MIME type saves a request (and, on Range-ignoring servers, a
        needless transfer) on every download.
        """
        if not head_ok:
            return True
        if not info.filename or info.size is None:
            return True
        if not info.mime_type:
            return True
        generic = {'application/octet-stream', 'application/binary',
                   'binary/octet-stream', 'application/unknown',
                   'unknown/unknown'}
        return info.mime_type in generic and (
            self.config.enable_magic_bytes or self.config.enable_content_sniffing)

    async def fetch_info(self, url: str) -> URLInfo:
        """
        Fetch comprehensive information about a URL with enhanced MIME type detection.

        Uses multiple detection methods in order of efficiency and reliability:
        1. HTTP HEAD request for headers
        2. URL parsing for filename extraction
        3. Partial GET request for content analysis
        4. Magic byte signature detection
        5. Extension-based MIME override for generic types
        6. System MIME database lookup

        Args:
            url: URL to analyze

        Returns:
            URLInfo object with all gathered information and confidence score

        Raises:
            RuntimeError: If no session is available (use async context manager)

        Example:
            >>> async with fetcher:
            ...     info = await fetcher.fetch_info("https://example.com/video.mkv")
            ...     print(f"Filename: {info.filename}")
            ...     print(f"Size: {info.size} bytes")
            ...     print(f"MIME type: {info.mime_type}")
            ...     print(f"Confidence: {info.confidence_score}")
            ...     print(f"Supports resume: {info.supports_resume}")
        """
        if not self.session:
            raise RuntimeError("Use async context manager or call __aenter__ first")
        await ensure_url_allowed(url, self.config.allow_private_hosts)

        info = URLInfo(url=url)
        head_ok = False

        if self.config.use_head_request:
            # A failed HEAD (many servers reject it with 403/405 while GET
            # works) must not end the lookup; fall through to partial GET.
            info, head_ok = await self._try_head_request(url)

        url_filename = self._extract_filename_from_url(info.redirect_url or url)
        if url_filename and not info.filename:
            info.filename = url_filename
            info.fetch_methods.add(FetchMethod.URL_PARSING)

        if self.config.use_partial_get and self._needs_partial_get(info, head_ok):
            info, _ = await self._try_partial_get(info.redirect_url or url, info)

        if info.filename and not info.extension:
            info.extension = self._get_extension_from_filename(info.filename)

        if info.extension:
            extension_mime = self._get_mime_from_extension(info.extension)

            if not info.mime_type:
                info.mime_type = extension_mime
                info.confidence_score = 0.7
                info.fetch_methods.add(FetchMethod.MIME_DATABASE)
            elif self._should_override_generic_mime(info.mime_type, info.extension):
                info.mime_type = extension_mime
                info.confidence_score = 0.9
                info.fetch_methods.add(FetchMethod.EXTENSION_OVERRIDE)

        if not info.filename and info.mime_type:
            info.filename = self._guess_filename_from_mime(info.mime_type, url)
            if info.filename:
                info.extension = self._get_extension_from_filename(info.filename)

        return info

    async def fetch_multiple(self, urls: typing.List[str], max_concurrent: int = 10) -> typing.Dict[str, URLInfo]:
        """
        Fetch information for multiple URLs concurrently.

        Args:
            urls: List of URLs to analyze
            max_concurrent: Maximum number of concurrent requests

        Returns:
            Dictionary mapping URLs to their URLInfo objects

        Example:
            >>> urls = [
            ...     "https://example.com/video.mp4",
            ...     "https://example.com/document.pdf",
            ...     "https://example.com/archive.zip"
            ... ]
            >>> async with fetcher:
            ...     results = await fetcher.fetch_multiple(urls, max_concurrent=5)
            ...     for url, info in results.items():
            ...         print(f"{info.filename}: {info.size} bytes ({info.mime_type})")
        """
        if not self.session:
            raise RuntimeError("Use async context manager or call __aenter__ first")

        semaphore = asyncio.Semaphore(max_concurrent)

        async def fetch_with_semaphore(url: str) -> typing.Tuple[str, URLInfo]:
            async with semaphore:
                info = await self.fetch_info(url)
                return url, info

        tasks = [fetch_with_semaphore(url) for url in urls]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        info_dict = {}
        for url, result in zip(urls, results):
            if isinstance(result, Exception):
                # Key the failure by its own URL instead of collapsing
                # every error into a single "error" entry.
                info_dict[url] = URLInfo(url=url)
            else:
                info_dict[result[0]] = result[1]

        return info_dict

    async def validate_url(self, url: str) -> bool:
        """
        Quick validation to check if URL is accessible.

        Args:
            url: URL to validate

        Returns:
            True if URL is accessible, False otherwise

        Example:
            >>> async with fetcher:
            ...     is_valid = await fetcher.validate_url("https://example.com/file.zip")
            ...     if is_valid:
            ...         print("URL is accessible")
            ...     else:
            ...         print("URL is not accessible")
        """
        try:
            async with self.session.head(
                    url, headers=self._request_headers(),
                    **self._request_kwargs()) as response:
                return response.status < 400
        except Exception:
            return False


async def get_url_info(url: str, config: FetchConfig = None) -> URLInfo:
    """
    Convenience function to fetch URL info without managing context.

    Args:
        url: URL to analyze
        config: Optional configuration

    Returns:
        URLInfo object with gathered information

    Example:
        >>> info = await get_url_info("https://example.com/video.mp4")
        >>> print(f"File: {info.filename} ({info.size} bytes)")
    """
    fetcher = URLInfoFetcher(config)
    async with fetcher:
        return await fetcher.fetch_info(url)


async def get_multiple_url_info(urls: typing.List[str], config: FetchConfig = None) -> typing.Dict[str, URLInfo]:
    """
    Convenience function to fetch multiple URL info without managing context.

    Args:
        urls: List of URLs to analyze
        config: Optional configuration

    Returns:
        Dictionary mapping URLs to URLInfo objects

    Example:
        >>> urls = ["https://example.com/file1.zip", "https://example.com/file2.pdf"]
        >>> results = await get_multiple_url_info(urls)
        >>> for url, info in results.items():
        ...     print(f"{url}: {info.filename}")
    """
    fetcher = URLInfoFetcher(config)
    async with fetcher:
        return await fetcher.fetch_multiple(urls)