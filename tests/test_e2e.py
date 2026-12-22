"""End-to-end check of everything a dependency bump can break.

Runs the real service (`server.py`) against fake Plex and Letterboxd servers: a
sync goes through PlexAPI, the job process and the real browser, then the built
web UI is driven in that same browser. Needs the bundled browser and UI, so run
it inside the image:

    docker run --rm -v "$PWD/tests:/tests:ro" <image> \
        sh -c "pip install pytest httpx && python -m pytest -p no:cacheprovider /tests"
"""
import csv
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

APP_DIR = os.path.realpath(os.path.join(os.path.dirname(__file__), "..", "app"))
NOW = datetime.now().replace(hour=12, minute=0, second=0, microsecond=0)
JPEG = b"\xff\xd8\xff\xe0fake-poster\xff\xd9"


def day(days_ago: int) -> str:
    return (NOW - timedelta(days=days_ago)).date().isoformat()


def stamp(days_ago: int) -> int:
    return int((NOW - timedelta(days=days_ago)).timestamp())


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, body, status=200, content_type="text/html; charset=utf-8", **headers):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        self.wfile.write(data)

    def body(self) -> str:
        return self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()


class PlexHandler(Handler):
    ratings = {1: 8.0, 2: 7.0, 3: None}
    films = {
        1: ("Alpha", 2020, 100, 2),
        2: ("Bravo", 2021, 200, 1),
        3: ("Charlie", 2022, 300, 1),
    }

    def video(self, key: int) -> str:
        title, year, tmdb, days_ago = self.films[key]
        rating = f'userRating="{self.ratings[key]}"' if self.ratings[key] is not None else ""
        return (
            f'<Video ratingKey="{key}" key="/library/metadata/{key}" type="movie" title="{title}" year="{year}" '
            f'thumb="/library/metadata/{key}/thumb/1" viewCount="1" lastViewedAt="{stamp(days_ago)}" {rating}>'
            f'<Guid id="tmdb://{tmdb}"/></Video>'
        )

    def container(self, content: str, size: int, **attrs):
        extra = " ".join(f'{k}="{v}"' for k, v in attrs.items())
        self.reply(
            f'<?xml version="1.0"?><MediaContainer size="{size}" totalSize="{size}" offset="0" {extra}>{content}</MediaContainer>',
            content_type="text/xml;charset=utf-8",
        )

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/identity":
            self.reply(json.dumps({"MediaContainer": {"machineIdentifier": "fake-machine"}}), content_type="application/json")
        elif path == "/photo/:/transcode":
            self.reply(JPEG, content_type="image/jpeg")
        elif self.headers.get("X-Plex-Token") != "plex-token":
            self.reply("", 401)
        elif path == "/":
            self.container("", 0, friendlyName="fake", machineIdentifier="fake-machine", version="1.41.0")
        elif path == "/library":
            self.container("", 0, identifier="com.plexapp.plugins.library", title1="Plex Library")
        elif path in ("/library/sections", "/library/sections/all"):
            self.container('<Directory key="1" type="movie" title="Films" uuid="u" agent="a" scanner="s" language="en"/>', 1)
        elif path == "/library/sections/1/all":
            self.container("".join(map(self.video, self.films)), len(self.films), librarySectionID="1")
        elif path == "/status/sessions/history/all":
            self.container(f'<Video ratingKey="2" key="/library/metadata/2" type="movie" title="Bravo" viewedAt="{stamp(6)}" accountID="1"/>', 1)
        elif m := re.fullmatch(r"/library/metadata/(\d+)", path):
            self.container(self.video(int(m[1])), 1, librarySectionID="1")
        else:
            self.reply("", 404)

    def do_PUT(self):
        url = urlsplit(self.path)
        if url.path != "/:/rate":
            return self.reply("", 404)
        query = parse_qs(url.query)
        rating = float(query["rating"][0])
        self.ratings[int(query["key"][0])] = rating if rating >= 0 else None
        self.reply("")


class LetterboxdHandler(Handler):
    slugs = {"100": ("alpha", "Alpha (2020)"), "200": ("bravo-2021", "Bravo (2021)")}
    diary = [("alpha", "Alpha (2020)", day(2), 8)]
    uploads: list[dict] = []

    def page(self, content: str, status=200):
        signed_in = "session=ok" in (self.headers.get("Cookie") or "")
        menu = '<a href="/tester/following/">Following</a>' if signed_in else ""
        self.reply(f'<!doctype html><body class="{"logged-in" if signed_in else ""}">{menu}{content}</body>', status)

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/sign-in/":
            self.page(
                '<form method="post" action="/login"><input id="field-username" name="username">'
                '<input id="field-password" name="password" type="password"><button type="submit">Sign in</button></form>'
            )
        elif path == "/tester/films/diary/page/1/":
            rows = "".join(
                f'<tr class="diary-entry-row" data-viewing-id="{i}">'
                f'<td class="col-daydate"><a href="/tester/films/diary/for/{date.replace("-", "/")}/">day</a></td>'
                f'<td><div data-item-slug="{slug}" data-item-name="{name}"></div><span class="rating rated-{rating}"></span></td>'
                '<td class="col-rewatch icon-status-off"></td></tr>'
                for i, (slug, name, date, rating) in enumerate(self.diary, 1)
            )
            self.page(f'<table id="diary-table">{rows}</table>')
        elif m := re.fullmatch(r"/tmdb/(\d+)/", path):
            if m[1] in self.slugs:
                self.reply("", 302, Location=f"/film/{self.slugs[m[1]][0]}/")
            else:
                self.page("Not found", 404)
        elif path == "/import/":
            self.page(
                """<input type="file" id="upload-imdb-import"><div id="out"></div><script>
                document.querySelector('input').onchange = async (e) => {
                    const text = await e.target.files[0].text();
                    out.innerHTML = '<p>Matching complete</p><a href="#">Import films</a>';
                    out.querySelector('a').onclick = async () => {
                        await fetch('/import/save', { method: 'POST', body: text });
                        out.innerHTML = '<p>Import complete</p>';
                    };
                };</script>"""
            )
        else:
            self.page("page")

    def do_POST(self):
        body = self.body()
        if self.path == "/login":
            form = parse_qs(body)
            ok = form.get("username") == ["tester"] and form.get("password") == ["secret"]
            self.reply("", 302, Location="/" if ok else "/sign-in/", Set_Cookie=f"session={'ok' if ok else 'no'}; Path=/")
        elif self.path == "/import/save":
            for row in csv.DictReader(io.StringIO(body)):
                self.uploads.append(row)
                self.diary.append((*self.slugs[row["tmdbID"]], row["WatchedDate"], row["Rating10"]))
            self.reply("ok")


