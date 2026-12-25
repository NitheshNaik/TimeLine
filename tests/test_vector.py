import mapbox_vector_tile
import numpy as np

from timeline_video.vector import STYLES, VectorStore


def store_with_tile(tmp_path):
    road = {"geometry": "LINESTRING(0 1024, 4096 1024)", "properties": {"class": "motorway"}}
    town = {"geometry": "POINT(2048 2048)", "properties": {"class": "town", "name": "Testville"}}
    content = mapbox_vector_tile.encode(
        [{"name": "transportation", "features": [road]}, {"name": "place", "features": [town]}],
        default_options={"y_coord_down": True})
    s = VectorStore(tmp_path, offline=True)
    f = s._path(14, 100, 200)
    f.parent.mkdir(parents=True)
    f.write_bytes(content)
    return s


def test_draws_road_in_place(tmp_path):
    img = store_with_tile(tmp_path).get(14, 100, 200)
    assert tuple(img[128, 256]) == STYLES["dark"]["roads"]["motorway"]
    assert tuple(img[400, 256]) == STYLES["dark"]["land"]


def test_zooms_past_source_detail(tmp_path):
    s = store_with_tile(tmp_path)
    assert s.source(16, 401, 802) == (14, 100, 200)
    # The road sits at y=0.25 of the parent: the middle of the top row at zoom 15.
    img = s.get(15, 201, 400)
    assert tuple(img[256, 256]) == STYLES["dark"]["roads"]["motorway"]
    assert not s.missing


def test_labels_are_placed_once(tmp_path):
    s = store_with_tile(tmp_path)
    (x, y, mask, _, _), = s.labels([(14, 100, 200), (15, 200, 400)][:1], 1.0)
    assert abs(x + mask.shape[1] / 2 - 100.5 * 512) < 1
    assert mask.max() == 1


def test_corrupt_data_is_rejected(tmp_path):
    assert not VectorStore(tmp_path)._usable(b"<html>error</html>")


def test_no_data_gives_blank_map(tmp_path):
    assert np.all(VectorStore(tmp_path, offline=True).get(5, 1, 1) == STYLES["dark"]["land"])
