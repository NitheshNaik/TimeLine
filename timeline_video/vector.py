"""Draw map tiles from OpenFreeMap vector data (free, no API key)."""
import cv2
import mapbox_vector_tile
import numpy as np
import requests
from mapbox_vector_tile.Mapbox import vector_tile_pb2
from PIL import Image, ImageDraw, ImageFont

from .tiles import TILE, TileStore

TILEJSON = "https://tiles.openfreemap.org/planet"
CREDIT = "OpenFreeMap © OpenMapTiles Data from OpenStreetMap"
MAX_SOURCE_ZOOM = 14
LAYERS = {"landcover", "park", "water", "waterway", "boundary", "transportation", "place"}

# Colours are BGR.
STYLES = {
    "dark": {
        "land": (22, 18, 16), "green": (26, 25, 18), "water": (48, 34, 22),
        "boundary": (74, 66, 62), "rail": (52, 46, 44), "text": (176, 168, 162),
        "roads": {"motorway": (104, 92, 84), "trunk": (98, 86, 78), "primary": (84, 74, 67),
                  "secondary": (70, 61, 56), "tertiary": (58, 51, 46), "minor": (45, 39, 36),
                  "service": (36, 31, 28), "path": (34, 29, 26)},
    },
    "light": {
        "land": (238, 241, 243), "green": (217, 232, 222), "water": (226, 211, 196),
        "boundary": (180, 172, 172), "rail": (200, 200, 200), "text": (84, 78, 74),
        "roads": {"motorway": (150, 190, 226), "trunk": (170, 204, 234), "primary": (255, 255, 255),
                  "secondary": (255, 255, 255), "tertiary": (255, 255, 255),
                  "minor": (252, 252, 252), "service": (248, 249, 250), "path": (226, 230, 232)},
    },
}
# Least important first, so major roads are drawn on top. Width is in pixels at zoom 12.
ROADS = [("path", 0.4), ("service", 0.5), ("minor", 0.9), ("tertiary", 1.5),
         ("secondary", 1.9), ("primary", 2.4), ("trunk", 3.0), ("motorway", 3.2)]
PLACES = {"city": (0, 24), "town": (1, 19), "village": (2, 15), "suburb": (2, 16),
          "quarter": (3, 14), "neighbourhood": (4, 13), "hamlet": (4, 13)}
MIN_ZOOM = {"village": 11, "suburb": 12, "quarter": 13, "neighbourhood": 14, "hamlet": 13}


def place_name(p):
    """A name our Latin-only font can draw, or ''."""
    name = p.get("name:en") or p.get("name:latin") or p.get("name") or ""
    return name if name and ord(max(name)) <= 0x24F else ""


def _parse(content):
    """Decode only the layers we draw; the rest (shops, buildings) are most of the work."""
    tile = vector_tile_pb2.tile()
    tile.ParseFromString(content)
    keep = [layer for layer in tile.layers if layer.name in LAYERS]
    small = vector_tile_pb2.tile()
    small.layers.extend(keep)
    return mapbox_vector_tile.decode(small.SerializeToString(),
                                     default_options={"y_coord_down": True})


def _parts(geometry, kind):
    """Coordinate lists for 'LineString'/'Polygon'/'Point' and their Multi versions."""
    if geometry["type"] == kind:
        return [geometry["coordinates"]]
    return geometry["coordinates"] if geometry["type"] == "Multi" + kind else []


