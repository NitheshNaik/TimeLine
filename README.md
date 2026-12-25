# Timeline Video

Turn your Google Maps Timeline into a video: a glowing dot retraces everywhere you
went on a dark or light map, leaving a trail that fades behind it.

It runs on your own computer, with no account and no API key. Your location file is never
uploaded; only map images are downloaded.

![The studio, with a map preview, a chart of days and the video options](docs/images/studio.png)

*Every screenshot here uses made-up trips, not real location data.*

## What it does

Google lets you export your location history as a JSON file. Timeline Video reads that
file, cleans up the GPS errors, draws the map, and renders an MP4 you can keep or share.

- **See your data first:** how many days the file holds, and how far you went each day.
- **Choose your days:** drag across the chart, pick dates, or jump to your longest day.
- **Four views:** close-up streets, towns, region, or the whole route on a still map.
- **Set the length:** a comfortable speed, or an exact length such as 3 minutes.
- **Style it:** dark or light map, trail colour, fade time, place names and date.
- **Pick the quality:** 720p to 4K, wide, tall or square, 30 or 60 fps.
- **Know before you render:** a live preview, the estimated render time and file size,
  and a warning when the map would move too fast to read.

## What you can use it for

- A year-in-review video of everywhere you went
- A recap of a holiday, road trip or cycle tour
- Tall 9:16 clips for social media
- Travel footage for a vlog or presentation
- A visual record of your own travel history

## Screenshots

| Rendering, with time left | Finished video, ready to play or download |
|---|---|
| ![A render in progress in the Streets view](docs/images/rendering.png) | ![The finished video in the player](docs/images/ready.png) |

| Light theme, with a range of days selected | Small screens |
|---|---|
| ![The studio in the light theme](docs/images/studio-light.png) | <img src="docs/images/phone.png" alt="The app in a narrow window" width="260"> |

## Get started

You need Python 3.11 or newer. Developed and tested on Windows 11 with Python 3.14.

### 1. Export your Timeline

- **Android:** Settings > Location > Location services > Timeline > Export Timeline data
- **iPhone:** Google Maps > your picture > Settings > Personal content > Export Timeline data

Menu names can differ between versions. Copy the JSON file to your computer.

### 2. Get the app

```sh
git clone https://github.com/NitheshNaik/TimeLine.git
cd TimeLine
```

### 3. Start it

On Windows, double-click **`start-app.bat`**. The first start sets everything up, which
takes a few minutes. Or do it by hand:

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m timeline_video.webui
```

On macOS or Linux, use `.venv/bin/python` instead. These systems have not been tested.

Your browser opens the app. Choose your file, set the options and press **Render my
video**. Videos are saved in `output/`. Keep the window that started the app open.

![The first screen, where you choose your file](docs/images/upload.png)

## Tech stack

| Part | Built with |
|---|---|
| Interface | Plain HTML, CSS and JavaScript, with no framework or build step |
| Server | Python's built-in `http.server`, reachable only from your computer |
| Route processing | NumPy |
| Road matching | SciPy (shortest paths and nearest-point search) |
| Map | [OpenFreeMap](https://openfreemap.org) vector tiles, decoded with `mapbox-vector-tile` |
| Drawing | OpenCV and Pillow |
| Video | ffmpeg (H.264), bundled through `imageio-ffmpeg` |
| Tests | pytest |

## Architecture

```mermaid
flowchart TD
    A["Timeline JSON"] --> B["parse.py<br>read any export format"]
    B --> C["route.py<br>remove GPS errors"]
    C --> D["journey.py<br>plan the trips and the camera"]
    M[("OpenFreeMap tiles<br>cached on disk")] --> E["tiles.py, vector.py<br>draw the map"]
    M --> R["roads.py<br>match the trail to streets"]
    R --> D
    D --> F["render.py<br>dot, trail and frames"]
    E --> F
    F --> G["ffmpeg"]
    G --> H["MP4"]

    U["Browser<br>web/"] <--> W["webui.py<br>local server"]
    W -->|one separate process per video| J["jobs.py<br>options, estimate, preview"]
    J --> D
