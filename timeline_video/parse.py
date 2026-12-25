"""Read every known Timeline export format into one list of points."""
import json
import re
from bisect import bisect_left
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta

_NUM = re.compile(r"-?\d+(?:\.\d+)?")
# Visit/activity endpoints are only used where the path has no data nearby.
ANCHOR_GAP = timedelta(minutes=15)


@dataclass(frozen=True)
class Point:
    time: datetime
    lat: float
    lon: float
    mode: str = ""  # Google's activity type, e.g. IN_BUS


class TimelineError(Exception):
    """A problem the user can fix; shown without a traceback."""


def parse_latlng(text):
    """Accept '12.3°, 45.6°' (Android) and 'geo:12.3,45.6' (iOS)."""
    nums = _NUM.findall(text or "")
    if len(nums) != 2:
        return None
    return _valid(float(nums[0]), float(nums[1]))


def _valid(lat, lon):
    # (0, 0) is what broken fixes are recorded as.
    if abs(lat) > 85 or abs(lon) > 180 or (lat == 0 and lon == 0):
        return None
    return lat, lon


def _e7(obj, lat_key, lon_key):
    if not obj or lat_key not in obj or lon_key not in obj:
        return None
    return _valid(obj[lat_key] / 1e7, obj[lon_key] / 1e7)


def parse_time(text):
    t = datetime.fromisoformat(text)
    if t.tzinfo is None:
        raise ValueError("timestamp has no UTC offset")
    return t


def detect_format(data):
    if isinstance(data, dict):
        for key, name in (("semanticSegments", "android"), ("locations", "records"),
                          ("timelineObjects", "semantic-history")):
            if key in data:
                return name
    if isinstance(data, list) and data and isinstance(data[0], dict) and "startTime" in data[0]:
        return "ios"
    raise TimelineError("Unrecognised JSON: not a known Google Timeline export.")


class _Collector:
    def __init__(self):
        self.path, self.anchors, self.modes, self.skipped = [], [], [], 0

    def add(self, target, when, latlng):
        try:
            t = parse_time(when) if isinstance(when, str) else when
        except ValueError:
            t = None
        if t is None or latlng is None:
            self.skipped += 1
        else:
            target.append((t, *latlng))

    def mode(self, start, end, name):
        if name:
            self.modes.append((parse_time(start), parse_time(end), name))


def _segments(segments, out):
    """Android `semanticSegments`, and the near-identical iOS top-level list."""
    def loc(v):
        return parse_latlng(v.get("latLng") if isinstance(v, dict) else v)

    for s in segments:
        start, end = s["startTime"], s["endTime"]
        for p in s.get("timelinePath", []):
            when = p.get("time")
            if when is None:
                offset = float(p.get("durationMinutesOffsetFromStartTime", 0))
                when = parse_time(start) + timedelta(minutes=offset)
            out.add(out.path, when, parse_latlng(p.get("point")))
        if "activity" in s:
            a = s["activity"]
            out.add(out.anchors, start, loc(a.get("start")))
            out.add(out.anchors, end, loc(a.get("end")))
            out.mode(start, end, a.get("topCandidate", {}).get("type", "").upper().replace(" ", "_"))
        if "visit" in s:
            place = loc(s["visit"].get("topCandidate", {}).get("placeLocation"))
            out.add(out.anchors, start, place)
            out.add(out.anchors, end, place)


def _records(locations, out, max_accuracy=100):
    for r in locations:
        if r.get("accuracy", 0) > max_accuracy:
            continue
        when = r.get("timestamp")
        if when is None and "timestampMs" in r:
            when = datetime.fromisoformat("1970-01-01T00:00:00+00:00") + timedelta(
                milliseconds=int(r["timestampMs"]))
        out.add(out.path, when, _e7(r, "latitudeE7", "longitudeE7"))


def _semantic_history(objects, out):
    for o in objects:
        if "activitySegment" in o:
            a = o["activitySegment"]
            start, end = a["duration"]["startTimestamp"], a["duration"]["endTimestamp"]
            out.add(out.anchors, start, _e7(a.get("startLocation"), "latitudeE7", "longitudeE7"))
            out.add(out.anchors, end, _e7(a.get("endLocation"), "latitudeE7", "longitudeE7"))
            out.mode(start, end, a.get("activityType"))
            raw = a.get("simplifiedRawPath", {}).get("points", [])
            for p in raw:
                out.add(out.path, p.get("timestamp"), _e7(p, "latE7", "lngE7"))
            way = [] if raw else a.get("waypointPath", {}).get("waypoints", [])
            t0, t1 = parse_time(start), parse_time(end)
            for i, p in enumerate(way):  # waypoints carry no times: spread them evenly
                out.add(out.path, t0 + (t1 - t0) * (i + 1) / (len(way) + 1),
                        _e7(p, "latE7", "lngE7"))
        elif "placeVisit" in o:
            v = o["placeVisit"]
            place = _e7(v.get("location"), "latitudeE7", "longitudeE7")
            for key in ("startTimestamp", "endTimestamp"):
                out.add(out.anchors, v["duration"][key], place)


def load(path):
    """Return (points in time order, summary dict) for an export file."""
    try:
        with open(path, encoding="utf-8-sig") as f:
            return read(json.load(f))
    except FileNotFoundError:
        raise TimelineError(f"File not found: {path}") from None
    except json.JSONDecodeError as e:
        raise TimelineError(f"{path} is not valid JSON (line {e.lineno}); re-export it.") from None


def read(data):
    """The same, for already decoded JSON."""
    try:
        return _read(data)
    except (KeyError, TypeError, AttributeError, ValueError):
        raise TimelineError("This export has parts in an unexpected form and can't be read.") from None


def _read(data):
    fmt = detect_format(data)
    out = _Collector()
    if fmt == "android":
        _segments(data["semanticSegments"], out)
    elif fmt == "ios":
        _segments(data, out)
    elif fmt == "records":
        _records(data["locations"], out)
    else:
        _semantic_history(data["timelineObjects"], out)

    path_pts = sorted(out.path)
    times = [p[0] for p in path_pts]

    def isolated(t):
        i = bisect_left(times, t)
        return all(abs(times[j] - t) > ANCHOR_GAP for j in (i - 1, i) if 0 <= j < len(times))

    anchors = [a for a in out.anchors if isolated(a[0])]
    merged = sorted(path_pts + anchors)
    modes = sorted(out.modes)
    starts = [m[0] for m in modes]

    def mode_at(t):
        i = bisect_left(starts, t + timedelta(microseconds=1)) - 1
        return modes[i][2] if i >= 0 and t <= modes[i][1] else ""

    points, seen = [], set()
    for t, lat, lon in merged:
        if t not in seen:
            seen.add(t)
            points.append(Point(t, lat, lon, mode_at(t)))
    return points, {
        "format": fmt, "path_points": len(path_pts), "anchors_used": len(anchors),
        "points": len(points), "skipped": out.skipped,
        "modes": Counter(m[2] for m in modes),
    }


def select(points, start=None, end=None, tz=None):
    """Filter by local wall-clock time, [start, end). Bounds are naive datetimes."""
    def local(p):
        return (p.time.astimezone(tz) if tz else p.time).replace(tzinfo=None)
    return [p for p in points
            if (start is None or local(p) >= start) and (end is None or local(p) < end)]
