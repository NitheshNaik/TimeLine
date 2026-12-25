"""Command line: python -m timeline_video --date 2024-01-31"""
import argparse
import hashlib
import math
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import cv2

from .journey import JourneyRenderer
from .parse import TimelineError, load, select
from .render import Renderer, Settings
from .route import build_route, clean, distance_m, mercator
from .snap import PUBLIC_OSRM, snap_legs
from .tiles import TileStore
from .vector import CREDIT, STYLES, VectorStore


def _when(text):
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError("use YYYY-MM-DD or YYYY-MM-DDTHH:MM") from None


def _size(text):
    named = {"720p": (1280, 720), "1080p": (1920, 1080), "1440p": (2560, 1440),
             "4k": (3840, 2160), "vertical": (1080, 1920), "square": (1080, 1080)}
    if text.lower() in named:
        return named[text.lower()]
    m = re.fullmatch(r"(\d+)x(\d+)", text.lower())
    if not m or not all(128 <= int(v) <= 7680 and int(v) % 2 == 0 for v in m.groups()):
        raise argparse.ArgumentTypeError(f"use {', '.join(named)} or WxH with even numbers")
    return int(m[1]), int(m[2])


def _color(text):
    if not re.fullmatch(r"#?[0-9a-fA-F]{6}", text):
        raise argparse.ArgumentTypeError("use a hex colour such as ff232d")
    r, g, b = bytes.fromhex(text.lstrip("#"))
    return b, g, r


def _positive(text):
    try:
        v = float(text)
    except ValueError:
        v = 0
    if not (0 < v < 1e6):
        raise argparse.ArgumentTypeError("must be a positive number")
    return v


def build_parser():
    p = argparse.ArgumentParser(prog="timeline_video", description=__doc__)
    p.add_argument("--input", type=Path, help="export file (default: the only .json here)")
    p.add_argument("-o", "--output", type=Path)
    p.add_argument("--summary", action="store_true", help="show what the file contains and exit")
    p.add_argument("--preview", type=_positive, metavar="SEC",
                   help="write one PNG frame at this video time instead of a video")

    g = p.add_argument_group("which trip")
    g.add_argument("--date", type=_when, help="one local day, YYYY-MM-DD")
    g.add_argument("--from", dest="start", type=_when, help="local start, YYYY-MM-DD[THH:MM]")
    g.add_argument("--to", dest="end", type=_when,
                   help="local end; a bare date includes that whole day")
    g.add_argument("--tz", help="time zone such as Asia/Kolkata (default: the file's offset)")

    g = p.add_argument_group("motion")
    m = g.add_mutually_exclusive_group()
    m.add_argument("--duration", type=_positive, help="seconds of movement (default: automatic)")
    m.add_argument("--speed", type=_positive, help="route kilometres per second of video")
    g.add_argument("--pace", choices=["distance", "time"], default="distance",
                   help="constant speed, or follow real speeds with stops shortened")
    g.add_argument("--trail", type=_positive, default=3.0, help="seconds until the trail fades")
    g.add_argument("--snap", action="store_true",
                   help="follow real roads; SENDS YOUR EXACT ROUTE to the OSRM server")
    g.add_argument("--osrm-url", default=PUBLIC_OSRM, help="your own OSRM server for --snap")

    g = p.add_argument_group("picture")
    g.add_argument("--size", type=_size, default=(1920, 1080),
                   help="720p, 1080p, 1440p, 4k, vertical, square or WxH")
    g.add_argument("--fps", type=int, choices=[24, 25, 30, 50, 60],
                   help="default: 60 for --camera street, otherwise 30")
    g.add_argument("--camera", choices=["street", "follow", "fit"], default="follow",
                   help="street: close-up, matched to streets on this PC; follow: zoom chosen "
                        "to suit the route; fit: the whole route")
    g.add_argument("--repeats", action="store_true",
                   help="with --camera street, also show roads already travelled on earlier days")
    g.add_argument("--zoom", type=_positive, help="map zoom 1-18 (default: automatic)")
    g.add_argument("--color", type=_color, default=(45, 35, 255), help="hex, default ff232d")
    g.add_argument("--no-clock", action="store_true", help="hide the date and time")
    g.add_argument("--crf", type=int, choices=range(0, 52), metavar="0-51", default=18,
                   help="lower means better quality and a bigger file")

    g = p.add_argument_group("map")
    g.add_argument("--style", choices=list(STYLES), default="dark")
    g.add_argument("--no-labels", action="store_true", help="hide place names")
    g.add_argument("--tile-url", help="use raster tiles from this {z}/{x}/{y} URL instead")
    g.add_argument("--show-credit", action="store_true", help="draw the map credit on the video")
    g.add_argument("--credit", help="attribution text for --tile-url")
    g.add_argument("--offline", action="store_true", help="use cached tiles only")
    g.add_argument("--max-tiles", type=int, choices=range(20, 3001), metavar="20-3000", default=1500)
    g.add_argument("--cache", type=Path, default=Path("cache"))
    return p


def _find_input(path):
    if path:
        return path
    found = sorted(Path.cwd().glob("*.json"))
    if len(found) != 1:
        raise TimelineError(f"Found {len(found)} .json files here; choose one with --input.")
    return found[0]


