"""Street-level follow camera: films each road once, cutting past repeats."""
from concurrent.futures import ProcessPoolExecutor

import cv2
import numpy as np

from .render import SUBSTEPS, Renderer, _smooth
from .roads import RAIL_MODES, cut_spurs, extract, match_job
from .route import build_route, distance_m, ground_scale, mercator
from .tiles import TILE, Backdrop, _stamp, visible_tiles

STREETS_FROM = 12.5                       # below this zoom, streets are too small to match
STREET_ZOOM, OPEN_ROAD_DROP = 14.0, 1.3   # zoom out this much on fast roads and trains
PX_PER_SEC = 360                          # how fast the map streams past, at 1080p
CELL_M = 400                              # "same road" tolerance
DISSOLVE_S = 0.9                          # between stretches that are far apart
GLIDE_PX = 1500                           # closer than this, the camera glides across instead
CAMERA_S, ZOOM_S = 0.9, 1.3               # smoothing of camera position and zoom
DRIFT_PX = 120                            # about how far the dot may be from the centre
LABEL_SCALE = 1.25
WORKERS = 6


def new_ground(points):
    """For each hop, True if most of it is somewhere not visited on an earlier day."""
    route = build_route(points)
    xy = mercator([p.lat for p in points], [p.lon for p in points])
    scale = float(ground_scale(np.median(xy[:, 1])))
    cells = np.floor(route.xy * scale / CELL_M).astype(int).tolist()
    seen, today, day, flags = set(), set(), None, []
    for i in range(len(points) - 1):
        d = points[i + 1].time.date()
        if d != day:
            seen |= today
            today, day = set(), d
        # build_route makes 16 dense vertices per hop; sample between them on long hops.
        a, b = np.array(cells[i * 16]), np.array(cells[(i + 1) * 16])
        n = max(2, int(np.abs(b - a).max()) + 1)
        at = np.linspace(i * 16, (i + 1) * 16, n).round().astype(int)
        hop = [tuple(cells[k]) for k in at]
        new = [not any((x + u, y + v) in seen for u in (-1, 0, 1) for v in (-1, 0, 1)) for x, y in hop]
        today.update(hop)
        flags.append(sum(new) * 2 >= len(new))
    return np.array(flags)


def split_clips(points, keep_repeats=False, bridge_m=8000, min_m=1500):
    """Lists of consecutive points worth filming."""
    xy = mercator([p.lat for p in points], [p.lon for p in points])
    hop = distance_m(xy[:-1], xy[1:])
    hours = np.array([(b.time - a.time).total_seconds() / 3600 for a, b in zip(points, points[1:])])
    # No data was recorded here: cut, rather than invent a straight line across the map.
    gap = (hop > 40_000) | ((hours > 3) & (hop > 3000))
    flags = (np.ones(len(hop), bool) if keep_repeats else new_ground(points)) & ~gap
    edges = np.flatnonzero(np.diff(np.concatenate([[0], flags.astype(int), [0]])))
    runs = [list(r) for r in edges.reshape(-1, 2)]     # hop ranges [a, b)
    merged = []
    for a, b in runs:
        if merged and hop[merged[-1][1]:a].sum() < bridge_m and not gap[merged[-1][1]:a].any():
            merged[-1][1] = b
        else:
            merged.append([a, b])
    return [points[a:b + 1] for a, b in merged if hop[a:b].sum() >= min_m]


class Clip:
    """One continuous stretch with its own timing: position, zoom and clock per sample."""

    def __init__(self, points, legs, street_zoom, unit, drop=None):
        self.days = {p.time.date() for p in points}
        route = build_route(points, legs)
        self.xy, self.clock = cut_spurs(route.xy, route.clock)
        dist = np.concatenate([[0], np.cumsum(distance_m(self.xy[:-1], self.xy[1:]))])
        times = np.array([p.time.timestamp() for p in points])
        pos = mercator([p.lat for p in points], [p.lon for p in points])
        speed = distance_m(pos[:-1], pos[1:]) / np.maximum(np.diff(times), 1)
        fast = (speed > 45 / 3.6) | np.array([p.mode in RAIL_MODES for p in points[1:]])

        step = 50.0
        self.s = np.linspace(0, dist[-1], max(3, int(dist[-1] / step)))
        hop = np.clip(np.searchsorted(times, np.interp(self.s, dist, self.clock)) - 1, 0, len(fast) - 1)
        if drop is None:
            drop = OPEN_ROAD_DROP if street_zoom >= STREETS_FROM else 0
        zoom = street_zoom - drop * fast[hop]
        self.zoom = _smooth(np.stack([zoom, zoom], -1), 2500 / step)[:, 0]
        self.dist = dist
        per_px = ground_scale(self.xy[0, 1]) / (TILE * 2 ** self.zoom)
        ds = np.diff(self.s)
        # Seconds at the default streaming speed.
        self.t = np.concatenate([[0], np.cumsum(ds / (PX_PER_SEC * unit * (per_px[1:] + per_px[:-1]) / 2))])

    def sample(self, n):
        """n evenly timed samples: positions, zoom, clock."""
        s = np.interp(np.linspace(0, self.t[-1], n), self.t, self.s)
        xy = np.stack([np.interp(s, self.dist, self.xy[:, k]) for k in (0, 1)], -1)
        return xy, np.interp(s, self.s, self.zoom), np.interp(s, self.dist, self.clock)


