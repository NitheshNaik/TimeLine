"""The local server, end to end, with a made-up route and no network."""
import http.client
import json
import re
import threading
import time

import pytest

from timeline_video.webui import App, make_server


def export(days=6):
    segs = []
    for d in range(1, days + 1):
        path = [{"point": f"{51.5 + 0.003 * i * (d % 3)}°, {0.01 * i}°",
                 "time": f"2024-01-{d:02d}T10:{i * 5:02d}:00.000+00:00"} for i in range(8)]
        segs.append({"startTime": path[0]["time"], "endTime": path[-1]["time"], "timelinePath": path})
    return json.dumps({"semanticSegments": segs}).encode()


OPTIONS = {"start": "2024-01-01", "end": "2024-01-06", "view": "region", "length": 5,
           "quality": "720p", "shape": "wide", "detail": "standard", "fps": 30, "trail": 1}


@pytest.fixture
def client(tmp_path):
    server = make_server(App(tmp_path / "out", tmp_path / "cache", offline=True))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]

    def ask(method, path, body=None, **headers):
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
        if isinstance(body, dict):
            body = json.dumps(body).encode()
        base = {"X-Timeline": "1"} if method == "POST" else {}
        c.request(method, path, body, base | {k.replace("_", "-"): v for k, v in headers.items()})
        r = c.getresponse()
        data = r.read()
        kind = r.headers.get("Content-Type", "")
        return r.status, json.loads(data) if "json" in kind and data else data, r.headers

    ask.out = tmp_path / "out"
    yield ask
    server.app = None
    server.shutdown()
    server.server_close()


def finish(client):
    for _ in range(300):
        job = client("GET", "/api/status")[1]["job"]
        if job["stage"] in ("done", "error", "cancelled"):
            return job
        time.sleep(0.2)
    raise AssertionError("render did not finish")


def test_upload_estimate_render_download(client):
    code, info, _ = client("POST", "/api/upload", export(), X_Name="My%20Timeline.json")
    assert code == 200 and info["data_days"] == 6 and info["name"] == "My Timeline.json"
    code, facts, _ = client("POST", "/api/estimate", OPTIONS)
    assert code == 200 and facts["days"] == 6
    assert abs(facts["video_seconds"] - 5) < 0.2 and facts["work_seconds"] > 0
    code, jpg, _ = client("POST", "/api/preview", OPTIONS)
    assert code == 200 and jpg[:2] == b"\xff\xd8"
    assert client("POST", "/api/render", OPTIONS)[0] == 200
    assert client("POST", "/api/render", OPTIONS)[0] == 400  # one at a time
    job = finish(client)
    assert job["stage"] == "done", job
    assert job["options"] | OPTIONS == job["options"]  # a reloaded page can show them again
    code, video, headers = client("GET", f"/video/{job['id']}?download")
    assert code == 200 and video[4:8] == b"ftyp" and "attachment" in headers["Content-Disposition"]
    code, part, headers = client("GET", f"/video/{job['id']}", Range="bytes=4-7")
    assert code == 206 and part == b"ftyp"
    assert [f.name for f in client.out.iterdir()] == [job["file"]]  # no leftovers


def test_page_loads_only_its_own_files(client):
    page = client("GET", "/")[1].decode()
    style = client("GET", "/app.css")[1].decode()
    assert "http" not in page and "style=" not in page  # nothing external, nothing the policy blocks
    for name in re.findall(r"url\((fonts/[^)]+)\)", style):
        code, font, _ = client("GET", "/" + name)
        assert code == 200 and font[:4] == b"wOF2"


def test_cancel_leaves_nothing_behind(client):
    client("POST", "/api/upload", export())
    client("POST", "/api/render", OPTIONS | {"length": 600})
    time.sleep(2)
    assert client("POST", "/api/cancel", b"")[1]["job"]["stage"] == "cancelled"
    for _ in range(50):
        if not any(client.out.iterdir()):
            break
        time.sleep(0.2)
    assert list(client.out.iterdir()) == []


def test_other_sites_are_refused(client):
    client("POST", "/api/upload", export())
    assert client("GET", "/api/state", Host="evil.example")[0] == 403
    assert client("GET", "/api/state", Origin="https://evil.example")[0] == 403
    assert client("POST", "/api/estimate", OPTIONS, X_Timeline="0")[0] == 403


def test_bad_input_is_explained(client):
    assert "first" in client("POST", "/api/estimate", OPTIONS)[1]["error"]
    assert "not valid JSON" in client("POST", "/api/upload", b"nope")[1]["error"]
    assert client("POST", "/api/upload", b'{"semanticSegments": [{"bad": 1}]}')[0] == 400
    client("POST", "/api/upload", export())
    for change in ({"view": "x"}, {"length": 1}, {"color": "red"}, {"fps": True}, {"extra": 1},
                   {"start": "2024-01-09"}, {"view": []}, {"start": "2030-01-01", "end": "2030-01-02"}):
        assert client("POST", "/api/estimate", OPTIONS | change)[0] == 400, change


@pytest.mark.parametrize("change", [{"view": "overview"}, {"view": "town", "repeats": False},
                                    {"shape": "tall", "length": 20}])
def test_length_is_exact(client, change):
    client("POST", "/api/upload", export())
    facts = client("POST", "/api/estimate", OPTIONS | change)[1]
    assert abs(facts["video_seconds"] - (OPTIONS | change)["length"]) < 0.2
