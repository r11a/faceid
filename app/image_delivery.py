"""Bounded review-image fetches and disposable thumbnails of retained evidence."""
import asyncio
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
import threading

import cv2
import numpy as np
from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool

from .event_sources import is_local_sighting


class ImageDelivery:
    def __init__(self, *, max_fetches=4, max_pending=64, max_thumbnails=128,
                 max_thumbnail_bytes=4_000_000):
        self._executor = ThreadPoolExecutor(max_workers=max_fetches, thread_name_prefix='review-image')
        self._fetch_slots = asyncio.Semaphore(max_fetches)
        self._pending = {}
        self._max_pending = max_pending
        self._thumbnails = OrderedDict()
        self._thumbnail_bytes = 0
        self._max_thumbnails = max_thumbnails
        self._max_thumbnail_bytes = max_thumbnail_bytes
        self._cache_lock = threading.Lock()
        # Fixed stripes coalesce duplicate conversions without retaining a lock
        # for every event ever viewed. No conversion holds the cache-wide lock.
        self._thumbnail_locks = [threading.Lock() for _ in range(32)]

    async def evidence(self, audit, frigate, event_id):
        path = audit.evidence_path(event_id)
        if await run_in_threadpool(path.is_file):
            return path
        if is_local_sighting(event_id):
            return None
        task = self._pending.get(event_id)
        if task is None:
            if len(self._pending) >= self._max_pending:
                raise HTTPException(503, 'Review images are busy; retry shortly',
                                    headers={'Retry-After': '2', 'Cache-Control': 'private, no-store'})
            task = asyncio.create_task(self._fetch(audit, frigate, event_id, path))
            self._pending[event_id] = task
            def finished(done):
                self._pending.pop(event_id, None)
                if not done.cancelled():
                    done.exception()  # Also retrieve failures if every caller disconnected.
            task.add_done_callback(finished)
        # A disconnected thumbnail must not cancel a full-image viewer's fetch.
        return await asyncio.shield(task)

    async def _fetch(self, audit, frigate, event_id, path):
        def fetch():
            # Evidence may have arrived while this request awaited admission.
            if path.is_file():
                return path
            return audit.save_evidence(event_id, frigate.snapshot(event_id, crop=True))
        async with self._fetch_slots:
            return await asyncio.get_running_loop().run_in_executor(self._executor, fetch)

    async def close(self):
        tasks = list(self._pending.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._executor.shutdown(wait=False, cancel_futures=True)

    @staticmethod
    def _revision(path):
        stat = path.stat()
        return stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino

    def thumbnail(self, path, *, tile=False):
        edge = 480 if tile else 160
        with self._thumbnail_locks[hash(path) % len(self._thumbnail_locks)]:
            revision = self._revision(path)
            key = path, revision, edge
            with self._cache_lock:
                content = self._thumbnails.get(key)
                if content is not None:
                    self._thumbnails.move_to_end(key)
                    return content
            original = path.read_bytes()
            image = cv2.imdecode(np.frombuffer(original, np.uint8), cv2.IMREAD_COLOR)
            if image is None:
                raise ValueError('Evidence image is unreadable')
            height, width = image.shape[:2]
            content = original
            if max(height, width) > edge:
                scale = edge / max(height, width)
                image = cv2.resize(image, (max(1, round(width * scale)), max(1, round(height * scale))),
                                   interpolation=cv2.INTER_AREA)
                ok, encoded = cv2.imencode('.jpg', image, [cv2.IMWRITE_JPEG_QUALITY, 85])
                if not ok:
                    raise ValueError('Evidence thumbnail is unavailable')
                content = encoded.tobytes()
            # Atomic native evidence replacements invalidate the derivative even
            # when the caller has no updated_ts query parameter.
            if self._revision(path) == revision and len(content) <= self._max_thumbnail_bytes:
                with self._cache_lock:
                    self._thumbnails[key] = content
                    self._thumbnail_bytes += len(content)
                    while (len(self._thumbnails) > self._max_thumbnails
                           or self._thumbnail_bytes > self._max_thumbnail_bytes):
                        _, evicted = self._thumbnails.popitem(last=False)
                        self._thumbnail_bytes -= len(evicted)
            return content
