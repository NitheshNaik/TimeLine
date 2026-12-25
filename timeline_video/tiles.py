"""Map tiles: disk cache, retries, and graceful fallback when tiles are missing."""
import math
import os
import threading
from concurrent.futures import ThreadPoolExecutor

import cv2
import numpy as np
import requests

TILE = 512
MAX_ZOOM = 18
BLANK = (18, 16, 14)  # BGR, close to the dark basemap's land colour
WORKERS = 4                    # OpenFreeMap's limits for offline downloads: 4 parallel
MAX_BYTES = 48 * 1024 * 1024   # requests, 50 MB and 3000 tiles each


def visible_tiles(center, half_w, half_h, z):
    """Tile x/y ranges covering a view; center and half sizes in mercator units."""
    n = 2 ** z
    lo = lambda v: math.floor(v * n)
    y0, y1 = lo(center[1] - half_h), lo(center[1] + half_h)
    return lo(center[0] - half_w), max(y0, 0), lo(center[0] + half_w), min(y1, n - 1)


class TileStore:
    """Raster tiles from any {z}/{x}/{y} URL."""

    blank = BLANK
    GIVE_UP_AFTER = 12  # consecutive failures before assuming we are offline

    def __init__(self, url, cache_dir, name, offline=False):
        self.url, self.dir, self.offline = url, cache_dir / "tiles" / name, offline
        self.memory, self.missing = {}, set()
        self._bytes = 0
        self._failures, self._lock, self._local = 0, threading.Lock(), threading.local()

    def __getstate__(self):  # lets worker processes have their own copy
        return {k: v for k, v in self.__dict__.items() if k not in ("_lock", "_local")} | {
            "memory": {}, "_decoded": {}}

    def __setstate__(self, state):
        self.__dict__.update(state)
        self._lock, self._local = threading.Lock(), threading.local()

    def _session(self):
        if not hasattr(self._local, "session"):
            self._local.session = requests.Session()
            self._local.session.headers["User-Agent"] = "timeline-video/1.0"
        return self._local.session

    def source(self, z, x, y):
        """The downloadable tile that a requested tile is drawn from."""
        return z, x, y

    def labels(self, keys, scale):
        return []

    def _path(self, z, x, y):
        return self.dir / str(z) / str(x) / f"{y}.tile"

    def fetch(self, key):
        """Make sure one tile is on disk. Returns True if it is available."""
        z, x, y = key
        path = self._path(*key)
        if path.exists():
            return True
        for _ in range(3):
            if self.offline or self._failures >= self.GIVE_UP_AFTER or self._bytes >= MAX_BYTES:
                return False
            try:
                r = self._session().get(self.url.format(z=z, x=x % 2 ** z, y=y), timeout=(5, 15))
                if r.ok and self._usable(r.content):
                    path.parent.mkdir(parents=True, exist_ok=True)
                    tmp = path.with_suffix(f".{threading.get_ident()}.tmp")
                    tmp.write_bytes(r.content)
                    os.replace(tmp, path)
                    with self._lock:
                        self._failures = 0
                        self._bytes += len(r.content)
                    return True
                if r.status_code in (400, 404):
                    return False  # this tile does not exist; no point retrying
            except requests.RequestException:
                pass
            with self._lock:
                self._failures += 1
        return False

    def prefetch(self, keys, log=print):
        keys = sorted({self.source(*k) for k in keys})
        todo = [k for k in keys if not self._path(*k).exists()]
        log(f"Map tiles: {len(keys)} needed, {len(todo)} to download.")
        done = 0
        with ThreadPoolExecutor(WORKERS) as pool:
            for ok in pool.map(self.fetch, todo):
                done += 1
                if done % 100 == 0:
                    log(f"  {done}/{len(todo)}")
        failed = [k for k in keys if not self._path(*k).exists()]
        if self._bytes >= MAX_BYTES:
            log("Reached the map server's 50 MB limit per download; run again to fetch the rest.")
        if failed:
            log(f"WARNING: {len(failed)} tiles unavailable; using lower-detail or blank map there.")

    def _usable(self, content):
        return self._decode(content) is not None

    @staticmethod
    def _decode(content):
        img = cv2.imdecode(np.frombuffer(content, np.uint8), cv2.IMREAD_COLOR)
        if img is not None and img.shape[:2] != (TILE, TILE):
            img = cv2.resize(img, (TILE, TILE), interpolation=cv2.INTER_CUBIC)
        return img

    def get(self, z, x, y):
        """Tile image; falls back to an enlarged parent tile, then flat colour."""
        key = (z, x, y)
        if key not in self.memory:
            if len(self.memory) >= 150:
                self.memory.pop(next(iter(self.memory)))
            self.memory[key] = self._load(*key)
        return self.memory[key]

    def _load(self, z, x, y):
        for up in range(min(z, 4) + 1):
            key = (z - up, x >> up, y >> up)
            if not (self._path(*key).exists() or (up and self.fetch(key))):
                continue
            img = self._decode(self._path(*key).read_bytes())
            if img is None:
                continue
            if up:
                self.missing.add((z, x, y))
                size = TILE >> up
                ox, oy = (x % (1 << up)) * size, (y % (1 << up)) * size
                img = cv2.resize(img[oy:oy + size, ox:ox + size], (TILE, TILE),
                                 interpolation=cv2.INTER_CUBIC)
            return img
        self.missing.add((z, x, y))
        return np.full((TILE, TILE, 3), self.blank, np.uint8)


