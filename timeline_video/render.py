"""Camera, glowing dot and fading trail; frames are piped straight to ffmpeg."""
import math
import os
import subprocess
import tempfile
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime

import cv2
import imageio_ffmpeg
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from .route import ease_progress
from .tiles import MAX_ZOOM, TILE, Backdrop

SUBSTEPS = 4  # trail samples per frame


@dataclass
class Settings:
    width: int = 1920
    height: int = 1080
    fps: int = 30
    duration: float = 30.0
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
        moving = max(2, round(s.duration * s.fps))
        self.frames = moving + round(s.trail * s.fps)  # hold at the end while the trail fades
        progress = np.ones(self.frames * SUBSTEPS)
        progress[:moving * SUBSTEPS] = ease_progress(moving * SUBSTEPS)
        self.samples = route.at(progress)
        self.clock = route.clock_at(progress[::SUBSTEPS])
        # Over a long range the time of day would only flicker.
        long = self.clock[-1] - self.clock[0] > 7 * 86400
        self.clock_format = "%d %b %Y" if long else "%d %b %Y  %H:%M"
        self._setup_camera()
        self.font = ImageFont.load_default(size=round(30 * self.unit))
        self.small = ImageFont.load_default(size=round(15 * self.unit))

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
        last = i * SUBSTEPS
        span = max(1, round(s.trail * s.fps * SUBSTEPS))
        first = max(0, last - span)
        px = (self.samples[first:last + 1] - self.centers[i]) * self.backdrop.scale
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

        roi = img[y0:y1, x0:x1].astype(np.float32)
        color = np.float32(s.color)
        a_glow = (glow.astype(np.float32) * (0.75 / 255))[..., None]
        a_core = (core.astype(np.float32) / 255)[..., None]
        a_hot = (hot.astype(np.float32) * (0.8 / 255))[..., None]
        roi += (color - roi) * a_glow
        roi += (color - roi) * a_core
        roi += (255 - roi) * a_hot
        img[y0:y1, x0:x1] = roi.astype(np.uint8)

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

    def frame(self, i):
        return self._finish(self._background(i), i)

    def _finish(self, img, i):
        self._light(img, i)
        if self.s.clock:
            when = datetime.fromtimestamp(self.clock[i], self.tz)
            self._text(img, when.strftime(self.clock_format), self.font, right=False)
        if self.s.show_credit and self.s.credit:
            self._text(img, self.s.credit, self.small, right=True)
        return img

    def _all_frames(self):
        """Frames in order. The map is drawn here; lights and text in worker threads."""
        with ThreadPoolExecutor(4) as pool:
            queue = deque()
            for i in range(self.frames):
                queue.append(pool.submit(self._finish, self._background(i), i))
                if len(queue) >= 8:
                    yield queue.popleft().result()
            while queue:
                yield queue.popleft().result()

    def encode(self, out):
        """Write the MP4. A failed or interrupted render never leaves a broken file."""
        s = self.s
        out.parent.mkdir(parents=True, exist_ok=True)
        part = out.with_name(out.stem + ".part.mp4")
        cmd = [imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-loglevel", "error",
               "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{s.width}x{s.height}",
               "-r", str(s.fps), "-i", "-", "-an",
               "-vf", "scale=out_color_matrix=bt709:out_range=tv",
               "-c:v", "libx264", "-preset", "veryfast", "-crf", str(s.crf),
               "-pix_fmt", "yuv420p", "-colorspace", "bt709", "-color_primaries", "bt709",
               "-color_trc", "bt709", "-movflags", "+faststart",
               "-metadata", f"comment=Map: {s.credit}", str(part)]
        with tempfile.TemporaryFile() as err:
            proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=err)
            try:
                for i, img in enumerate(self._all_frames()):
                    proc.stdin.write(img.data)
                    if (i + 1) % (s.fps * 5) == 0:
                        self.log(f"  frame {i + 1}/{self.frames}")
                proc.stdin.close()
                code = proc.wait()
            except BrokenPipeError:
                code = proc.wait() or 1
            except BaseException:
                proc.kill()
                proc.wait()
                part.unlink(missing_ok=True)
                raise
            if code:
                part.unlink(missing_ok=True)
                err.seek(0)
                raise RuntimeError("ffmpeg failed: " + err.read().decode(errors="replace").strip())
        os.replace(part, out)