```

How a video is made:

1. **Read.** Android and iPhone exports, and the older Google Takeout formats, all
   become one list of timed points.
2. **Clean.** Impossible jumps, false positions from distant phone masts, and jitter
   while standing still are removed.
3. **Match.** In the Streets view, the trail is fitted to real roads and railways with
   the Viterbi algorithm, using the downloaded map data.
4. **Plan.** The camera path is smoothed but always keeps the dot near the centre. Trips
   that start close together are joined by a glide, and distant ones by a dissolve.
5. **Render.** Up to four processes draw separate parts of the video, and ffmpeg joins them.

| File | Purpose |
|---|---|
| `timeline_video/webui.py`, `web/` | Local server and the interface |
| `timeline_video/jobs.py` | Options, time estimates, previews and render jobs |
| `timeline_video/parse.py` | Reads the export formats |
| `timeline_video/route.py` | Cleans and paces the route |
| `timeline_video/roads.py` | Matches the trail to streets on your computer |
| `timeline_video/journey.py` | The camera that follows the dot |
| `timeline_video/render.py` | Draws frames and encodes the video |
| `timeline_video/tiles.py`, `vector.py` | Downloads, caches and draws the map |
| `timeline_video/snap.py` | Optional road matching through an OSRM server |
| `timeline_video/__main__.py` | Command line |

## Privacy

Location history is sensitive, so the app is built around keeping it on your computer.

- The app keeps your file in memory and never saves a copy. Coordinates are never logged.
- The server accepts connections only from your computer and refuses other websites.
- Git ignores JSON files, videos and the map cache, so they are not committed by accident.
- Map tiles come from OpenFreeMap, which can see **which areas** you view, but not your
  file or route.
- The command-line option `--snap` is the exception: it sends your **exact route** to a
  public OSRM server. It is off by default and not part of the app. Use `--osrm-url` to
  point it at your own server.

A finished video shows where you live and work. Think about that before sharing one.

## Command line

Put your export in the project folder, then:

```powershell
# What does the file contain?
.venv\Scripts\python -m timeline_video --summary

# One day
.venv\Scripts\python -m timeline_video --date 2024-01-31

# Close-up, following the streets
.venv\Scripts\python -m timeline_video --from 2024-01-31 --to 2024-02-02 --camera street

# A single frame at 10 seconds, to try settings quickly
.venv\Scripts\python -m timeline_video --date 2024-01-31 --preview 10
```

| Option | Default | Meaning |
|---|---|---|
| `--duration` / `--speed` | automatic | Seconds of movement, or route km per video second |
| `--camera` | `follow` | `street`: close-up; `fit`: the whole route |
| `--repeats` | off | With `street`, also show roads travelled on earlier days |
| `--zoom` | automatic | Map zoom, 1 to 18 |
| `--trail` | 3 | Seconds until the trail has faded |
| `--pace` | `distance` | Constant speed, or `time` for real speeds with stops shortened |
| `--size` | `1080p` | `720p`, `1080p`, `1440p`, `4k`, `vertical`, `square` or WxH |
| `--fps` | 30 (street: 60) | 24, 25, 30, 50 or 60 |
| `--style` | `dark` | Or `light` |
| `--no-labels`, `--no-clock` | | Hide place names, or the date and time |
| `--offline` | off | Use only map tiles already downloaded |

Run it with `--help` for the rest.

## Good to know

- Google often records a point only every few minutes. The Streets view fills the gaps
  with the most likely roads, which may not be the ones you took. Wider views join points
  with smooth curves, which can cut across roads.
- A long period in a short video moves fast. For readable place names, use a wider view,
  fewer days or a longer video.
- Rendering is slower when a laptop is on battery.

## Tests

```powershell
.venv\Scripts\python -m pytest
```

The tests use made-up routes and need no internet connection.

## Credits

Map data: OpenFreeMap © OpenMapTiles Data from OpenStreetMap. The credit is stored in each
video's metadata. **If you publish a video, the map must be credited:** turn on *Map credit
on the video*, or put this line in the description.

Fonts: Instrument Sans and Spline Sans Mono, under the SIL Open Font License (see
`timeline_video/web/fonts/`).

This project is not affiliated with Google.
