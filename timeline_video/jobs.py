"""Everything the web interface needs: options, estimates, previews and render jobs.

Run as a module, it renders one job: it reads a pickled (points, options, output)
from its parent on stdin, so location data is never written to disk.
"""
import json
import pickle
import sys
from collections import defaultdict
from dataclasses import dataclass, fields, replace
from datetime import date
from pathlib import Path

import cv2
import numpy as np

from .journey import PX_PER_SEC, STREETS_FROM, JourneyRenderer
from .parse import TimelineError
from .render import Settings
from .route import distance_m, mercator
from .vector import CREDIT, STYLES, VectorStore

VIEWS = {"street": 14.0, "town": 11.0, "region": 9.0, "overview": None}
QUALITY = {"720p": 720, "1080p": 1080, "1440p": 1440, "4k": 2160}
SHAPES = {"wide": (16, 9), "tall": (9, 16), "square": (1, 1)}
DETAIL = {"standard": 23, "high": 18}
MAX_TILES = 3000


@dataclass(frozen=True)
class Options:
    start: str = ""
    end: str = ""
    view: str = "region"
    repeats: bool = True
    length: float | None = None     # seconds; None = comfortable speed
    quality: str = "1080p"
    shape: str = "wide"
    detail: str = "high"
    fps: int = 60
    theme: str = "dark"
    color: str = "#ff232d"
    trail: float = 3.0
    names: bool = True
    clock: bool = True
    credit: bool = False

    @classmethod
    def read(cls, raw):
        """Validate untrusted input; anything unexpected is an error, never a guess."""
        if not isinstance(raw, dict) or set(raw) - {f.name for f in fields(cls)}:
            raise TimelineError("Unknown option.")
        o = cls(**raw)
        choices = (("view", VIEWS), ("quality", QUALITY), ("shape", SHAPES), ("detail", DETAIL),
                   ("theme", STYLES), ("fps", (30, 60)))
        for name, allowed in choices:
            value = getattr(o, name)
            if not isinstance(value, (str, int)) or isinstance(value, bool) or value not in allowed:
                raise TimelineError(f"Invalid {name}.")
        if any(type(getattr(o, n)) is not bool for n in ("repeats", "names", "clock", "credit")):
            raise TimelineError("Invalid switch.")
        number = lambda v, lo, hi: type(v) in (int, float) and lo <= v <= hi
        if o.length is not None and not number(o.length, 5, 7200):
            raise TimelineError("Video length must be between 5 seconds and 2 hours.")
        if not number(o.trail, 0.5, 15):
            raise TimelineError("Trail must be between 0.5 and 15 seconds.")
        c = o.color
        if not (isinstance(c, str) and len(c) == 7 and c[0] == "#"
                and all(ch in "0123456789abcdefABCDEF" for ch in c[1:])):
            raise TimelineError("Invalid colour.")
        try:
            if date.fromisoformat(o.start) > date.fromisoformat(o.end):
                raise TimelineError("The first day is after the last day.")
        except (TypeError, ValueError):
            raise TimelineError("Choose a first and last day.") from None
        return o

    def size(self):
        short, (w, h) = QUALITY[self.quality], SHAPES[self.shape]
        scale = short / min(w, h)
        return round(w * scale / 2) * 2, round(h * scale / 2) * 2


def daily_km(points):
    """{day: km} for every day that has points."""
    xy = mercator([p.lat for p in points], [p.lon for p in points])
    km = defaultdict(float)
    for p in points:
        km[p.time.date()] += 0.0
    for p, d in zip(points[1:], distance_m(xy[:-1], xy[1:])):
        km[p.time.date()] += float(d) / 1000
    return dict(km)


def select_days(points, o):
    first, last = date.fromisoformat(o.start), date.fromisoformat(o.end)
    chosen = [p for p in points if first <= p.time.date() <= last]
    if len(chosen) < 2:
        raise TimelineError("There is no movement on these days.")
    return chosen