def _stamp(img, x, y, mask, halo, color, halo_color):
    """Draw a label with a halo, clipped to the image."""
    h, w = mask.shape
    x0, y0, x1, y1 = max(x, 0), max(y, 0), min(x + w, img.shape[1]), min(y + h, img.shape[0])
    if x1 <= x0 or y1 <= y0:
        return
    part = np.s_[y0 - y:y1 - y, x0 - x:x1 - x]
    roi = img[y0:y1, x0:x1].astype(np.float32)
    for alpha, c in ((halo[part], halo_color), (mask[part], color)):
        roi += (np.float32(c) - roi) * alpha[..., None]
    img[y0:y1, x0:x1] = roi.astype(np.uint8)


class Backdrop:
    """Draws the map for any view, reusing a stitched mosaic between frames."""

    def __init__(self, store, z, scale, width, height):
        self.store, self.z, self.w, self.h = store, z, width, height
        self.set_scale(scale)
        self.box = self.mosaic = None
        self.labels = []

    def set_scale(self, scale):
        self.scale = scale                          # output pixels per mercator unit
        self.ratio = scale / (TILE * 2 ** self.z)   # output pixels per tile pixel

    def view_tiles(self, center):
        return visible_tiles(center, self.w / 2 / self.scale, self.h / 2 / self.scale, self.z)

    def draw(self, center):
        x0, y0, x1, y1 = need = self.view_tiles(center)
        b = self.box
        if b is None or x0 < b[0] or y0 < b[1] or x1 > b[2] or y1 > b[3]:
            self.box = b = need
            self.mosaic = np.vstack([np.hstack([self.store.get(self.z, x, y)
                                                for x in range(x0, x1 + 1)])
                                     for y in range(y0, y1 + 1)])
            for x, y, mask, halo, color in self.labels:
                _stamp(self.mosaic, x - x0 * TILE, y - y0 * TILE, mask, halo, color, self.store.blank)
        world = TILE * 2 ** self.z
        tx = self.w / 2 - (center[0] * world - b[0] * TILE) * self.ratio
        ty = self.h / 2 - (center[1] * world - b[1] * TILE) * self.ratio
        m = np.float64([[self.ratio, 0, tx], [0, self.ratio, ty]])
        return cv2.warpAffine(self.mosaic, m, (self.w, self.h), flags=cv2.INTER_LINEAR,
                              borderMode=cv2.BORDER_CONSTANT, borderValue=self.store.blank)
