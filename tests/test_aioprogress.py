"""Regression tests for aioprogress, run against a local aiohttp server.

Run: python -m unittest discover -s tests
"""
import asyncio
import hashlib
import inspect
import os
import tempfile
import time
import unittest

from aiohttp import web

from aioprogress import (
    AsyncDownloader, AsyncDownloadSpeedTester, AsyncProgress, DownloadConfig,
    DownloadManager, Progress, SyncProgress, get_url_info,
)
from aioprogress.fetch_info import URLInfoFetcher

DATA = bytes(range(256)) * 8192  # 2 MiB, non-uniform so corruption shows
OTHER = bytes(reversed(range(256))) * 8192


class Server:
    """Range-capable file server with switchable misbehavior."""

    def __init__(self):
        self.requests = []
        self.ignore_range = False
        self.reject_head = False
        self.disposition = None
        self.status = 200
        self.truncate_after = None

    async def handler(self, request):
        self.requests.append((request.method, request.headers.get('Range')))
        self.last_headers = dict(request.headers)
        data = OTHER if request.path == '/other.mp4' else DATA
        if self.status != 200:
            return web.Response(status=self.status)
        headers = {'Content-Type': 'video/mp4', 'Accept-Ranges': 'bytes',
                   'ETag': '"v1"'}
        if self.disposition:
            headers['Content-Disposition'] = self.disposition
        if request.method == 'HEAD':
            if self.reject_head:
                return web.Response(status=405)
            headers['Content-Length'] = str(len(data))
            return web.Response(headers=headers)
        range_header = request.headers.get('Range')
        if range_header and not self.ignore_range:
            start = int(range_header.split('=')[1].split('-')[0])
            if start >= len(data):
                return web.Response(status=416, headers={
                    'Content-Range': f'bytes */{len(data)}'})
            body = data[start:]
            headers['Content-Range'] = f'bytes {start}-{len(data) - 1}/{len(data)}'
            headers['Content-Length'] = str(len(body))
            return web.Response(status=206, body=body, headers=headers)
        body = data
        if self.truncate_after is not None:
            # Claim the full length but close early.
            resp = web.StreamResponse(headers={
                **headers, 'Content-Length': str(len(data))})
            await resp.prepare(request)
            await resp.write(body[:self.truncate_after])
            request.transport.close()
            return resp
        headers['Content-Length'] = str(len(body))
        return web.Response(body=body, headers=headers)


class AioprogressTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = Server()
        app = web.Application()
        app.router.add_route('*', '/file.mp4', self.server.handler)
        app.router.add_route('*', '/other.mp4', self.server.handler)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, '127.0.0.1', 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.url = f'http://127.0.0.1:{port}/file.mp4'
        self.other_url = f'http://127.0.0.1:{port}/other.mp4'
        self.tmp = tempfile.mkdtemp()

    async def asyncTearDown(self):
        await self.runner.cleanup()

    def out(self, name='file.mp4'):
        return os.path.join(self.tmp, name)

    # --- progress -----------------------------------------------------
    def test_progress_speed_uses_real_interval(self):
        got = []
        p = Progress(got.append, interval=10)
        p.start_time = time.monotonic() - 10
        p.last_edit = time.monotonic() - 10
        p.last_bytes = 0
        p(10_000_000, 100_000_000)
        self.assertAlmostEqual(got[-1].speed, 1_000_000, delta=50_000)
        self.assertAlmostEqual(got[-1].eta, 90, delta=5)

    async def test_progress_call_async(self):
        got = []

        async def cb(data):
            got.append(data)

        p = Progress(cb, interval=0)
        await p.call(50, 100)
        self.assertEqual(got[-1].progress, 50.0)

    async def test_progress_async_callback_coalesces(self):
        got = []

        async def cb(data):
            await asyncio.sleep(0.05)
            got.append(data.current)

        p = Progress(cb, interval=0)
        for i in range(1, 21):
            p(i, 100)
        await asyncio.sleep(0.3)
        # First + coalesced latest, not 20 queued tasks.
        self.assertLessEqual(len(got), 3)
        self.assertEqual(got[-1], 20)

    def test_sync_progress_call(self):
        got = []
        p = SyncProgress(got.append, interval=0)
        self.assertFalse(inspect.iscoroutinefunction(p.__call__))
        p(25, 100)
        p.call(50, 100)
        self.assertEqual([d.progress for d in got], [25.0, 50.0])

    def test_sync_progress_rejects_async_callback(self):
        async def cb(data):
            pass

        with self.assertRaises(TypeError):
            SyncProgress(cb)

    async def test_async_progress_call(self):
        got = []

        async def cb(data):
            got.append(data)

        p = AsyncProgress(cb, interval=0)
        self.assertTrue(inspect.iscoroutinefunction(p.__call__))
        await p(25, 100)
        await p.call(50, 100)
        self.assertEqual([d.progress for d in got], [25.0, 50.0])

    async def test_async_progress_accepts_sync_callback(self):
        got = []
        p = AsyncProgress(got.append, interval=0)
        await p(10, 100)
        self.assertEqual(got[-1].progress, 10.0)

    def test_progress_created_without_running_loop(self):
        # Used to raise/deprecate via asyncio.get_event_loop() in __init__.
        p = Progress(lambda d: None, interval=1)
        p(10, 100)

    # --- fetch_info ---------------------------------------------------
    async def test_fetch_info_no_partial_get_when_head_complete(self):
        info = await get_url_info(self.url)
        self.assertEqual(info.size, len(DATA))
        self.assertTrue(info.supports_resume)
        self.assertEqual([m for m, _ in self.server.requests], ['HEAD'])

    async def test_fetch_info_partial_get_capped(self):
        self.server.ignore_range = True
        # Force the partial GET by making HEAD useless.
        self.server.reject_head = True
        info = await get_url_info(self.url)
        self.assertEqual(info.size, len(DATA))
        self.assertEqual(info.filename, 'file.mp4')

    async def test_fetch_info_head_rejected_falls_back_to_get(self):
        self.server.reject_head = True
        info = await get_url_info(self.url)
        self.assertEqual(info.size, len(DATA))
        self.assertTrue(info.supports_resume)  # proven by the 206

    def test_filename_sanitized(self):
        sanitize = URLInfoFetcher._sanitize_filename
        self.assertEqual(sanitize('../../etc/passwd'), 'passwd')
        self.assertEqual(sanitize('/abs/path/file.mp4'), 'file.mp4')
        self.assertEqual(sanitize('..\\..\\win.mp4'), 'win.mp4')
        self.assertIsNone(sanitize('..'))

    # --- downloader ---------------------------------------------------
    async def test_download_basic(self):
        async with AsyncDownloader(self.url, self.out(),
                                   DownloadConfig(max_retries=0)) as d:
            result = await d.start()
        self.assertEqual(open(result, 'rb').read(), DATA)

    async def test_resume_with_defaults(self):
        with open(self.out(), 'wb') as f:
            f.write(DATA[:500_000])
        async with AsyncDownloader(self.url, self.out(),
                                   DownloadConfig(max_retries=0)) as d:
            result = await d.start()
        self.assertEqual(open(result, 'rb').read(), DATA)

    async def test_resume_range_ignored_restarts_not_appends(self):
        self.server.ignore_range = True
        with open(self.out(), 'wb') as f:
            f.write(DATA[:500_000])
        async with AsyncDownloader(self.url, self.out(),
                                   DownloadConfig(max_retries=0)) as d:
            result = await d.start()
        self.assertEqual(open(result, 'rb').read(), DATA)

    async def test_bare_filename_and_new_directory(self):
        cwd = os.getcwd()
        os.chdir(self.tmp)
        try:
            async with AsyncDownloader(self.url, 'bare.mp4',
                                       DownloadConfig(max_retries=0)) as d:
                self.assertEqual(await d.start(), 'bare.mp4')
        finally:
            os.chdir(cwd)
        newdir = os.path.join(self.tmp, 'newdir') + '/'
        async with AsyncDownloader(self.url, newdir,
                                   DownloadConfig(max_retries=0)) as d:
            result = await d.start()
        self.assertEqual(result, os.path.join(newdir, 'file.mp4'))
        self.assertEqual(open(result, 'rb').read(), DATA)

    async def test_existing_complete_file_raises_without_retry(self):
        with open(self.out(), 'wb') as f:
            f.write(DATA)
        async with AsyncDownloader(self.url, self.out(),
                                   DownloadConfig(max_retries=3,
                                                  retry_delay=0.01)) as d:
            with self.assertRaises(FileExistsError):
                await d.start()
        gets = [r for r in self.server.requests if r[0] == 'GET']
        self.assertEqual(gets, [])

    async def test_404_not_retried(self):
        self.server.status = 404
        async with AsyncDownloader(self.url, self.out(),
                                   DownloadConfig(max_retries=3,
                                                  retry_delay=0.01)) as d:
            with self.assertRaises(Exception):
                await d.start()
        gets = [r for r in self.server.requests if r[0] == 'GET']
        # One metadata fallback GET + one download GET; no retries despite
        # max_retries=3.
        self.assertEqual(len(gets), 2)

    async def test_truncated_download_fails_not_completes(self):
        self.server.truncate_after = 100_000
        async with AsyncDownloader(self.url, self.out(),
                                   DownloadConfig(max_retries=1,
                                                  retry_delay=0.01)) as d:
            with self.assertRaises(Exception):
                await d.start()
        self.assertNotEqual(d.state.value, 'completed')

    async def test_atomic_output(self):
        config = DownloadConfig(max_retries=0, atomic_output=True)
        async with AsyncDownloader(self.url, self.out(), config) as d:
            result = await d.start()
        self.assertEqual(open(result, 'rb').read(), DATA)
        self.assertFalse(os.path.exists(self.out() + '.part'))

    async def test_disposition_traversal_blocked(self):
        self.server.disposition = 'attachment; filename="../../evil.mp4"'
        async with AsyncDownloader(self.url, self.tmp + '/',
                                   DownloadConfig(max_retries=0)) as d:
            result = await d.start()
        self.assertEqual(os.path.dirname(result), self.tmp)
        self.assertEqual(os.path.basename(result), 'evil.mp4')

    async def test_cancel_while_paused(self):
        async with AsyncDownloader(self.url, self.out(),
                                   DownloadConfig(max_retries=0)) as d:
            await d.pause()
            task = asyncio.create_task(d.start())
            await asyncio.sleep(0.2)
            d.cancel()
            result = await asyncio.wait_for(task, timeout=5)
        self.assertIsNone(result)


    # --- audit hardening ----------------------------------------------
    async def test_same_output_path_serializes(self):
        manager = DownloadManager(max_concurrent=2)
        same = self.out('same.mp4')
        await manager.add_download(
            self.url, same, DownloadConfig(max_retries=0, overwrite_existing=True),
            progress_callback=lambda d: None)
        await manager.add_download(
            self.other_url, same,
            DownloadConfig(max_retries=0, overwrite_existing=True),
            progress_callback=lambda d: None)
        results = await manager.start_all()
        self.assertTrue(all(isinstance(v, str) for v in results.values()))
        # One complete file wins; never an interleaved mix.
        self.assertIn(open(same, 'rb').read(), (DATA, OTHER))

    def test_config_repr_redacts_secrets(self):
        cfg = DownloadConfig(proxy_auth=('u', 'secret-pass'),
                             headers={'Authorization': 'Bearer secret-token'})
        self.assertNotIn('secret-pass', repr(cfg))
        self.assertNotIn('secret-token', repr(cfg))

    async def test_expected_sha256(self):
        digest = hashlib.sha256(DATA).hexdigest()
        async with AsyncDownloader(
                self.url, self.out(),
                DownloadConfig(max_retries=0, expected_sha256=digest),
                progress_callback=lambda d: None) as d:
            result = await d.start()
        self.assertEqual(open(result, 'rb').read(), DATA)
        async with AsyncDownloader(
                self.url, self.out('bad.mp4'),
                DownloadConfig(max_retries=3, retry_delay=0.01,
                               expected_sha256='0' * 64),
                progress_callback=lambda d: None) as d:
            with self.assertRaises(ValueError):
                await d.start()

    async def test_if_range_sent_on_resume(self):
        with open(self.out(), 'wb') as f:
            f.write(DATA[:500_000])
        async with AsyncDownloader(self.url, self.out(),
                                   DownloadConfig(max_retries=0),
                                   progress_callback=lambda d: None) as d:
            await d.start()
        self.assertEqual(self.server.last_headers.get('If-Range'), '"v1"')

    async def test_ssrf_guard_opt_in(self):
        with self.assertRaises(ValueError):
            await get_url_info(self.url, __import__(
                'aioprogress').FetchConfig(allow_private_hosts=False))

    async def test_manager_max_queued_and_shared_session(self):
        manager = DownloadManager(max_concurrent=2, max_queued=1,
                                  shared_session=True)
        await manager.add_download(self.url, self.out('a.mp4'),
                                   DownloadConfig(max_retries=0),
                                   progress_callback=lambda d: None)
        with self.assertRaises(RuntimeError):
            await manager.add_download(self.url, self.out('b.mp4'))
        results = await manager.start_all()
        self.assertTrue(all(isinstance(v, str) for v in results.values()))
        await manager.close()
        self.assertIsNone(manager._session)

    def test_progress_speed_smoothing_opt_in(self):
        got = []
        p = Progress(got.append, interval=0, speed_smoothing=0.5)
        p(0, 10**9)
        p.last_edit -= 1
        p(1_000_000, 10**9)   # instant 1 MB/s, smoothed starts there
        p.last_edit -= 1
        p(1_000_000, 10**9)   # instant 0, smoothed halves
        self.assertAlmostEqual(got[-1].speed, 500_000, delta=50_000)
        with self.assertRaises(ValueError):
            Progress(got.append, speed_smoothing=1.0)

    # --- manager / speedtest / compat ---------------------------------
    async def test_manager_ids_do_not_collide_after_removal(self):
        manager = DownloadManager(max_concurrent=2)
        id1 = await manager.add_download(self.url, self.out('a.mp4'))
        id2 = await manager.add_download(self.url, self.out('b.mp4'))
        manager.remove_download(id1)
        id3 = await manager.add_download(self.url, self.out('c.mp4'))
        self.assertEqual(len({id1, id2, id3}), 3)
        with self.assertRaises(ValueError):
            await manager.add_download(self.url, self.out('d.mp4'),
                                       download_id=id2)

    async def test_speedtest_reuse_after_close(self):
        tester = AsyncDownloadSpeedTester(timeout=10, max_retries=0)
        async with tester:
            result = await tester.test_single_url(self.url, max_size=100_000)
        self.assertIsNone(result.error)
        async with tester:  # second use after close must work
            result = await tester.test_single_url(self.url, max_size=100_000)
        self.assertIsNone(result.error)
        self.assertGreater(result.bytes_downloaded, 0)

    def test_public_api_compat(self):
        # Config fields/defaults consumers rely on stay put.
        config = DownloadConfig()
        self.assertEqual(config.chunk_size, -1)
        self.assertEqual(config.max_retries, 3)
        self.assertTrue(config.resume_downloads)
        self.assertFalse(config.overwrite_existing)
        self.assertTrue(config.trust_env)
        self.assertEqual(config.timeout.total, 300)
        # Progress.call exists (onesubtitler uses it; it was PyPI-only).
        self.assertTrue(inspect.iscoroutinefunction(Progress.call))
        params = list(inspect.signature(Progress.__init__).parameters)
        self.assertEqual(params[:4], ['self', 'callback', 'interval', 'loop'])


if __name__ == '__main__':
    unittest.main()
