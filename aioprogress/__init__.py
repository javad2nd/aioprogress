"""A high-performance, flexible async file downloader built with aiohttp.

Supports resume downloads, progress tracking, cancellation, proxy support,
and concurrent downloads.
"""

__version__ = "0.2.3"

from .downloader import DownloadState, DownloadConfig, AsyncDownloader, DownloadManager
from .progress import Progress, SyncProgress, AsyncProgress, ProgressData
from .utils import format_bytes, format_time
from .fetch_info import get_url_info, get_multiple_url_info, URLInfoFetcher, URLInfo, FetchMethod, FetchConfig
from .events import (
    DownloadEvent, DownloadStartEvent, DownloadCompleteEvent,
    DownloadFailureEvent, DownloadTimeoutEvent, DownloadRetryEvent,
    DownloadCancelledEvent, DownloadPausedEvent, DownloadResumedEvent,
    DownloadValidationEvent,
)
from .speedtest import (
    AsyncDownloadSpeedTester, SpeedResult, SpeedTestSummary,
    quick_speed_test, quick_duration_speed_test,
    compare_urls, compare_urls_duration_based,
)

__all__ = [
    "__version__",
    "DownloadState", "DownloadConfig", "AsyncDownloader", "DownloadManager",
    "Progress", "SyncProgress", "AsyncProgress", "ProgressData", "format_bytes", "format_time",
    "get_url_info", "get_multiple_url_info", "URLInfoFetcher", "URLInfo",
    "FetchMethod", "FetchConfig",
    "DownloadEvent", "DownloadStartEvent", "DownloadCompleteEvent",
    "DownloadFailureEvent", "DownloadTimeoutEvent", "DownloadRetryEvent",
    "DownloadCancelledEvent", "DownloadPausedEvent", "DownloadResumedEvent",
    "DownloadValidationEvent",
    "AsyncDownloadSpeedTester", "SpeedResult", "SpeedTestSummary",
    "quick_speed_test", "quick_duration_speed_test",
    "compare_urls", "compare_urls_duration_based",
]
