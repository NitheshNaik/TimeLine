"""Camera, glowing dot and fading trail; frames are piped straight to ffmpeg."""
import ctypes
import math
import os
import subprocess
import tempfile
from concurrent.futures import ProcessPoolExecutor, as_completed
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime

import cv2
import imageio_ffmpeg
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from .route import ease_progress
from .tiles import MAX_ZOOM, TILE, Backdrop

FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
WORKERS = 4   # parallel render processes, about 0.5 GB each
SUBSTEPS = 4  # trail samples per frame


@dataclass
class Settings:
    width: int = 1920
    height: int = 1080
    fps: int = 30
    length: float | None = None  # exact seconds of video; street camera only, replaces duration
    duration: float | None = 30.0
    trail: float = 3.0          # seconds of video until the trail has fully faded
    camera: str = "follow"      # or "fit"
    zoom: float | None = None
    color: tuple = (45, 35, 255)  # BGR
    clock: bool = True
    credit: str = ""            # stored in the file; drawn only if show_credit
    show_credit: bool = False
    crf: int = 18
    max_tiles: int = 1500


def _smooth(xy, sigma):
    """Gaussian-smooth a path so the camera glides instead of copying every turn."""
    r = int(3 * sigma)
    if r < 1:
        return xy
    k = np.exp(-0.5 * (np.arange(-r, r + 1) / sigma) ** 2)
    padded = np.pad(xy, ((r, r), (0, 0)), mode="edge")
    return np.stack([np.convolve(padded[:, i], k / k.sum(), "valid") for i in (0, 1)], -1)


