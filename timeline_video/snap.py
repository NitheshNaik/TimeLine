"""Optional: follow real roads using an OSRM server.

This sends the route's exact coordinates to that server, so it is only used
when explicitly requested. Point --osrm-url at a local server to keep them private.
"""
import hashlib
import json
import os
import time

import requests

from .route import distance_m, mercator

PUBLIC_OSRM = "https://router.project-osrm.org"
OFF_ROAD = {"IN_TRAIN", "IN_SUBWAY", "IN_TRAM", "FLYING", "IN_FERRY"}
BATCH = 50


def _plausible(leg, a, b):
    """Reject detours, which mean a GPS fix landed on the wrong road."""
    straight = float(distance_m(a, b))
    road = float(distance_m(leg[:-1], leg[1:]).sum())
    return road <= 1.7 * straight + 250


def _request(session, url, coords, cache_dir):
    key = hashlib.sha256(f"{url}|{coords}".encode()).hexdigest()
    cached = cache_dir / "osrm" / f"{key}.json"
    if cached.exists():
        return json.loads(cached.read_text())
    r = session.get(f"{url}/route/v1/driving/{coords}",
                    params={"overview": "false", "steps": "true", "geometries": "geojson"}, timeout=30)
    r.raise_for_status()
    legs = [[c for s in leg["steps"] for c in s["geometry"]["coordinates"]]
            for leg in r.json()["routes"][0]["legs"]]
    cached.parent.mkdir(parents=True, exist_ok=True)
    tmp = cached.with_suffix(".tmp")
    tmp.write_text(json.dumps(legs))
    os.replace(tmp, cached)
    time.sleep(1)  # the public server asks for at most one request a second
    return legs


def snap_legs(points, cache_dir, url=PUBLIC_OSRM, log=print):
    """Return {hop index: mercator polyline} for every hop that snapped well."""
    xy = mercator([p.lat for p in points], [p.lon for p in points])
    result, failed = {}, 0
    with requests.Session() as session:
        session.headers["User-Agent"] = "timeline-video/1.0"
        for start in range(0, len(points) - 1, BATCH):
            chunk = points[start:start + BATCH + 1]
            coords = ";".join(f"{p.lon:.6f},{p.lat:.6f}" for p in chunk)
            try:
                legs = _request(session, url.rstrip("/"), coords, cache_dir)
            except (requests.RequestException, ValueError, KeyError, IndexError):
                failed += 1  # never log the exception: its URL contains coordinates
                if failed >= 3:
                    log("Road server unavailable; using smooth curves for the rest.")
                    break
                continue
            for k, coordinates in enumerate(legs):
                i = start + k
                if len(coordinates) < 2 or points[i + 1].mode in OFF_ROAD:
                    continue
                leg = mercator([c[1] for c in coordinates], [c[0] for c in coordinates])
                if _plausible(leg, xy[i], xy[i + 1]):
                    result[i] = leg
    log(f"Snapped {len(result)} of {len(points) - 1} hops to roads.")
    return result