class VectorStore(TileStore):
    def __init__(self, cache_dir, style="dark", show_labels=True, offline=False,
                 source_zoom=MAX_SOURCE_ZOOM):
        super().__init__(None, cache_dir, "openfreemap", offline)
        self.style, self.show_labels = STYLES[style], show_labels
        self.blank = self.style["land"]
        self.source_zoom = source_zoom
        self.places = {}   # source tile -> its place names, if already extracted
        self._decoded = {}

    def source(self, z, x, y):
        up = max(z - self.source_zoom, 0)
        return z - up, x >> up, y >> up

    def prefetch(self, keys, log=print):
        if not self.offline and self.url is None:
            try:
                r = requests.get(TILEJSON, timeout=15, headers={"User-Agent": "timeline-video/1.0"})
                r.raise_for_status()
                self.url = r.json()["tiles"][0]
            except (requests.RequestException, ValueError, KeyError, IndexError):
                log("Map server unreachable; using cached tiles only.")
                self.offline = True
        super().prefetch(keys, log)

    def _usable(self, content):
        try:
            _parse(content)
            return True
        except Exception:  # protobuf raises several unrelated types for corrupt data
            return False

    def _data(self, z, x, y):
        """(source key, decoded tile) from the nearest cached ancestor, or None."""
        want = self.source(z, x, y)
        for up in range(min(want[0], 4) + 1):
            key = (want[0] - up, want[1] >> up, want[2] >> up)
            if self._path(*key).exists() or (up and self.url and self.fetch(key)):
                if up:
                    self.missing.add((z, x, y))
                if key not in self._decoded:
                    if len(self._decoded) >= 16:
                        self._decoded.pop(next(iter(self._decoded)))
                    self._decoded[key] = _parse(self._path(*key).read_bytes())
                return key, self._decoded[key]
        self.missing.add((z, x, y))
        return None

    def _load(self, z, x, y):
        img = np.full((TILE, TILE, 3), self.blank, np.uint8)
        found = self._data(z, x, y)
        if found is None:
            return img
        (sz, sx, sy), data = found
        n = 2 ** (z - sz)

        def pixels(coords, extent):  # 1/16 pixel fixed point, as OpenCV expects
            xy = np.asarray(coords, float) / extent * n - (x - sx * n, y - sy * n)
            return np.round(xy * TILE * 16).astype(np.int32)

        def features(layer):
            info = data.get(layer, {"features": [], "extent": 4096})
            return [(f["properties"], f["geometry"], info["extent"]) for f in info["features"]]

        def fill(layer, color, classes=None):
            for props, geom, extent in features(layer):
                if classes is None or props.get("class") in classes:
                    for rings in _parts(geom, "Polygon"):
                        cv2.fillPoly(img, [pixels(r, extent) for r in rings], color, cv2.LINE_AA, 4)

        def lines(items, color, width):
            for _, geom, extent in items:
                for part in _parts(geom, "LineString"):
                    cv2.polylines(img, [pixels(part, extent)], False, color,
                                  max(1, round(width)), cv2.LINE_AA, 4)

        s, grow = self.style, 1.35 ** (z - 12)
        fill("landcover", s["green"], {"wood", "grass"})
        fill("park", s["green"])
        fill("water", s["water"])
        lines(features("waterway"), s["water"], grow)
        lines([f for f in features("boundary") if f[0].get("admin_level", 9) <= 4
               and not f[0].get("maritime")], s["boundary"], 1)
        roads = features("transportation")
        lines([f for f in roads if f[0].get("class") == "rail"], s["rail"], 0.8 * grow)
        for name, width in ROADS:
            lines([f for f in roads if f[0].get("class") == name], s["roads"][name], width * grow)
        return img

    def _places(self, key):
        """[(name, class, rank, mercator x, mercator y)] in a source tile."""
        if key in self.places:
            return self.places[key]
        got = self._data(*key)
        if got is None or "place" not in got[1]:
            return []
        (z, x, y), layer = got[0], got[1]["place"]
        n, extent = 2 ** z, layer["extent"]
        return [(place_name(f["properties"]), f["properties"]["class"], f["properties"].get("rank", 99),
                 (x + px / extent) / n, (y + py / extent) / n)
                for f in layer["features"]
                if f["properties"].get("class") in PLACES and place_name(f["properties"])
                for px, py in _parts(f["geometry"], "Point")]

    def labels(self, keys, scale, detail=None):
        """Place names for the whole video, laid out once so they never flicker."""
        if not self.show_labels:
            return []
        z = next(iter(keys))[0]
        world, found = TILE * 2 ** z, {}
        for key in {self.source(*k) for k in keys}:
            for name, cls, rank, mx, my in self._places(key):
                if (detail or z) < MIN_ZOOM.get(cls, 0):
                    continue
                order, size = PLACES[cls]
                pos = (mx * world, my * world)
                # Neighbouring tiles repeat nearby places; keep one of each.
                found[name, round(pos[0] / 64), round(pos[1] / 64)] = (order, rank, name, pos, size)

        placed, boxes = [], np.empty((0, 4))
        for _, _, name, (cx, cy), size in sorted(found.values()):
            font = ImageFont.load_default(size=max(8, round(size * scale)))
            r, b = font.getbbox(name)[2:]
            pad = 6
            w, h = int(r) + 2 * pad, int(b) + 2 * pad
            x0, y0 = round(cx - w / 2), round(cy - h / 2)
            gap = 14 * scale
            if len(boxes) and np.any((boxes[:, 0] < x0 + w + gap) & (boxes[:, 2] > x0 - gap)
                                     & (boxes[:, 1] < y0 + h + gap) & (boxes[:, 3] > y0 - gap)):
                continue
            boxes = np.vstack([boxes, (x0, y0, x0 + w, y0 + h)])
            image = Image.new("L", (w, h))
            ImageDraw.Draw(image).text((pad, pad), name, font=font, fill=255)
            mask = np.asarray(image).astype(np.float32) / 255
            halo = np.minimum(cv2.GaussianBlur(mask, (0, 0), 1.6) * 2, 0.85)
            placed.append((x0, y0, mask, halo, self.style["text"]))
        return placed
