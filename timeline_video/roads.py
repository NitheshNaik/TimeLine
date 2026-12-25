"""Match GPS points to streets and railways locally, using downloaded map tiles.

Nothing is sent anywhere: the road network comes from the same vector tiles the
map is drawn from.
"""
import numpy as np
from scipy.sparse import coo_matrix
from scipy.sparse.csgraph import dijkstra
from scipy.spatial import cKDTree

from .route import distance_m, ground_scale, mercator
from .vector import PLACES, _parse, _parts, place_name

RAIL_MODES = {"IN_TRAIN", "IN_SUBWAY", "IN_TRAM"}
# How far a fix may be from its line. Fixes on trains are poor, but railways are few.
NETWORKS = {"road": 450, "rail": 1500, "transit": 500}
# Cost per metre: prefer main roads when several routes are about as long.
COST = {"motorway": 0.85, "trunk": 0.85, "primary": 0.9, "secondary": 0.95, "tertiary": 1.0,
        "minor": 1.15, "service": 1.5, "path": 1.8, "rail": 1.0, "transit": 1.0}
STEP_M, JOIN_M = 60, 30


def extract(job):
    """Roads and place names of one tile, in world coordinates. Runs in a worker process."""
    (z, x, y), path = job
    data, n = _parse(path.read_bytes()), 2 ** z
    roads, places = [], []

    def world(coords, extent):
        return (np.asarray(coords, float) / extent + (x, y)) / n

    layer = data.get("transportation", {"features": []})
    for f in layer["features"]:
        cls = f["properties"].get("class")
        if cls in COST:
            roads += [(cls, world(part, layer["extent"])) for part in _parts(f["geometry"], "LineString")]
    layer = data.get("place", {"features": []})
    for f in layer["features"]:
        p, name = f["properties"], place_name(f["properties"])
        if name and p.get("class") in PLACES:
            places += [(name, p["class"], p.get("rank", 99), *world(pt, layer["extent"]))
                       for pt in _parts(f["geometry"], "Point")]
    return (z, x, y), roads, places


def build_graph(lines):
    """(node positions in local metres-ish units, sparse cost graph) from [(class, polyline)]."""
    scale = float(ground_scale(lines[0][1][0, 1]))
    pts, src, dst, cost, ends, base = [], [], [], [], [], 0
    for cls, line in lines:
        line = line * scale
        seg = np.linalg.norm(np.diff(line, axis=0), axis=1)
        s = np.concatenate([[0], np.cumsum(seg)])
        if s[-1] == 0:
            continue
        at = np.unique(np.concatenate([s, np.arange(0, s[-1], STEP_M)]))
        dense = np.stack([np.interp(at, s, line[:, k]) for k in (0, 1)], -1)
        ids = np.arange(base, base + len(dense))
        pts.append(dense)
        src.append(ids[:-1])
        dst.append(ids[1:])
        cost.append(np.diff(at) * COST[cls])
        ends += [ids[0], ids[-1]]
        base += len(dense)
    pts = np.vstack(pts)
    # Roads that meet share a vertex: merge those within about a metre.
    _, first, node = np.unique(np.round(pts / 1.5).astype(np.int64), axis=0,
                               return_index=True, return_inverse=True)
    node = node.ravel()
    xy = pts[first]
    # Join loose ends (tile borders, simplified junctions) to their neighbours.
    ends = np.unique(node[ends])
    gap, near = cKDTree(xy).query(xy[ends], k=min(4, len(xy)), distance_upper_bound=JOIN_M)
    ok = np.isfinite(gap) & (gap > 0)
    a = np.concatenate([node[np.concatenate(src)], np.repeat(ends, gap.shape[1])[ok.ravel()]])
    b = np.concatenate([node[np.concatenate(dst)], near[ok]])
    w = np.concatenate([np.concatenate(cost), gap[ok] * 1.5])
    keep = a != b
    a, b, w = a[keep], b[keep], np.maximum(w[keep], 0.01)
    # Parallel edges would be summed by the sparse format; keep the cheapest instead.
    lo, hi = np.minimum(a, b), np.maximum(a, b)
    order = np.lexsort((w, hi, lo))
    lo, hi, w = lo[order], hi[order], w[order]
    uniq = np.concatenate([[True], (np.diff(lo) != 0) | (np.diff(hi) != 0)])
    graph = coo_matrix((w[uniq], (lo[uniq], hi[uniq])), shape=(len(xy), len(xy))).tocsr()
    graph = graph + graph.T
    return xy, graph, scale


