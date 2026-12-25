# Timeline video

Turns a Google Maps Timeline export into an MP4: a glowing red dot travels your
route and leaves a light trail that fades behind it.

## Setup

    python -m venv .venv
    .venv\Scripts\python -m pip install -r requirements.txt

ffmpeg is included through `imageio-ffmpeg`. No API key is needed. Put your
exported `.json` in this folder; git ignores it.

## Use the app

Double-click `start-app.bat`, or run:

    .venv\Scripts\python -m timeline_video.webui

Your browser opens the app. Choose your JSON file to see how many days it holds, pick
the days and options, check the preview and the estimated render time, then press
**Render my video**. It runs on your computer only: the file is kept in memory, not
saved, and other websites cannot reach it. Keep the window that started it open.

The app's fonts, Instrument Sans and Spline Sans Mono, are included under the SIL Open Font
License (see `timeline_video/web/fonts/`).

## Use the command line

    .venv\Scripts\python -m timeline_video --summary
    .venv\Scripts\python -m timeline_video --date 2024-01-31
    .venv\Scripts\python -m timeline_video --from 2024-01-31T08:00 --to 2024-02-02
    .venv\Scripts\python -m timeline_video --date 2024-01-31 --preview 10
    .venv\Scripts\python -m timeline_video --camera fit --fps 60 --duration 120

Without a date filter, the whole file is rendered, as in the last example.

### Street-level view

    .venv\Scripts\python -m timeline_video --camera street

The camera follows the dot close enough to see streets and area names, and pulls
back a little on fast roads and trains. The trail is matched to real streets,
railways and metro lines on your own computer. Each road is shown the first time
you travel it; journeys over roads from earlier days are cut (`--repeats` keeps
them). `--zoom 15` goes closer, and `--duration` sets the total length.

To fit every day of a long period into a short video, use a wider view:

    .venv\Scripts\python -m timeline_video --camera street --repeats --zoom 9 --duration 287

Below zoom 11 the trail is not matched to streets, which are too small to see.

Videos are saved in `output/`. `--preview 10` writes the frame at 10 seconds as a
PNG, which is a quick way to try settings.

| Option | Default | Meaning |
|---|---|---|
| `--duration` / `--speed` | automatic | seconds of movement, or route km per video second |
| `--trail` | 3 | seconds until the trail has faded |
| `--pace` | distance | `distance`: constant speed; `time`: real speeds, stops shortened |
| `--camera` | follow | `street`: close-up; `fit`: the whole route |
| `--zoom` | automatic | map zoom, 1-18 |
| `--size` | 1080p | 720p, 1080p, 1440p, 4k, vertical, square or WxH |
| `--fps` | 30 (street: 60) | 24, 25, 30, 50 or 60 |
| `--style` | dark | or `light` |
| `--no-labels`, `--no-clock` | | hide place names, or the date and time |
| `--snap` | off | follow real roads (see Privacy) |

Run with `--help` for the rest.

## Privacy

- The export, cache and videos are ignored by git, and coordinates are never logged.
- Map tiles come from OpenFreeMap, so it can see which areas you render. Tiles are
  cached; `--offline` uses only the cache.
- `--snap` sends your **exact route points** to a public OSRM server. Use
  `--osrm-url` with your own server to avoid that.

## Limits

Google often records a point only every few minutes. `--camera street` and `--snap`
fill the gaps with the most likely roads, which may not be the ones you took. Other
views join the points with smooth curves, which may cut across roads.

The map credit is not drawn on the video; it is stored in the file's metadata. If you
publish a video, the map data's licence requires credit, so put it in the description
or use `--show-credit`:

> OpenFreeMap © OpenMapTiles Data from OpenStreetMap

## Layout

`parse.py` reads exports, `route.py` cleans and paces them, `snap.py` follows roads,
`roads.py` matches streets locally, `journey.py` is the street-level camera,
`webui.py`, `jobs.py` and `web/` are the app, `tiles.py` and `vector.py` draw the map, `render.py` draws and encodes the video.
Test with `python -m pytest`.
