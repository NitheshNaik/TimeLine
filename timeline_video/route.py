"""Clean sparse GPS points and turn them into a smooth, evenly paced route."""
from dataclasses import dataclass

import numpy as np

EARTH_M = 40_075_016.686


def mercator(lat, lon):
    """Lat/lon to Web Mercator, normalised so the whole world is 0..1."""
    lat, lon = np.radians(np.asarray(lat, float)), np.asarray(lon, float)
    return np.stack([lon / 360 + 0.5, 0.5 - np.arcsinh(np.tan(lat)) / (2 * np.pi)], axis=-1)


def ground_scale(y):
    """Metres per mercator unit at mercator y (Mercator stretches away from the equator)."""
    return EARTH_M / np.cosh((0.5 - np.asarray(y)) * 2 * np.pi)


def distance_m(a, b):
    """Ground distance between mercator points; accurate at the hop lengths used here."""
    a, b = np.asarray(a), np.asarray(b)
    return np.linalg.norm(b - a, axis=-1) * ground_scale((a[..., 1] + b[..., 1]) / 2)


def drop_phantoms(points, cell_m=100, far_m=2500):
    """Remove cell-tower positions: spots seen repeatedly, but only as sudden jumps.

    A real place is approached or stayed at; a phantom is always one lone point
    far from both its neighbours, which are close to each other.
    """
    if len(points) < 3:
        return list(points)
    xy = mercator([p.lat for p in points], [p.lon for p in points])
    before, after = distance_m(xy[:-2], xy[1:-1]), distance_m(xy[1:-1], xy[2:])
    direct = distance_m(xy[:-2], xy[2:])
    jump = np.zeros(len(points), bool)
    jump[1:-1] = (np.minimum(before, after) > far_m) & (direct < 0.6 * (before + after))
    cells = np.floor(xy * ground_scale(xy[:, 1].mean()) / cell_m).astype(np.int64)
    _, cell = np.unique(cells, axis=0, return_inverse=True)
    cell = cell.ravel()
    visits, jumps = np.bincount(cell), np.bincount(cell, weights=jump)
    phantom = (visits >= 2) & (jumps >= 0.8 * visits)
    return [p for p, bad in zip(points, phantom[cell]) if not bad]


def clean(points, max_kmh=250.0, min_move_m=40.0):
    """Drop GPS spikes, then collapse the jitter recorded while standing still.

    A spike is a point that is implausibly fast to reach *and* to leave, and
    whose removal makes the route much shorter. A genuinely fast leg (a flight)
    fails that last test and is kept. A slower limit applies when the next point
    is back where it started: that is the phone flipping between two cell towers.
    """
    points = drop_phantoms(points)
    if len(points) < 2:
        return list(points)
    xy = mercator([p.lat for p in points], [p.lon for p in points])
    t = np.array([p.time.timestamp() for p in points])
    vmax = max_kmh / 3.6

    kept = []
    for i in range(len(points)):
        kept.append(i)
        while len(kept) >= 3:
            a, b, c = kept[-3:]
            ab, bc, ac = distance_m(xy[a], xy[b]), distance_m(xy[b], xy[c]), distance_m(xy[a], xy[c])
            limit = 60 / 3.6 if ac < 0.1 * (ab + bc) else vmax
            fast = ab > limit * max(t[b] - t[a], 1) and bc > limit * max(t[c] - t[b], 1)
            if not (fast and ab + bc > 2 * ac):
                break
            del kept[-2]

    moving = [kept[0]]
    for i in kept[1:]:
        if distance_m(xy[moving[-1]], xy[i]) >= min_move_m:
            moving.append(i)
    return [points[i] for i in moving]


def _spline(p0, p1, p2, p3, n):
    """Centripetal Catmull-Rom from p1 to p2: smooth, with no loops or cusps."""
    knots = [0.0]
    for a, b in ((p0, p1), (p1, p2), (p2, p3)):
        knots.append(knots[-1] + max(np.linalg.norm(b - a) ** 0.5, 1e-9))
    t0, t1, t2, t3 = knots
    t = np.linspace(t1, t2, n)[:, None]
    a1 = ((t1 - t) * p0 + (t - t0) * p1) / (t1 - t0)
    a2 = ((t2 - t) * p1 + (t - t1) * p2) / (t2 - t1)
    a3 = ((t3 - t) * p2 + (t - t2) * p3) / (t3 - t2)
    b1 = ((t2 - t) * a1 + (t - t0) * a2) / (t2 - t0)
    b2 = ((t3 - t) * a2 + (t - t1) * a3) / (t3 - t1)
    return ((t2 - t) * b1 + (t - t1) * b2) / (t2 - t1)


@dataclass
class Route:
    xy: np.ndarray        # dense mercator polyline
    dist: np.ndarray      # cumulative metres at each vertex
    clock: np.ndarray     # unix time at each vertex
    progress: np.ndarray  # cumulative pacing weight at each vertex, 0..1

    @property
    def length_m(self):
        return float(self.dist[-1])

    def at(self, progress):
        """Positions (n, 2) for progress values in 0..1."""
        return np.stack([np.interp(progress, self.progress, self.xy[:, k]) for k in (0, 1)], -1)

    def clock_at(self, progress):
        return np.interp(progress, self.progress, self.clock)


def build_route(points, legs=None, pace="distance"):
    """Join points into a dense polyline.

    legs: optional {hop index: mercator polyline} of road geometry; other hops
    are splined. pace="distance" moves at constant ground speed. pace="time"
    follows real speeds, clamped to 1.5-40 m/s so stops do not freeze the video.
    """
    if len(points) < 2:
        raise ValueError("need at least two distinct points")
    legs = legs or {}
    xy = mercator([p.lat for p in points], [p.lon for p in points])
    t = np.array([p.time.timestamp() for p in points])
    padded = np.vstack([2 * xy[0] - xy[1], xy, 2 * xy[-1] - xy[-2]])

    all_xy, all_t, all_w = [xy[:1]], [t[:1]], [np.zeros(1)]
    weight = 0.0
    for i in range(len(xy) - 1):
        if i in legs:
            curve = np.vstack([all_xy[-1][-1:], legs[i]])
        else:
            curve = _spline(*padded[i:i + 4], 17)
            curve[0] = all_xy[-1][-1]
        d = np.concatenate([[0], np.cumsum(distance_m(curve[:-1], curve[1:]))])
        total = d[-1]
        frac = d / total if total > 0 else np.linspace(0, 1, len(d))
        hop = total if pace == "distance" else float(np.clip(t[i + 1] - t[i], total / 40, total / 1.5))
        all_xy.append(curve[1:])
        all_t.append(t[i] + frac[1:] * (t[i + 1] - t[i]))
        all_w.append(weight + frac[1:] * hop)
        weight += hop

    xy, clock, w = np.vstack(all_xy), np.concatenate(all_t), np.concatenate(all_w)
    dist = np.concatenate([[0], np.cumsum(distance_m(xy[:-1], xy[1:]))])
    return Route(xy, dist, clock, w / w[-1])


def ease_progress(n, ramp=0.06):
    """Progress for n frames: constant speed with short smooth ramps at both ends."""
    u = np.linspace(0, 1, n)
    speed = np.minimum(1, np.minimum(u, 1 - u) / ramp)
    speed = speed * speed * (3 - 2 * speed)
    s = np.concatenate([[0], np.cumsum((speed[1:] + speed[:-1]) / 2)])
    return s / s[-1]
