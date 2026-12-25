from datetime import datetime, timedelta, timezone

import numpy as np

from timeline_video.parse import Point
from timeline_video.route import build_route, clean, distance_m, ease_progress, mercator

T0 = datetime(2024, 1, 1, tzinfo=timezone.utc)


def pts(*rows):
    return [Point(T0 + timedelta(minutes=m), lat, lon) for m, lat, lon in rows]


def test_distance_is_ground_distance():
    a, b = mercator([51.5, 51.51], [0, 0])
    assert abs(distance_m(a, b) - 1113) < 5


def test_clean_drops_spike_and_jitter():
    got = clean(pts((0, 51.5, 0), (1, 51.50001, 0), (2, 53, 0), (3, 51.51, 0), (9, 51.52, 0)))
    assert [p.lat for p in got] == [51.5, 51.51, 51.52]


def test_clean_drops_cell_tower_flipping():
    home, tower = (51.5, 0), (51.5, 0.1)
    got = clean(pts((0, *home), (4, *tower), (8, *home), (12, *tower), (16, *home), (30, 51.51, 0)))
    assert [(p.lat, p.lon) for p in got] == [home, (51.51, 0)]


def test_clean_drops_a_phantom_place_but_keeps_real_repeat_visits():
    tower = (51.6, 0.0)
    ride = [(51.5 + 0.004 * i, 0.03) for i in range(6)]
    fake = clean(pts((0, *ride[0]), (20, *ride[1]), (26, *tower), (70, *ride[2]), (90, *tower),
                     (110, *ride[3]), (130, *ride[4])))
    assert tower not in [(p.lat, p.lon) for p in fake] and len(fake) == 5
    stay = (51.6, 0.0)
    real = clean(pts((0, *ride[0]), (30, *stay), (60, 51.601, 0), (90, *ride[1]), (120, *stay),
                     (150, 51.601, 0), (180, *ride[2])))
    assert stay in [(p.lat, p.lon) for p in real]


def test_clean_keeps_a_real_flight():
    assert len(clean(pts((0, 51.5, 0), (60, 48.8, 2.3), (120, 45, 4)))) == 3


def test_route_passes_through_points_at_even_speed():
    p = pts((0, 51.5, 0), (5, 51.52, 0.01), (50, 51.53, 0.05), (55, 51.5, 0.06))
    r = build_route(p)
    for want in mercator([q.lat for q in p], [q.lon for q in p]):
        assert distance_m(r.xy, want).min() < 0.01
    xy = r.at(np.linspace(0, 1, 500))
    step = distance_m(xy[:-1], xy[1:])
    assert step.max() / np.median(step) < 1.02
    assert r.clock_at(0) == p[0].time.timestamp() and r.clock_at(1) == p[-1].time.timestamp()


def test_time_pace_does_not_freeze_on_long_stops():
    p = pts((0, 51.5, 0), (600, 51.51, 0), (605, 51.52, 0))
    r = build_route(p, pace="time")
    assert np.all(np.diff(r.progress) > 0) and r.progress[16] < 0.75


def test_supplied_leg_replaces_spline():
    p = pts((0, 51.5, 0), (5, 51.52, 0))
    leg = mercator([51.5, 51.51, 51.52], [0, 0.02, 0])
    assert distance_m(build_route(p, {0: leg}).xy, leg[1]).min() < 0.01


def test_ease():
    e = ease_progress(300)
    assert e[0] == 0 and e[-1] == 1 and np.all(np.diff(e) >= 0)