def serve(handler) -> str:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_port}"


def call(url: str, method="GET", body=None):
    request = urllib.request.Request(url, method=method, data=json.dumps(body).encode() if body is not None else None)
    request.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(request, timeout=30) as response:
        data = response.read()
        return json.loads(data) if "json" in response.headers["Content-Type"] else data


def wait_for(check, timeout: float, what: str):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if result := check():
                return result
        except OSError:
            pass
        time.sleep(0.5)
    pytest.fail(f"Timed out waiting for {what}")


@pytest.fixture(scope="module")
def service(tmp_path_factory):
    port = 17477
    url = f"http://127.0.0.1:{port}"
    env = {
        **os.environ,
        "DATA_DIR": str(tmp_path_factory.mktemp("data")),
        "HOST": "127.0.0.1",
        "PORT": str(port),
        "AUTO_SYNC": "false",
        "PLEX_URL": serve(PlexHandler),
        "PLEX_TOKEN": "plex-token",
        "PLEX_LIBRARY": "Films",
        "PLEX_USER": "",
        "LETTERBOXD_URL": serve(LetterboxdHandler),
        "LETTERBOXD_USERNAME": "tester",
        "LETTERBOXD_PASSWORD": "secret",
        "TELEGRAM_BOT_TOKEN": "",
        "TELEGRAM_CHAT_ID": "",
    }
    process = subprocess.Popen([sys.executable, "server.py"], cwd=APP_DIR, env=env)
    try:
        wait_for(lambda: process.poll() is None and call(f"{url}/api/health"), 30, "the service to start")
        yield url
    finally:
        process.terminate()
        process.wait(20)


@pytest.fixture(scope="module")
def synced(service):
    """The service after one full sync."""
    assert call(f"{service}/api/jobs/sync", "POST")["enqueued"]

    def finished():
        runs = call(f"{service}/api/runs?limit=1")["items"]
        return runs and runs[0]["status"] != "running" and runs[0]

    run = wait_for(finished, 240, "the sync to finish")
    logs = "\n".join(line["message"] for line in call(f"{service}/api/runs/{run['id']}")["logs"])
    assert run["status"] == "success", f"{run['error']}\n{logs}"
    return service


def test_sync_from_plex_to_letterboxd(synced):
    uploaded = sorted((r["tmdbID"], r["WatchedDate"], r["Rating10"]) for r in LetterboxdHandler.uploads)
    # Alpha is already in the diary and Charlie has no rating, so only Bravo's two viewings go up.
    assert uploaded == [("200", day(6), "7"), ("200", day(1), "7")]

    watches = call(f"{synced}/api/watches")["items"]
    assert sorted((w["title"], w["watched_date"], w["status"]) for w in watches) == [
        ("Alpha", day(2), "synced"),
        ("Bravo", day(6), "synced"),
        ("Bravo", day(1), "synced"),
        ("Charlie", day(1), "pending"),
    ]
    assert call(f"{synced}/api/poster/1") == JPEG


def test_web_ui(synced):
    from camoucat.sync_api import Camoucat

    with Camoucat(headless=True) as browser:
        page = browser.new_page(viewport={"width": 1280, "height": 900})
        errors: list[str] = []
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)

        page.goto(synced)
        page.get_by_text("Recently logged").wait_for()
        page.locator("main").get_by_text("Bravo").first.wait_for()
        sidebar = page.locator("aside")
        assert sidebar.evaluate("e => [getComputedStyle(e).display, e.offsetWidth]") == ["flex", 224], "stylesheet not applied"
        assert sidebar.locator("svg").count() == 4

        sidebar.get_by_role("link", name="Runs").click()
        page.get_by_text("History", exact=True).wait_for()
        sidebar.get_by_role("link", name="Settings").click()
        page.get_by_text("Maintenance").wait_for()

        sidebar.get_by_role("link", name="Watches").click()
        row = page.locator("tr", has_text="Charlie")
        row.get_by_title("Set rating in Plex").click()
        dialog = page.get_by_role("dialog")
        dialog.get_by_label("4.5 stars").click()
        dialog.get_by_role("button", name="Save").click()
        dialog.wait_for(state="detached")
        row.get_by_text("★★★★½").first.wait_for()

        assert PlexHandler.ratings[3] == 9.0
        assert errors == []
