"""End to end on a synthetic route, with no network."""
import subprocess
from datetime import datetime, timedelta, timezone

import cv2
import imageio_ffmpeg
import numpy as np

from timeline_video.parse import Point
from timeline_video.render import SUBSTEPS, Renderer, Settings
from timeline_video.route import build_route
from timeline_video.tiles import BLANK, TILE, TileStore

T0 = datetime(2024, 1, 1, tzinfo=timezone.utc)
ROUTE = build_route([Point(T0 + timedelta(minutes=5 * i), 51.5 + 0.004 * i, 0.01 * (i % 2))
                     for i in range(6)])


def renderer(tmp_path, **kw):
    store = TileStore("http://unused/{z}/{x}/{y}", tmp_path, "t", offline=True)
    s = Settings(width=320, height=240, duration=2, trail=1, clock=False, **kw)
    return Renderer(ROUTE, store, s, timezone.utc, log=lambda *_: None)


def redness(img):
    return img[..., 2].astype(int) - img[..., 1]


def test_dot_is_visible_and_trail_fades(tmp_path):
    r = renderer(tmp_path, camera="fit")
    i = 45
    red = redness(r.frame(i))
    def at(sample):
        x, y = (r.samples[sample] - r.centers[i]) * r.backdrop.scale + (160, 120)
        return red[int(round(y)), int(round(x))]
    recent, older, gone = (at((i - k) * SUBSTEPS) for k in (8, 22, 40))
    assert recent > older > 5 and gone < 5
    assert (redness(r.frame(r.frames - 1)) > 100).sum() < 200  # only the dot remains


def test_follow_camera_keeps_dot_in_frame(tmp_path):
    r = renderer(tmp_path)
    off = (r.samples[::SUBSTEPS] - r.centers) * r.backdrop.scale
    assert np.abs(off).max() < 100


def test_missing_tile_uses_parent(tmp_path):
    store = TileStore("http://unused/{z}/{x}/{y}", tmp_path, "t", offline=True)
    assert tuple(store.get(5, 9, 9)[0, 0]) == BLANK
    parent = np.zeros((TILE, TILE, 3), np.uint8)
    parent[TILE // 2:, TILE // 2:] = 200
    f = store._path(4, 4, 4)
    f.parent.mkdir(parents=True)
    f.write_bytes(cv2.imencode(".png", parent)[1].tobytes())
    store.memory.clear()
    assert store.get(5, 9, 9).min() == 200


def test_offline_server_gives_up(tmp_path):
    store = TileStore("http://127.0.0.1:9/{z}/{x}/{y}", tmp_path, "t")
    logs = []
    store.prefetch([(10, x, 5) for x in range(30)], logs.append)
    assert "30 tiles unavailable" in logs[-1]


def test_encode(tmp_path):
    out = tmp_path / "v.mp4"
    r = renderer(tmp_path)
    r.encode(out)
    info = subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-i", str(out), "-f", "null", "-"],
                          capture_output=True, text=True).stderr
    assert "h264" in info and "320x240" in info and "30 fps" in info
    assert [f.name for f in tmp_path.iterdir()] == ["v.mp4"]  # no leftovers
