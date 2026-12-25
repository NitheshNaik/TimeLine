"""Local web interface: python -m timeline_video.webui

It listens on this computer only. The uploaded export is kept in memory, never
saved, and every request is checked so that other websites cannot reach it.
"""
import argparse
import ctypes
import json
import os
import pickle
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import webbrowser
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import jobs
from .parse import TimelineError, read
from .route import clean

WEB = Path(__file__).parent / "web"
PAGES = {"/": ("index.html", "text/html; charset=utf-8"),
         "/app.js": ("app.js", "text/javascript; charset=utf-8"),
         "/app.css": ("app.css", "text/css; charset=utf-8"),
         "/fonts/instrument-sans.woff2": ("fonts/instrument-sans.woff2", "font/woff2"),
         "/fonts/spline-sans-mono.woff2": ("fonts/spline-sans-mono.woff2", "font/woff2")}
MAX_UPLOAD = 600 * 1024 * 1024


class App:
    def __init__(self, output=Path("output"), cache=Path("cache"), offline=False):
        self.output, self.cache, self.offline = Path(output), Path(cache), offline
        self.lock = threading.Lock()          # guards the fields below
        self.planning = threading.Lock()      # one estimate or preview at a time
        self.points, self.info, self.drafts, self.job = None, None, {}, None
        self.latest = {"estimate": 0, "preview": 0}
        self.videos = {}                      # random id -> finished file

    # --- the export -------------------------------------------------------

    def upload(self, body, name):
        try:
            data = json.loads(body.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
            raise TimelineError("This file is not valid JSON. Export your Timeline again.") from None
        raw, info = read(data)
        points = clean(raw)
        if len(points) < 2:
            raise TimelineError("This file has no usable movement in it.")
        km = jobs.daily_km(points)
        with_data = {p.time.date() for p in raw}
        first, last = min(with_data), max(with_data)
        summary = {
            "name": re.sub(r"[^\w .()-]", "", name)[:80] or "Timeline.json",
            "first": first.isoformat(), "last": last.isoformat(),
            "calendar_days": (last - first).days + 1, "data_days": len(with_data),
            "moving_days": len(km), "points": len(raw), "km": round(sum(km.values())),
            "daily": {d.isoformat(): round(v, 1) for d, v in sorted(km.items())},
        }
        with self.lock:
            if self.job and self.job["stage"] not in ("done", "error", "cancelled"):
                raise TimelineError("A video is being made. Wait for it, or cancel it, first.")
            self.points, self.info, self.drafts, self.job = points, summary, {}, None
        return summary

    def chosen(self, raw):
        with self.lock:
            points = self.points
        if points is None:
            raise TimelineError("Choose your Timeline file first.")
        o = jobs.Options.read(raw)
        return points, o, jobs.select_days(points, o)

    # --- estimate and preview ---------------------------------------------

    def _turn(self, kind):
        """Newer requests replace older ones that are still waiting."""
        with self.lock:
            self.latest[kind] += 1
            mine = self.latest[kind]
        return lambda: self.latest[kind] == mine

    def estimate(self, raw):
        current = self._turn("estimate")
        _, o, points = self.chosen(raw)
        with self.planning:
            if not current():
                return None
            key = (o.start, o.end, o.view, o.repeats, o.size())
            battery = on_battery()
            facts, clips = jobs.estimate(points, o, self.cache, self.drafts.get(key),
                                         self._speed(battery))
            facts["battery"] = battery
            if len(self.drafts) > 12:
                self.drafts.clear()
            self.drafts[key] = clips
        return facts

    def preview(self, raw):
        current = self._turn("preview")
        _, o, points = self.chosen(raw)
        with self.planning:
            return jobs.preview(points, o, self.cache, self.offline) if current() else None

    # The estimate learns how fast this computer is from finished renders.
    # Laptops slow down on battery, so the two cases are remembered separately.
    def _speed_file(self, battery):
        return self.cache / f"render-speed-{'battery' if battery else 'plugged'}.txt"

    def _speed(self, battery):
        try:
            return min(max(float(self._speed_file(battery).read_text()), 0.2), 10)
        except (OSError, ValueError):
            return 1.5 if battery else 1.0

    def _learn(self, model, actual, battery):
        if model > 90:  # start-up time dominates shorter ones
            self.cache.mkdir(parents=True, exist_ok=True)
            now = 0.5 * self._speed(battery) + 0.5 * actual / model
            self._speed_file(battery).write_text(f"{now:.3f}")

    # --- rendering --------------------------------------------------------

    def render(self, raw):
        points, o, _ = self.chosen(raw)
        facts = self.estimate(raw)
        with self.lock:
            if self.job and self.job["stage"] not in ("done", "error", "cancelled"):
                raise TimelineError("A video is already being made.")
            job = self.job = {"id": secrets.token_urlsafe(16), "stage": "plan", "done": 0, "total": 0,
                              "note": "Starting", "started": time.time(), "render_started": None,
                              "estimate": facts["work_seconds"] if facts else None, "process": None,
                              "options": asdict(o), "facts": facts}  # for a reloaded page
        model = facts["work_model"] if facts else 0
        threading.Thread(target=self._run, args=(job, points, o, model), daemon=True).start()
        return self.status()

    def _run(self, job, points, o, model):
        battery = on_battery()
        work = self.output / f".job-{job['id']}"
        try:
            work.mkdir(parents=True)
            extra = ({"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt"
                     else {"start_new_session": True})
            process = subprocess.Popen([sys.executable, "-u", "-m", "timeline_video.jobs"],
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                       cwd=Path(__file__).parent.parent, **extra)
            with self.lock:
                job["process"] = process
                stop = job["stage"] == "cancelled"
            if stop:
                _kill(process)
            video = work / "video.mp4"
            pickle.dump((points, asdict(o), str(video.resolve()), str(self.cache.resolve()),
                         self.offline), process.stdin)
            process.stdin.close()
            for line in process.stdout:
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                with self.lock:
                    if job["stage"] == "cancelled":
                        break
                    if message["stage"] == "render" and job["render_started"] is None:
                        job["render_started"] = time.time()
                    if message["stage"] != "done":  # done only once the file is in place
                        job.update(message)
            code = process.wait()
            with self.lock:
                if job["stage"] in ("cancelled", "error"):
                    return
                if code or not video.exists():
                    job.update(stage="error", note="The render stopped unexpectedly. "
                                                   "Details are in the window that started this app.")
                    return
            final = self._name(o)
            os.replace(video, final)
            took = time.time() - job["started"]
            if on_battery() == battery:  # otherwise it was plugged in or out midway
                self._learn(model, took, battery)
            with self.lock:
                self.videos[job["id"]] = final
                job.update(stage="done", took=round(took), file=final.name,
                           megabytes=round(final.stat().st_size / 1e6, 1))
        except OSError as e:
            with self.lock:
                if job["stage"] != "cancelled":
                    job.update(stage="error", note=f"Could not save the video: {e.strerror or 'disk error'}.")
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def _name(self, o):
        stem = f"timeline_{o.start}_to_{o.end}_{o.view}"
        final, n = self.output / f"{stem}.mp4", 2
        while final.exists():  # never overwrite an earlier video
            final, n = self.output / f"{stem}_{n}.mp4", n + 1
        return final

    def cancel(self):
        with self.lock:
            job = self.job
            if not job or job["stage"] in ("done", "error", "cancelled"):
                return self._status()
            job.update(stage="cancelled", note="Cancelled")
            process = job["process"]
        if process:
            _kill(process)
        return self.status()

    def status(self):
        with self.lock:
            return self._status()

    def _status(self):
        if not self.job:
            return None
        j = {k: v for k, v in self.job.items() if k not in ("process", "started", "render_started")}
        now = time.time()
        j["elapsed"] = round(now - self.job["started"])
        if j["stage"] == "render" and j["done"] >= 2:
            spent = now - self.job["render_started"]
            j["left"] = round(spent / j["done"] * (j["total"] - j["done"]))
        elif j["estimate"]:
            j["left"] = max(5, j["estimate"] - j["elapsed"])
        return j


def on_battery():
    if os.name != "nt":
        return False
    status = (ctypes.c_ubyte * 12)()  # SYSTEM_POWER_STATUS; the first byte is 0 on battery
    return bool(ctypes.windll.kernel32.GetSystemPowerStatus(status)) and status[0] == 0


def _kill(process):
    """Stop a render we started, together with its own worker processes."""
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True)
    else:
        os.killpg(process.pid, signal.SIGKILL)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    app = None

    def log_message(self, *_):
        pass

    def _allowed(self, changing):
        """Only this app's own page may talk to us (blocks other sites and DNS rebinding)."""
        port = self.server.server_address[1]
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if self.headers.get("Host") not in hosts:
            return False
        origin = self.headers.get("Origin")
        if origin is not None and origin not in {f"http://{h}" for h in hosts}:
            return False
        return not changing or self.headers.get("X-Timeline") == "1"

    def _send(self, code, body=b"", kind="application/json", **headers):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' blob: data:; "
                         "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
        for k, v in headers.items():
            self.send_header(k.replace("_", "-"), v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        if not self._allowed(False):
            return self._send(403, {"error": "Not allowed."})
        path, _, query = self.path.partition("?")
        if path in PAGES:
            name, kind = PAGES[path]
            return self._send(200, (WEB / name).read_bytes(), kind)
        if path == "/api/state":
            return self._send(200, {"file": self.app.info, "job": self.app.status()})
        if path == "/api/status":
            return self._send(200, {"job": self.app.status()})
        if path.startswith("/video/"):
            return self._video(self.app.videos.get(path[7:]), query == "download")
        self._send(404, {"error": "Not found."})

    do_HEAD = do_GET

    def _video(self, file, download):
        if not file or not file.exists():
            return self._send(404, {"error": "This video is no longer there."})
        size = file.stat().st_size
        first, last, code = 0, size - 1, 200
        asked = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        if asked and (asked[1] or asked[2]):
            if asked[1]:
                first, last = int(asked[1]), min(int(asked[2] or last), last)
            else:
                first = max(0, size - int(asked[2]))
            if first > last:
                return self._send(416, b"", Content_Range=f"bytes */{size}")
            code = 206
        self.send_response(code)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(last - first + 1))
        self.send_header("Cache-Control", "no-store")
        if code == 206:
            self.send_header("Content-Range", f"bytes {first}-{last}/{size}")
        if download:
            self.send_header("Content-Disposition", f'attachment; filename="{file.name}"')
        self.end_headers()
        if self.command == "HEAD":
            return
        with open(file, "rb") as f:
            f.seek(first)
            left = last - first + 1
            while left > 0 and (chunk := f.read(min(left, 1 << 20))):
                try:
                    self.wfile.write(chunk)
                except ConnectionError:  # the player skipped ahead or was closed
                    self.close_connection = True
                    return
                left -= len(chunk)

    def do_POST(self):
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            length = -1
        limit = MAX_UPLOAD if self.path == "/api/upload" else 10_000
        if not self._allowed(True) or not 0 <= length <= limit:
            self.close_connection = True  # the body was not read
            return self._send(413 if length > limit else 403,
                              {"error": "This file is too large." if length > limit else "Not allowed."})
        body = self.rfile.read(length)
        try:
            if self.path == "/api/upload":
                from urllib.parse import unquote
                return self._send(200, self.app.upload(body, unquote(self.headers.get("X-Name", ""))))
            if self.path == "/api/cancel":
                return self._send(200, {"job": self.app.cancel()})
            actions = {"/api/estimate": self.app.estimate, "/api/preview": self.app.preview,
                       "/api/render": self.app.render}
            if self.path not in actions:
                return self._send(404, {"error": "Not found."})
            try:
                raw = json.loads(body)
            except ValueError:
                raise TimelineError("Invalid request.") from None
            result = actions[self.path](raw)
            if result is None:
                return self._send(204)
            if self.path == "/api/preview":
                return self._send(200, result, "image/jpeg")
            self._send(200, {"job": result} if self.path == "/api/render" else result)
        except (TimelineError, RuntimeError) as e:
            self._send(400, {"error": str(e)})
        except ConnectionError:
            self.close_connection = True
        except Exception as e:  # keep serving; name the error without printing any data
            print(f"Error in {self.path}: {type(e).__name__} at line "
                  f"{e.__traceback__.tb_lineno}", file=sys.stderr)
            self._send(500, {"error": "Something went wrong. Please try again."})


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"  # on Windows this would allow two servers on one port

    def handle_error(self, request, client_address):
        if not isinstance(sys.exception(), ConnectionError):  # a closed tab is not a problem
            super().handle_error(request, client_address)


def make_server(app, port=0):
    return Server(("127.0.0.1", port), type("AppHandler", (Handler,), {"app": app}))


def main():
    p = argparse.ArgumentParser(prog="timeline_video.webui", description="Open the Timeline video app.")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--no-browser", action="store_true")
    args = p.parse_args()
    app = App()
    try:
        server = make_server(app, args.port)
    except OSError:
        sys.exit(f"Port {args.port} is in use. The app may already be open; or choose another --port.")
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"Timeline video is running at {url}\nKeep this window open. Press Ctrl+C to stop.")
    if not args.no_browser:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.cancel()


if __name__ == "__main__":
    main()