def _candidates(tree, xy, p, reach):
    """Up to 4 spread-out nodes near p, nearest first."""
    dist, idx = tree.query(p, k=min(24, len(xy)), distance_upper_bound=reach)
    chosen = []
    for d, i in zip(np.atleast_1d(dist), np.atleast_1d(idx)):
        if np.isfinite(d) and all(np.linalg.norm(xy[i] - xy[j]) > 45 for _, j in chosen):
            chosen.append((float(d), int(i)))
            if len(chosen) == 4:
                break
    return chosen


def match(points, lines, reach=NETWORKS["road"]):
    """{hop: mercator polyline} following `lines`; hops with no good match are left out.
    A point far from every line is treated as a bad fix and passed over.

    Viterbi: choose the node for each point so that nodes are close to their
    points and the way between them is not much longer than the straight line.
    """
    if len(points) < 2 or not lines:
        return {}
    xy, graph, scale = build_graph(lines)
    tree = cKDTree(xy)
    pos = mercator([p.lat for p in points], [p.lon for p in points]) * scale
    cands = [_candidates(tree, xy, p, reach) for p in pos]
    used = [i for i, c in enumerate(cands) if c]
    cands, pos = [cands[i] for i in used], pos[used]
    legs = {}

    def finish(chain, last):
        """Walk back through one unbroken chain of matched hops."""
        k = int(np.argmin(last))
        for hop, back, pred in reversed(chain):
            j = int(back[k])
            node, start, nodes = cands[hop + 1][k][1], cands[hop][j][1], []
            while node != start:
                nodes.append(node)
                node = pred[j, node]
            leg = xy[[start] + nodes[::-1]] / scale
            legs[used[hop]] = leg
            for skipped in range(used[hop] + 1, used[hop + 1]):
                legs[skipped] = leg[-1:]
            k = j

    chain, score = [], None
    for i in range(len(cands) - 1):
        here, there = cands[i], cands[i + 1]
        if score is None:
            score = np.array([d * 1.5 for d, _ in here])
        ok = False
        if here and there:
            straight = float(np.linalg.norm(pos[i + 1] - pos[i]))
            cost, pred = dijkstra(graph, indices=[n for _, n in here],
                                  limit=2.5 * straight + 1500, return_predecessors=True)
            total = score[:, None] + np.abs(cost[:, [n for _, n in there]] - straight)
            ok = np.isfinite(total).any()
        if ok:
            back = total.argmin(0)
            chain.append((i, back, pred))
            score = total.min(0) + [d * 1.5 for d, _ in there]
            if len(chain) >= 60:  # each hop holds large arrays, so settle long chains early
                finish(chain, score)
                # Continue from the node just chosen, so the route stays connected.
                best = int(np.argmin(score))
                cands[i + 1], chain, score = [there[best]], [], np.zeros(1)
        else:
            if chain:
                finish(chain, score)
            chain, score = [], None
    if chain:
        finish(chain, score)
    return legs


def _network(mode):
    return "transit" if mode == "IN_SUBWAY" else "rail" if mode in RAIL_MODES else "road"


def match_job(job):
    """Match one clip, switching between roads, railways and metro lines."""
    points, lines = job
    split = {name: [] for name in NETWORKS}
    for line in lines:
        split[line[0] if line[0] in split else "road"].append(line)
    legs, i = {}, 0
    while i < len(points) - 1:
        name, j = _network(points[i + 1].mode), i + 1
        while j < len(points) - 1 and _network(points[j + 1].mode) == name:
            j += 1
        for hop, leg in match(points[i:j + 1], split[name], NETWORKS[name]).items():
            legs[i + hop] = leg
        i = j
    return legs


def cut_spurs(xy, clock, limit_m=500):
    """Remove short out-and-back detours caused by a fix landing on a side street."""
    keys = [tuple(k) for k in np.round(xy * ground_scale(xy[0, 1]) / 3).astype(np.int64).tolist()]
    step = np.concatenate([[0], distance_m(xy[:-1], xy[1:])])
    out, where, travelled = [], {}, [0.0]
    for i, key in enumerate(keys):
        here = travelled[-1] + step[i] if out else 0.0
        j = where.get(key)
        if j is not None and here - travelled[j + 1] < limit_m:
            for old in out[j + 1:]:
                where.pop(keys[old], None)
            del out[j + 1:], travelled[j + 2:]
            where[key] = j
            continue
        where[key] = len(out)
        out.append(i)
        travelled.append(here)
    return xy[out], clock[out]