def _summary(points, info, tz):
    days = defaultdict(list)
    for p in clean(points):
        days[(p.time.astimezone(tz) if tz else p.time).date()].append(p)
    km = {}
    for d, ps in days.items():
        xy = mercator([p.lat for p in ps], [p.lon for p in ps])
        km[d] = float(distance_m(xy[:-1], xy[1:]).sum()) / 1000
    print(f"Format:   {info['format']}")
    print(f"Points:   {info['points']} ({info['skipped']} unreadable skipped)")
    print(f"Dates:    {points[0].time.date()} to {points[-1].time.date()}, {len(days)} days")
    print("Travel:   " + ", ".join(f"{k} {v}" for k, v in info["modes"].most_common()))
    print("Longest days:")
    for d in sorted(km, key=km.get, reverse=True)[:10]:
        print(f"  {d}  {km[d]:6.0f} km  {len(days[d])} points")


def run(args):
    try:
        tz = ZoneInfo(args.tz) if args.tz else None
    except (ZoneInfoNotFoundError, ValueError):
        raise TimelineError(f"Unknown time zone: {args.tz}") from None
    if args.date and (args.start or args.end):
        raise TimelineError("Use either --date or --from/--to, not both.")
    if args.tile_url and not all(k in args.tile_url for k in ("{z}", "{x}", "{y}")):
        raise TimelineError("--tile-url must contain {z}, {x} and {y}.")

    points, info = load(_find_input(args.input))
    if not points:
        raise TimelineError("No usable location points in this file.")
    if args.summary:
        return _summary(points, info, tz)

    start, end = args.start, args.end
    if args.date:
        start = args.date.replace(hour=0, minute=0)
        end = start + timedelta(days=1)
    elif end and end.time() == datetime.min.time():
        end += timedelta(days=1)
    chosen = clean(select(points, start, end, tz))
    if len(chosen) < 2:
        raise TimelineError("No movement in that date range. Try --summary to see busy days.")

    street = args.camera == "street"
    args.fps = args.fps or (60 if street else 30)
    if street and (args.tile_url or args.snap or args.speed or args.pace != "distance"):
        raise TimelineError("--camera street does not work with --tile-url, --snap, --speed or --pace.")
    legs = snap_legs(chosen, args.cache, args.osrm_url) if args.snap else None
    route = build_route(chosen, legs, args.pace)
    km = route.length_m / 1000
    duration = args.duration or (km / args.speed if args.speed else min(15 + 2 * math.sqrt(km), 180))
    if street:
        duration = args.duration
    print(f"Route: {km:.1f} km from {len(chosen)} points"
          + (f", {duration:.0f} s of movement." if duration else "."))

    credit = (args.credit or "") if args.tile_url else CREDIT
    settings = Settings(*args.size, fps=args.fps, duration=duration, trail=args.trail,
                        camera=args.camera, zoom=min(args.zoom, 18) if args.zoom else None,
                        color=args.color, clock=not args.no_clock, credit=credit, show_credit=args.show_credit, crf=args.crf,
                        max_tiles=args.max_tiles)
    if args.tile_url:
        name = "custom-" + hashlib.sha256(args.tile_url.encode()).hexdigest()[:12]
        store = TileStore(args.tile_url, args.cache, name, args.offline)
    else:
        store = VectorStore(args.cache, args.style, not args.no_labels, args.offline,
                            source_zoom=13 if street else 14)
    zone = tz or chosen[0].time.tzinfo
    if street:
        renderer = JourneyRenderer(chosen, store, settings, zone, args.repeats)
        print(f"Video length: {renderer.frames / args.fps / 60:.1f} minutes.")
    else:
        renderer = Renderer(route, store, settings, zone)

    first, last = chosen[0].time.date(), chosen[-1].time.date()
    stem = f"timeline_{first}" + (f"_to_{last}" if last != first else "")
    if args.preview:
        i = min(int(args.preview * args.fps), renderer.frames - 1)
        out = args.output or Path("output") / f"{stem}_preview.png"
        renderer.load_map(renderer.frame_tiles(i))
        out.parent.mkdir(parents=True, exist_ok=True)
        ok, png = cv2.imencode(".png", renderer.frame(i))
        out.write_bytes(png.tobytes())
    else:
        out = args.output or Path("output") / f"{stem}.mp4"
        if out.suffix.lower() != ".mp4":
            raise TimelineError("--output must end in .mp4")
        renderer.load_map()
        print(f"Rendering {renderer.frames} frames at {args.size[0]}x{args.size[1]}, "
              f"zoom {renderer.zoom:.1f}.")
        renderer.encode(out)
    if credit and not args.show_credit:
        print(f"If you share this, credit the map in the description: {credit}")
    print(f"Saved {out} ({out.stat().st_size / 1e6:.1f} MB)")


def main():
    args = build_parser().parse_args()
    try:
        run(args)
    except (TimelineError, RuntimeError) as e:
        sys.exit(f"Error: {e}")
    except KeyboardInterrupt:
        sys.exit("Cancelled.")


if __name__ == "__main__":
    main()
