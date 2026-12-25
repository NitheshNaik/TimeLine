"""Street-level follow camera: films each road once, cutting past repeats."""
from concurrent.futures import ProcessPoolExecutor

import cv2
import numpy as np

from .render import SUBSTEPS, Renderer, _smooth
from .roads import RAIL_MODES, cut_spurs, extract, match_job
from .route import build_route, distance_m, ground_scale, mercator
from .tiles import TILE, Backdrop, _stamp, visible_tiles

STREET_ZOOM, OPEN_ROAD_DROP = 14.0, 1.3   # zoom out this much on fast roads and trains
PX_PER_SEC = 650                          # how fast the map streams past, at 1080p
CELL_M = 400                              # "same road" tolerance
FADE_S = 0.3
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


def split_clips(points, keep_repeats=False, bridge_m=3000, min_m=1000):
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

    def __init__(self, points, legs, street_zoom, unit):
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
        zoom = street_zoom - OPEN_ROAD_DROP * fast[hop]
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
    def __init__(self, points, store, settings, tz, keep_repeats=False, log=print):
        self.points, self.keep_repeats, self.duration = points, keep_repeats, settings.duration
        super().__init__(None, store, settings, tz, log)

    def _plan(self):
        s = self.s
        # The user's zoom is the street zoom; bigger pictures get proportionally more map pixels.
        self.street = (s.zoom or STREET_ZOOM) + np.log2(self.unit)
        stretches = split_clips(self.points, self.keep_repeats)
        if not stretches:
            raise RuntimeError("Nothing to show: no stretch longer than 1 km.")
        self.log(f"Filming {len(stretches)} stretches of road.")

        none = [{} for _ in stretches]
        self._schedule([Clip(p, g, self.street, self.unit) for p, g in zip(stretches, none)])
        self.store.prefetch(self.tiles, self.log)
        keys = sorted({self.store.source(*k) for k in self.tiles})
        jobs = [(k, self.store._path(*k)) for k in keys if self.store._path(*k).exists()]
        with ProcessPoolExecutor(WORKERS) as pool:
            roads = {}
            for key, lines, places in pool.map(extract, jobs, chunksize=8):
                roads[key] = lines
                self.store.places[key] = places
            z = keys[0][0]
            work = [(p, self._lines_near(p, roads, z)) for p in stretches]
            legs = list(pool.map(match_job, work))
        hops, matched = sum(len(p) - 1 for p in stretches), sum(map(len, legs))
        self.log(f"Matched {matched} of {hops} hops to streets and railways, on this computer.")
        self._schedule([Clip(p, g, self.street, self.unit) for p, g in zip(stretches, legs)])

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
        """Lay the clips end to end and work out every frame's view."""
        s = self.s
        natural = sum(c.t[-1] for c in clips)
        rate = natural / self.duration if self.duration else 1.0
        xy, zoom, clock, start, fade, centers = [], [], [], [], [], []
        base, ramp = 0, max(1, round(FADE_S * s.fps))
        for n, c in enumerate(clips):
            frames = max(2 * ramp, round(c.t[-1] / rate * s.fps))
            p, z, t = c.sample(frames * SUBSTEPS)
            if n == len(clips) - 1:  # hold at the end while the trail fades
                hold = round(s.trail * s.fps)
                pad = lambda a: np.concatenate([a, np.repeat(a[-1:], hold * SUBSTEPS, 0)])
                p, z, t, frames = pad(p), pad(z), pad(t), frames + hold
            xy.append(p)
            zoom.append(_smooth(np.stack([z, z], -1)[::SUBSTEPS], 0.6 * s.fps)[:, 0])
            clock.append(t[::SUBSTEPS])
            centers.append(_smooth(p[::SUBSTEPS], 0.35 * s.fps))
            start.append(np.full(frames, base))
            k = np.arange(frames)
            fade.append(np.clip(np.minimum(k + 1, frames - k) / ramp, 0, 1))
            base += frames * SUBSTEPS
        self.samples, self.clock = np.concatenate(xy), np.concatenate(clock)
        self.zooms, self.centers = np.concatenate(zoom), np.concatenate(centers)
        self.first_sample, self.fade = np.concatenate(start), np.concatenate(fade)
        self.frames = len(self.clock)
        self.scales = TILE * 2 ** self.zooms

        self.maps, tiles = {}, set()
        for i in range(self.frames):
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

    def _layers(self, i):
        """[(tile zoom, opacity)]: cross-fades between detail levels while zooming."""
        z = self.zooms[i]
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
                      for x, y, m, h, c in self.store.labels(keys, self.unit, detail=14)]
        self.name_xy = np.array([n[:2] for n in self.names]).reshape(-1, 2)

    def frame_tiles(self, i):
        out = []
        for z, _ in self._layers(i):
            self.maps[z].set_scale(self.scales[i])
            x0, y0, x1, y1 = self.maps[z].view_tiles(self.centers[i])
            out += [(z, x, y) for x in range(x0, x1 + 1) for y in range(y0, y1 + 1)]
        return out

    def _background(self, i):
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
            _stamp(img, round(px[k, 0] - mask.shape[1] / 2), round(px[k, 1] - mask.shape[0] / 2),
                   mask, halo, color, self.store.blank)
        return img
