from datetime import datetime, timedelta, timezone

import numpy as np
import pytest

from timeline_video.journey import JourneyRenderer, split_clips
from timeline_video.parse import Point
from timeline_video.roads import cut_spurs, match
from timeline_video.route import distance_m, mercator

T0 = datetime(2024, 1, 1, tzinfo=timezone.utc)


def drive(day, *coords):
    return [Point(T0 + timedelta(days=day, minutes=5 * i), *c) for i, c in enumerate(coords)]


def test_repeat_days_are_cut_and_new_roads_kept():
    commute = [(51.5, 0.01 * i) for i in range(8)]
    detour = [(51.5 + 0.02 * i, 0.07) for i in range(5)]
    pts = drive(0, *commute) + drive(1, *commute[::-1]) + drive(2, *commute) + drive(3, *detour)
    clips = split_clips(pts)
    assert len(clips) == 2
    assert {p.time.day for p in clips[0]} == {1}
    assert clips[1][-1].time.day == 4
    assert split_clips(pts, keep_repeats=True) == [pts]


def test_match_follows_the_street_corner():
    # An L-shaped street, split in two lines meeting at the corner, plus a stub elsewhere.
    a = mercator([51.5, 51.51], [0, 0])
    b = mercator([51.51, 51.51], [0, 0.02])
    legs = match(drive(0, (51.502, 0.0004), (51.5102, 0.015)), [("minor", a), ("minor", b)])
    assert distance_m(legs[0], mercator(51.51, 0)).min() < 2


def test_match_bridges_tile_borders_and_rejects_far_points():
    a, b = mercator([51.5, 51.505], [0, 0]), mercator([51.5051, 51.51], [0, 0])
    assert 0 in match(drive(0, (51.501, 0), (51.509, 0)), [("minor", a), ("minor", b)])
    assert match(drive(0, (51.501, 0.1), (51.509, 0.1)), [("minor", a)]) == {}


def test_cut_spurs():
    lat = [51.5, 51.501, 51.502, 51.502, 51.502, 51.503]
    lon = [0, 0, 0, 0.001, 0, 0]
    xy, clock = cut_spurs(mercator(lat, lon), np.arange(6.0))
    assert clock.tolist() == [0, 1, 2, 5]


def test_bad_fix_is_passed_over():
    street = mercator([51.5, 51.52], [0, 0])
    legs = match(drive(0, (51.501, 0), (51.505, 0.02), (51.51, 0)), [("minor", street)])
    assert sorted(legs) == [0, 1]
    assert max(distance_m(p, mercator(p_lat, 0)) for p, p_lat in
               zip(legs[0][-1:], [51.51])) < 60


def test_no_line_is_drawn_across_missing_data():
    a = drive(0, (51.5, 0), (51.5, 0.03), (51.5, 0.06))
    b = drive(9, (53.0, 0), (53.0, 0.03), (53.0, 0.06))
    assert split_clips(a + b) == [a, b]


def test_joins_have_no_black_and_the_camera_never_jumps(tmp_path, monkeypatch):
    from timeline_video import journey
    from timeline_video.render import Settings
    from timeline_video.vector import VectorStore
    near = drive(0, (51.5, 0), (51.5, 0.03)), drive(1, (51.505, 0.032), (51.52, 0.032))
    far = drive(2, (52.5, 0), (52.5, 0.03))
    monkeypatch.setattr(journey, "split_clips", lambda *_: [*near, far])
    store = VectorStore(tmp_path, offline=True)
    monkeypatch.setattr(store, "prefetch", lambda *_: None)
    monkeypatch.setattr(JourneyRenderer, "_plan", lambda self: (
        setattr(self, "street", 13.0),
        self._schedule([journey.Clip(p, {}, 13.0, self.unit) for p in [*near, far]])))
    r = JourneyRenderer([], store, Settings(width=320, height=240, fps=30, duration=None, trail=1),
                        timezone.utc)
    r.load_map()
    assert r.joins == (1, 1)
    step = np.linalg.norm(np.diff(r.centers, axis=0), axis=1) * r.scales[1:]
    assert (step > 12).sum() == 1  # only where the dissolve hides it
    blends = [k for k, (_, b, _) in enumerate(r.out) if b >= 0]
    for k in blends[::5]:
        assert r.frame(k).mean() > 0.9 * np.mean(store.blank)


@pytest.mark.parametrize("length", [None, 6])
def test_dot_stays_centred_even_in_a_fast_video(tmp_path, length):
    from timeline_video.render import Settings
    from timeline_video.vector import VectorStore
    trip = drive(0, *[(51.5 + 0.2 * (i % 2), 0.4 * i) for i in range(12)])  # sharp turns, 400 km
    s = Settings(width=1920, height=1080, fps=30, zoom=10.0, duration=None, length=length)
    r = JourneyRenderer(trip, VectorStore(tmp_path, offline=True), s, timezone.utc, True,
                        lambda *_: None, draft=True)
    off = np.linalg.norm((r.samples[r.last_sample] - r.centers) * r.scales[:, None], axis=1)
    assert off[r.light > 0].max() <= 160  # of 1080
    assert off[-1] < 5                    # and it settles in the middle at the end