class Renderer:
    def __init__(self, route, store, settings, tz, log=print):
        self.route, self.store, self.s, self.tz, self.log = route, store, settings, tz, log
        s = settings
        self.unit = min(s.width, s.height) / 1080  # keeps line widths resolution-independent
        self._load_fonts()
        self._plan()
        # Over a long range the time of day would only flicker.
        long = self.clock[-1] - self.clock[0] > 7 * 86400
        self.clock_format = "%d %b %Y" if long else "%d %b %Y  %H:%M"

    def _plan(self):
        """Decide every frame's position, camera and clock."""
        s, route = self.s, self.route
        moving = max(2, round(s.duration * s.fps))
        self.frames = moving + round(s.trail * s.fps)  # hold at the end while the trail fades
        progress = np.ones(self.frames * SUBSTEPS)
        progress[:moving * SUBSTEPS] = ease_progress(moving * SUBSTEPS)
        self.samples = route.at(progress)
        self.clock = route.clock_at(progress[::SUBSTEPS])
        self.first_sample = np.zeros(self.frames, int)  # where the current trail may begin
        self.last_sample = np.arange(self.frames) * SUBSTEPS
        self.light = np.ones(self.frames)               # brightness of the dot and trail
        self._setup_camera()
        self.scales = np.full(self.frames, self.backdrop.scale)

    def _setup_camera(self):
        s, dots = self.s, self.samples[::SUBSTEPS]
        if s.camera == "fit":
            lo, hi = self.route.xy.min(0), self.route.xy.max(0)
            span = np.maximum(hi - lo, 1e-9)
            zoom = math.log2(min(s.width / span[0], s.height / span[1]) * 0.82 / TILE)
            self.centers = np.repeat([(lo + hi) / 2], self.frames, 0)
        else:
            # Pick the zoom at which the dot crosses the map at a comfortable speed.
            length = np.linalg.norm(np.diff(self.route.xy, axis=0), axis=1).sum()
            zoom = math.log2(230 * self.unit * s.duration / length / TILE)
            self.centers = _smooth(dots, 0.5 * s.fps)
        zoom = s.zoom if s.zoom is not None else min(zoom, 16)
        while True:
            zoom = max(zoom, 1)
            z = min(max(round(zoom), 0), MAX_ZOOM)
            self.backdrop = Backdrop(self.store, z, TILE * 2 ** zoom, s.width, s.height)
            boxes = {self.backdrop.view_tiles(c) for c in self.centers}
            self.tiles = sorted({(z, x, y) for x0, y0, x1, y1 in boxes
                                 for x in range(x0, x1 + 1) for y in range(y0, y1 + 1)})
            if len(self.tiles) <= s.max_tiles or zoom <= 1:
                break
            zoom -= 0.5
            self.log(f"Too many map tiles ({len(self.tiles)}); zooming out to {zoom:.1f}.")
        self.zoom = zoom
        self.label_scale = self.unit / self.backdrop.ratio
        self.static = None

    def _background(self, i):
        if self.s.camera != "fit":
            return self.backdrop.draw(self.centers[i])
        if self.static is None:
            self.static = self.backdrop.draw(self.centers[i])
        return self.static.copy()

    def _light(self, img, i):
        """Blend the trail, its glow and the dot into img."""
        s, u = self.s, self.unit
        last = int(self.last_sample[i])
        span = max(1, round(s.trail * s.fps * SUBSTEPS))
        first = max(int(self.first_sample[i]), last - span)
        px = (self.samples[first:last + 1] - self.centers[i]) * self.scales[i]
        px += (s.width / 2, s.height / 2)

        pad = 70 * u
        x0, y0 = np.maximum(np.floor(px.min(0) - pad), 0).astype(int)
        x1, y1 = np.minimum(np.ceil(px.max(0) + pad), (s.width, s.height)).astype(int)
        if x1 <= x0 or y1 <= y0:
            return
        core = np.zeros((y1 - y0, x1 - x0), np.uint8)
        wide = np.zeros_like(core)
        q = np.round((px - (x0, y0)) * 16).astype(int)
        age = (last - np.arange(first, last)) / span
        light = float(self.light[i])
        if light <= 0:
            return
        level = np.round(255 * np.clip(1 - age, 0, 1) ** 1.4).astype(int)
        w_core, w_wide = max(1, round(6 * u)), max(2, round(15 * u))
        # Oldest first, so where the route crosses itself the newer light wins.
        for a, b, v in zip(q[:-1].tolist(), q[1:].tolist(), level.tolist()):
            cv2.line(wide, a, b, v, w_wide, cv2.LINE_AA, 4)
            cv2.line(core, a, b, v, w_core, cv2.LINE_AA, 4)
        dot = q[-1].tolist()
        cv2.circle(wide, dot, round(17 * u * 16), 255, -1, cv2.LINE_AA, 4)
        cv2.circle(core, dot, round(11 * u * 16), 255, -1, cv2.LINE_AA, 4)
        hot = np.zeros_like(core)
        cv2.circle(hot, dot, round(4.5 * u * 16), 255, -1, cv2.LINE_AA, 4)

        # The glow is blurry anyway, so blur it at quarter size.
        h, w = core.shape
        small = cv2.resize(wide, (max(1, w // 4), max(1, h // 4)), interpolation=cv2.INTER_AREA)
        glow = cv2.resize(cv2.GaussianBlur(small, (0, 0), max(3.2 * u, 0.5)), (w, h))

        # The light covers a small part of the picture, so blend only those pixels.
        lit = np.nonzero(cv2.max(glow, core))
        view = img[y0:y1, x0:x1]
        roi, color = view[lit].astype(np.float32), np.float32(s.color)
        roi += (color - roi) * (glow[lit].astype(np.float32) * (light * 0.75 / 255))[:, None]
        roi += (color - roi) * (core[lit].astype(np.float32) * (light / 255))[:, None]
        roi += (255 - roi) * (hot[lit].astype(np.float32) * (light * 0.8 / 255))[:, None]
        view[lit] = roi.astype(np.uint8)

    def _text(self, img, text, font, right):
        pad = round(24 * self.unit)
        l, t, r, b = font.getbbox(text)
        w, h = r + 8, b + 8
        x = img.shape[1] - w - pad if right else pad
        y = img.shape[0] - h - pad
        if x < 0 or y < 0:
            return
        mask = Image.new("L", (w, h))
        ImageDraw.Draw(mask).text((3, 3), text, font=font, fill=255)
        m = np.asarray(mask)
        shade = cv2.GaussianBlur(m, (0, 0), 2).astype(np.float32)[..., None] / 255
        m = m.astype(np.float32)[..., None] / 255
        light_map = max(self.store.blank) > 127
        ink, halo = (40, 255) if light_map else (235, 0)
        roi = img[y:y + h, x:x + w].astype(np.float32)
        roi += (halo - roi) * 0.85 * shade
        img[y:y + h, x:x + w] = (roi + (ink - roi) * m).astype(np.uint8)

    def load_map(self, tiles=None):
        """Download what the given tiles (default: the whole video) need."""
        tiles = tiles or self.tiles
        self.store.prefetch(tiles, self.log)
        self.backdrop.labels = self.store.labels(tiles, self.label_scale)

    def frame_tiles(self, i):
        x0, y0, x1, y1 = self.backdrop.view_tiles(self.centers[i])
        return [t for t in self.tiles if x0 <= t[1] <= x1 and y0 <= t[2] <= y1]

    def frame(self, i):
        img = self._background(i)
        self._light(img, i)
        return self._overlay(img, i)

    def _overlay(self, img, i):
        if self.s.clock:
            when = datetime.fromtimestamp(self.clock[i], self.tz)
            self._text(img, when.strftime(self.clock_format), self.font, right=False)
        if self.s.show_credit and self.s.credit:
            self._text(img, self.s.credit, self.small, right=True)
        return img

    def __getstate__(self):  # fonts and progress printing stay behind
        return {k: v for k, v in self.__dict__.items() if k not in ("font", "small", "log")}

    def __setstate__(self, state):
        self.__dict__.update(state)
        self.log = lambda *_: None
        self._load_fonts()

    def _load_fonts(self):
        self.font = ImageFont.load_default(size=round(30 * self.unit))
        self.small = ImageFont.load_default(size=round(15 * self.unit))

    def _encode_part(self, first, last, path):
        """Render frames [first, last) to their own video file."""
        s = self.s
        cmd = [FFMPEG, "-y", "-loglevel", "error",
               "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{s.width}x{s.height}",
               "-r", str(s.fps), "-i", "-", "-an",
               "-vf", "scale=out_color_matrix=bt709:out_range=tv",
               "-c:v", "libx264", "-preset", "veryfast", "-crf", str(s.crf), "-threads", "3",
               "-pix_fmt", "yuv420p", "-colorspace", "bt709", "-color_primaries", "bt709",
               "-color_trc", "bt709", path]
        with tempfile.TemporaryFile() as err:
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=err)
            try:
                for i in range(first, last):
                    proc.stdin.write(self.frame(i).data)
                proc.stdin.close()
                code = proc.wait()
            except BrokenPipeError:
                code = proc.wait() or 1
            except BaseException:
                proc.kill()
                proc.wait()
                raise
            if code:
                err.seek(0)
                raise RuntimeError("ffmpeg failed: " + err.read().decode(errors="replace").strip())

    def encode(self, out):
        with _stay_awake():
            self._encode(out)

    def _encode(self, out):
        """Render parts in parallel and join them. A failure never leaves a broken file."""
        out.parent.mkdir(parents=True, exist_ok=True)
        # Short parts give steady progress; long ones waste less time starting up.
        size = int(np.clip(self.frames // 40, self.s.fps * 2, self.s.fps * 10))
        starts = list(range(0, self.frames, size))
        with tempfile.TemporaryDirectory(dir=out.parent, prefix=".render-") as tmp:
            names = [f"{n:05d}.mp4" for n in range(len(starts))]
            jobs = [(a, min(a + size, self.frames), os.path.join(tmp, name))
                    for a, name in zip(starts, names)]
            workers = min(WORKERS, len(jobs), max(1, (os.cpu_count() or 2) // 2))
            with ProcessPoolExecutor(workers, initializer=_start_worker, initargs=(self,)) as pool:
                futures = [pool.submit(_run_part, job) for job in jobs]
                try:
                    for n, f in enumerate(as_completed(futures), 1):
                        f.result()
                        self.log(f"  part {n}/{len(jobs)}")
                except BaseException:
                    pool.shutdown(cancel_futures=True)
                    raise
            listing = os.path.join(tmp, "parts.txt")
            with open(listing, "w") as f:
                f.writelines(f"file '{name}'\n" for name in names)
            joined = os.path.join(tmp, "joined.mp4")
            done = subprocess.run(
                [FFMPEG, "-y", "-loglevel", "error", "-f", "concat", "-i", listing, "-c", "copy",
                 "-movflags", "+faststart", "-metadata", f"comment=Map: {self.s.credit}", joined],
                capture_output=True, text=True)
            if done.returncode:
                raise RuntimeError("ffmpeg failed: " + done.stderr.strip())
            os.replace(joined, out)


@contextmanager
def _stay_awake():
    """Stop Windows from sleeping mid-render; the screen may still turn off."""
    if os.name != "nt":
        yield
        return
    keep, system = 0x80000000, 0x00000001
    ctypes.windll.kernel32.SetThreadExecutionState(keep | system)
    try:
        yield
    finally:
        ctypes.windll.kernel32.SetThreadExecutionState(keep)


_renderer = None  # one copy per worker process


def _start_worker(renderer):
    global _renderer
    _renderer = renderer
    cv2.setNumThreads(2)


def _run_part(job):
    _renderer._encode_part(*job)
