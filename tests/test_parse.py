"""All coordinates here are made up around public London landmarks."""
import json
from datetime import datetime

import pytest

from timeline_video.parse import TimelineError, load, parse_latlng, select

T = "2024-01-01T10:%02d:00.000+00:00"


def write(tmp_path, data):
    f = tmp_path / "t.json"
    f.write_text(json.dumps(data), encoding="utf-8")
    return f


def test_latlng_variants():
    assert parse_latlng("51.5°, -0.12°") == (51.5, -0.12)
    assert parse_latlng("geo:51.5,-0.12") == (51.5, -0.12)
    for bad in ("", None, "0°, 0°", "99°, 0°"):
        assert parse_latlng(bad) is None


def test_android(tmp_path):
    segs = [
        {"startTime": T % 0, "endTime": T % 30, "timelinePath": [
            {"point": "51.51°, -0.12°", "time": T % 10},
            {"point": "51.50°, -0.12°", "time": T % 5},
            {"point": "51.50°, -0.12°", "time": T % 5}]},
        {"startTime": T % 0, "endTime": T % 59, "activity": {
            "start": {"latLng": "51.40°, -0.1°"}, "end": {"latLng": "51.6°, -0.1°"},
            "topCandidate": {"type": "IN_BUS"}}}]
    pts, info = load(write(tmp_path, {"semanticSegments": segs}))
    # Sorted, deduplicated; the anchor at :00 is near path data, the one at :59 is not.
    assert [p.lat for p in pts] == [51.50, 51.51, 51.6]
    assert pts[0].mode == "IN_BUS" and info["format"] == "android"


def test_ios_offsets(tmp_path):
    pts, info = load(write(tmp_path, [{
        "startTime": T % 0, "endTime": T % 30,
        "timelinePath": [{"point": "geo:51.5,-0.1", "durationMinutesOffsetFromStartTime": "7"}]}]))
    assert pts[0].time.minute == 7 and info["format"] == "ios"


def test_records(tmp_path):
    pts, _ = load(write(tmp_path, {"locations": [
        {"latitudeE7": 515000000, "longitudeE7": -1000000, "timestampMs": "1704103200000"},
        {"latitudeE7": 515000000, "longitudeE7": -1000000, "timestamp": "2024-01-01T11:00:00Z"},
        {"latitudeE7": 1, "longitudeE7": 1, "accuracy": 5000, "timestamp": "2024-01-01T11:00:00Z"}]}))
    assert [p.time.hour for p in pts] == [10, 11]


def test_semantic_history(tmp_path):
    loc = lambda e: {"latitudeE7": e, "longitudeE7": -1000000}
    pts, _ = load(write(tmp_path, {"timelineObjects": [{"activitySegment": {
        "startLocation": loc(515000000), "endLocation": loc(516000000),
        "duration": {"startTimestamp": T % 0, "endTimestamp": T % 50},
        "waypointPath": {"waypoints": [{"latE7": 515500000, "lngE7": -1000000}]}}}]}))
    assert [p.lat for p in pts] == [51.5, 51.55, 51.6]


def test_errors(tmp_path):
    with pytest.raises(TimelineError):
        load(write(tmp_path, {"other": 1}))
    with pytest.raises(TimelineError):
        load(tmp_path / "missing.json")


def test_select_is_half_open(tmp_path):
    pts, _ = load(write(tmp_path, {"locations": [
        {"latitudeE7": 515000000, "longitudeE7": -1000000, "timestamp": f"2024-01-0{d}T00:00:00Z"}
        for d in (1, 2, 3)]}))
    got = select(pts, datetime(2024, 1, 2), datetime(2024, 1, 3))
    assert [p.time.day for p in got] == [2]