class JourneyRenderer(Renderer):
    """settings.camera "fit" keeps the whole route in view instead of following the dot.

    draft=True plans without matching streets or listing every tile: enough for
    working out lengths and costs. clips reuses the clips of an earlier draft.
    """

    fixed = None  # map centre for camera "fit"
    haste = 1.0   # below 1, glides and the ending are shortened to fit a set length

    def __getstate__(self):  # render workers do not need the planning data
        return super().__getstate__() | {"points": None, "clips": None}

    def __init__(self, points, store, settings, tz, keep_repeats=False, log=print,
                 draft=False, clips=None):
        self.points, self.keep_repeats = points, keep_repeats
        self.duration = settings.length or settings.duration
        self.draft, self.clips, self.still = draft, clips, None
        super().__init__(None, store, settings, tz, log)

    def _plan(self):
        s = self.s
        # The user's zoom is the street zoom; bigger pictures get proportionally more map pixels.
        self.street = (s.zoom or STREET_ZOOM) + np.log2(self.unit)
        self.fixed, drop = None, None
        if s.camera == "fit":
            xy = mercator([p.lat for p in self.points], [p.lon for p in self.points])
            lo, hi = xy.min(0), xy.max(0)
            span = np.maximum(hi - lo, 1e-9)
            self.street = min(float(np.log2(min(s.width / span[0], s.height / span[1]) * 0.82 / TILE)),
                              15.0)
            self.fixed, drop = (lo + hi) / 2, 0
        if self.clips:
            return self._schedule(self.clips)
        stretches = split_clips(self.points, self.keep_repeats)
        if not stretches:
            raise RuntimeError("Nothing to show: no stretch longer than 1.5 km.")
        self.log(f"Filming {len(stretches)} stretches of road.")

        self.clips = [Clip(p, {}, self.street, self.unit, drop) for p in stretches]
        self._schedule(self.clips)
        if self.draft:
            return
        if self.street < STREETS_FROM:
            self.log(f"Joined with {self.joins[0]} camera glides and {self.joins[1]} dissolves.")
            return
        self.store.prefetch(self.tiles, self.log)
        keys = sorted({self.store.source(*k) for k in self.tiles})
        jobs = [(k, self.store._path(*k)) for k in keys if self.store._path(*k).exists()]
        if len(jobs) < 30:  # starting worker processes would take longer than the work
            legs = self._match(stretches, jobs, keys, lambda f, items, **_: map(f, items))
        else:
            with ProcessPoolExecutor(WORKERS) as pool:
                legs = self._match(stretches, jobs, keys, pool.map)
        hops, matched = sum(len(p) - 1 for p in stretches), sum(map(len, legs))
        self.log(f"Matched {matched} of {hops} hops to streets and railways, on this computer.")
        self._schedule([Clip(p, g, self.street, self.unit, drop) for p, g in zip(stretches, legs)])
        self.log(f"Joined with {self.joins[0]} camera glides and {self.joins[1]} dissolves.")

    def _match(self, stretches, jobs, keys, run):
        roads = {}
        for key, lines, places in run(extract, jobs, chunksize=8):
            roads[key] = lines
            self.store.places[key] = places
        work = [(p, self._lines_near(p, roads, keys[0][0])) for p in stretches]
        return list(run(match_job, work))

    @staticmethod
    def _lines_near(points, roads, z):
        xy = build_route(points).xy
        r = 1500 / ground_scale(xy[0, 1])
        near = set()
        for c in xy:
            x0, y0, x1, y1 = visible_tiles(c, r, r, z)
            near |= {(z, x, y) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1)}
        return [ln for k in sorted(near) for ln in roads.get(k, [])]

    def _schedule(self, clips):
        self._join(clips)
        for _ in range(8):  # glides and the ending add time: correct until the length is right
            length = self.s.length
            error = self.frames / self.s.fps - length if length else 0
            if abs(error) < 0.05:
                break
            extra = length + error - self.duration
            if extra > 0.4 * length:
                self.haste *= 0.4 * length / extra
                extra = 0.4 * length
            self.duration = max(length - extra, 0.5)
            self._join(clips)
        self._list_tiles()

    def _join(self, clips):
        """Work out every view, then join them: glides within a chain, dissolves between chains."""
        s = self.s
        rate = sum(c.t[-1] for c in clips) / self.duration if self.duration else 1.0
        shortest = min(1.5, 0.4 * self.duration / len(clips)) if self.duration else 1.5
        samples, base = [], 0
        chains, last = [], None      # each chain is a list of per-view column groups
        for n, c in enumerate(clips):
            frames = max(round(shortest * s.fps), 2, round(c.t[-1] / rate * s.fps))
            p, z, t = c.sample(frames * SUBSTEPS)
            samples.append(p)
            views = np.arange(frames) * SUBSTEPS
            part = dict(center=p[views], zoom=z[views], clock=t[views], last=base + views,
                        first=np.full(frames, base), light=np.ones(frames))
            if last is not None:
                jump = np.linalg.norm(p[0] - last["center"][-1]) * TILE * 2 ** min(z[0], last["zoom"][-1])
                if jump < GLIDE_PX * self.unit:
                    chains[-1].append(self._glide(last, part, jump))
                else:
                    chains.append([])
            else:
                chains.append([])
            chains[-1].append(part)
            last, base = part, base + len(p)
        hold = max(1, round(s.trail * s.fps * self.haste))  # at the end, wait while the trail shrinks into the dot
        samples.append(np.repeat(samples[-1][-1:], hold * SUBSTEPS, 0))
        chains[-1].append(dict(
            center=samples[-1][:hold], zoom=np.full(hold, last["zoom"][-1]),
            clock=np.full(hold, last["clock"][-1]), last=base + np.arange(hold) * SUBSTEPS,
            first=np.full(hold, last["first"][-1]), light=np.ones(hold)))

        joined = [{k: np.concatenate([part[k] for part in chain]) for k in chain[0]} for chain in chains]
        for c in joined:  # smooth across glides too, so the camera never stops dead
            c["zoom"] = _smooth(np.stack([c["zoom"]] * 2, -1), ZOOM_S * s.fps)[:, 0]
            c["center"] = self._follow(c["center"], c["zoom"], CAMERA_S * s.fps / max(rate, 1))
        column = lambda k: np.concatenate([c[k] for c in joined])
        if self.fixed is not None:
            for c in joined:
                c["center"][:] = self.fixed
        self.samples = np.concatenate(samples)
        self.centers, self.zooms = column("center"), column("zoom")
        self.first_sample, self.last_sample, self.light = column("first"), column("last"), column("light")

        # Output frame -> (view, view dissolving in or -1, amount).
        overlap = min(round(DISSOLVE_S * s.fps), min(len(c["zoom"]) for c in joined) // 2)
        out, start = [], 0
        ease = np.linspace(0, 1, overlap + 2)[1:-1]
        ease = ease * ease * (3 - 2 * ease)
        for n, c in enumerate(joined):
            size = len(c["zoom"])
            a = start + (overlap if n else 0)
            b = start + size - (overlap if n < len(joined) - 1 else 0)
            out += [(v, -1, 0.0) for v in range(a, b)]
            if n < len(joined) - 1:
                out += [(b + k, start + size + k, float(ease[k])) for k in range(overlap)]
            start += size
        self.out, self.frames = out, len(out)
        clock = column("clock")
        self.clock = np.array([clock[b if mix > 0.5 else a] for a, b, mix in out])
        self.joins = len(clips) - len(joined), len(joined) - 1
        self.scales = TILE * 2 ** self.zooms

    def _list_tiles(self):
        s = self.s
        self.maps, tiles = {}, set()
        for i in range(0, len(self.zooms), max(1, s.fps // 2) if self.draft else 1):
            for z, _ in self._layers(i):
                bd = self.maps.setdefault(z, Backdrop(self.store, z, 1.0, s.width, s.height))
                bd.set_scale(self.scales[i])
                x0, y0, x1, y1 = bd.view_tiles(self.centers[i])
                tiles.update((z, x, y) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1))
        self.tiles = sorted(tiles)
        needed = len({self.store.source(*k) for k in tiles})
        if needed > s.max_tiles:
            raise RuntimeError(f"This needs {needed} map tiles, over the limit of {s.max_tiles}. "
                               "Use a shorter date range, a lower --zoom, or raise --max-tiles.")
        self.zoom = float(self.zooms.max())

    def _follow(self, dot, zoom, sigma):
        """Camera path: smoother than the dot's, but always close enough to keep it centred.

        Smoothing looks ahead and behind, so at high speed it would leave the dot
        far off centre; the drift is therefore eased towards a fixed limit.
        """
        limit = DRIFT_PX * self.unit / (TILE * 2 ** zoom)
        path = _smooth(dot, sigma)
        for _ in range(2):  # limiting puts kinks in the path, so soften it again
            drift = path - dot
            far = np.maximum(np.linalg.norm(drift, axis=1), 1e-15)
            path = _smooth(dot + drift * (limit * np.tanh(far / limit) / far)[:, None], sigma / 4)
        return path

    def _glide(self, a, b, jump):
        """Views that carry the camera from the end of one stretch to the start of the next."""
        n = round(self.s.fps * float(np.clip(jump / (PX_PER_SEC * self.unit), 0.8, 3.0)) * self.haste)
        n = max(n, 2)
        u = np.linspace(0, 1, n + 2)[1:-1]
        # The camera leaves only once the dot has faded, and arrives before it returns.
        move = np.clip((u - 0.2) / 0.6, 0, 1)
        ease, late = move * move * (3 - 2 * move), u >= 0.5
        mix = lambda k: a[k][-1] + (b[k][0] - a[k][-1]) * (ease[:, None] if a[k].ndim > 1 else ease)
        pick = lambda k: np.where(late, b[k][0], a[k][-1])
        # The dot fades out where it was and back in where it continues.
        return dict(center=mix("center"), zoom=mix("zoom"), clock=pick("clock"), last=pick("last"),
                    first=pick("first"), light=np.clip((np.abs(2 * u - 1) - 0.6) / 0.4, 0, 1))

    def _layers(self, i):
        """[(tile zoom, opacity)]: cross-fades between detail levels while zooming."""
        z = self.zooms[i]
        if self.street < STREETS_FROM or self.fixed is not None:  # constant zoom
            return [(max(0, round(z)), 1.0)]
        low = int(np.floor(z))
        mix = float(np.clip((z - low - 0.35) / 0.3, 0, 1))
        return [(low + (mix == 1), 1.0)] if mix in (0, 1) else [(low, 1.0), (low + 1, mix)]

    def load_map(self, tiles=None):
        tiles = tiles or self.tiles
        self.store.prefetch(tiles, self.log)
        # One layout for all zooms, drawn on the finished view: names keep their size and
        # never appear twice while two detail levels are cross-fading.
        z = min(k[0] for k in tiles)
        keys = {(z, x >> (k - z), y >> (k - z)) for k, x, y in tiles}
        world = TILE * 2 ** z
        self.names = [((x + m.shape[1] / 2) / world, (y + m.shape[0] / 2) / world, m, h, c)
                      for x, y, m, h, c in self.store.labels(keys, self.unit * LABEL_SCALE,
                                                    detail=14 if self.street >= STREETS_FROM else None)]
        self.name_xy = np.array([n[:2] for n in self.names]).reshape(-1, 2)

    def frame(self, k):
        a, b, mix = self.out[k]
        img = self._view(a)
        if b >= 0:
            img = cv2.addWeighted(img, 1 - mix, self._view(b), mix, 0)
        return self._overlay(img, k)

    def _view(self, i):
        img = self._background(i)
        self._light(img, i)
        return img

    def frame_tiles(self, k):
        a, b, _ = self.out[k]
        return self._view_tiles(a) + (self._view_tiles(b) if b >= 0 else [])

    def _view_tiles(self, i):
        out = []
        for z, _ in self._layers(i):
            self.maps[z].set_scale(self.scales[i])
            x0, y0, x1, y1 = self.maps[z].view_tiles(self.centers[i])
            out += [(z, x, y) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1)]
        return out

    def _background(self, i):
        if self.fixed is None:
            return self._draw_map(i)
        if self.still is None:
            self.still = self._draw_map(i)
        return self.still.copy()

    def _draw_map(self, i):
        img = None
        for z, opacity in self._layers(i):
            bd = self.maps[z]
            bd.set_scale(self.scales[i])
            layer = bd.draw(self.centers[i])
            img = layer if img is None else cv2.addWeighted(img, 1 - opacity, layer, opacity, 0)
        px = (self.name_xy - self.centers[i]) * self.scales[i] + (self.s.width / 2, self.s.height / 2)
        near = np.all((px > -150) & (px < (self.s.width + 150, self.s.height + 150)), axis=1)
        for k in np.flatnonzero(near):
            _, _, mask, halo, color = self.names[k]
            # Shift by the fraction of a pixel too, or names would jitter against the map.
            x, y = px[k, 0] - mask.shape[1] / 2, px[k, 1] - mask.shape[0] / 2
            x0, y0 = int(np.floor(x)), int(np.floor(y))
            shift = np.float64([[1, 0, x - x0], [0, 1, y - y0]])
            size = (mask.shape[1] + 1, mask.shape[0] + 1)
            _stamp(img, x0, y0, cv2.warpAffine(mask, shift, size), cv2.warpAffine(halo, shift, size),
                   color, self.store.blank)
        return img