def make_renderer(points, o, cache, offline=False, log=print, **kw):
    zoom = VIEWS[o.view]
    w, h = o.size()
    settings = Settings(w, h, fps=o.fps, length=o.length, duration=None, trail=o.trail,
                        camera="fit" if zoom is None else "street", zoom=zoom,
                        color=tuple(bytes.fromhex(o.color[1:])[::-1]), clock=o.clock, credit=CREDIT,
                        show_credit=o.credit, crf=DETAIL[o.detail], max_tiles=MAX_TILES)
    store = VectorStore(cache, o.theme, o.names, offline, source_zoom=13)
    return JourneyRenderer(points, store, settings, points[0].time.tzinfo, o.repeats, log, **kw)


def estimate(points, o, cache, clips=None, speed=1.0):
    """Length, size and render time, from a real (draft) plan. Returns (facts, clips)."""
    r = make_renderer(points, o, cache, log=lambda *_: None, draft=True, clips=clips)
    w, h = o.size()
    natural = sum(c.t[-1] for c in r.clips)
    seconds = r.frames / o.fps
    # Without a set length the map moves at PX_PER_SEC; a shorter video moves it faster.
    rate = natural / r.duration if r.duration else 1.0
    comfortable = natural + (seconds - (r.duration or natural))
    sources = {r.store.source(*k) for k in r.tiles}
    missing = sum(not r.store._path(*k).exists() for k in sources)
    megapixels = w * h / 1e6
    streets = r.street >= STREETS_FROM
    work = ((35 if streets else 20) + r.frames * (0.004 + 0.0072 * megapixels)            # start-up, drawing, encoding
            + (len(r.points) * 0.02 + len(r.tiles) * 0.004 if streets else len(r.points) * 0.0006))
    days = set().union(*(c.days for c in r.clips))
    bits = (1.85 if streets else 3.3) * megapixels * (o.fps / 60) ** 0.5 * (1 if o.detail == "high" else 0.55)
    return {
        "days": len(days), "stretches": len(r.clips),
        "km": round(sum(float(c.dist[-1]) for c in r.clips) / 1000),
        "video_seconds": round(seconds, 1), "comfortable_seconds": round(max(comfortable, 5)),
        "map_speed": round(PX_PER_SEC * rate), "follows": o.view != "overview",
        "work_seconds": round(work * speed + missing * 0.09), "work_model": work,
        "download_tiles": missing, "megabytes": round(bits * seconds / 8, 1),
        "size": [w, h],
    }, r.clips


def preview(points, o, cache, offline=False):
    """One JPEG frame in the chosen style, at modest size."""
    o = replace(o, quality="720p", length=None)
    if o.view != "overview":
        # A single typical day is enough to show the view, and quick to prepare.
        km = daily_km(points)
        day = min(km, key=lambda d: (abs(km[d] - 40), d))
        points = [p for p in points if p.time.date() == day] if km[day] > 2 else points
        xy = mercator([p.lat for p in points], [p.lon for p in points])
        far = np.concatenate([[0], np.cumsum(distance_m(xy[:-1], xy[1:]))])
        limit = {"street": 25_000, "town": 120_000, "region": 600_000}[o.view]
        points = points[:max(2, int(np.searchsorted(far, limit)))]
        o = replace(o, repeats=True)
    r = make_renderer(points, o, cache, offline, log=lambda *_: None)
    k = int(r.frames * 0.6)
    r.load_map(sorted(set(r.frame_tiles(k))))
    ok, jpg = cv2.imencode(".jpg", r.frame(k), [cv2.IMWRITE_JPEG_QUALITY, 90])
    return jpg.tobytes()


def main():
    points, raw, out, cache, offline = pickle.load(sys.stdin.buffer)

    def say(**message):
        print(json.dumps(message), flush=True)

    def log(text):
        text = text.strip()
        if text.startswith("part "):
            done, total = text[5:].split("/")
            say(stage="render", done=int(done), total=int(total))
        else:
            say(stage="map" if text.startswith("Map tiles") or "/" in text[:12] else "plan", note=text)

    try:
        o = Options.read(raw)
        say(stage="plan", note="Planning the route")
        r = make_renderer(select_days(points, o), o, Path(cache), offline, log)
        r.load_map()
        say(stage="render", done=0, total=0)
        r.encode(Path(out))
        say(stage="done")
    except (TimelineError, RuntimeError) as e:
        say(stage="error", note=str(e))
        sys.exit(1)


if __name__ == "__main__":
    main()
