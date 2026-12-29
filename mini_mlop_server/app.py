"""HTTP front end: client ingest API, read API for the web UI, static UI.

Built on http.server so the whole thing runs anywhere Python does with
nothing to install. One thread per connection; all persistence goes through
`Store`.
"""

import csv
import gzip
import hashlib
import io
import json
import mimetypes
import os
import re
import socket
import threading
import time
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlsplit

from . import __version__, agent, live, llm, mcp
from .query import QueryError, describe as describe_query
from .store import ACCESS, Conflict, Invalid, NotFound, Store

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
COOKIE = "mini_mlop_session"
MAX_JSON_BODY = 32 * 2**20
MAX_LINE = 8 * 2**20
CHUNK = 64 * 1024
# Types a browser may render inline when a stored file is opened directly.
# Everything else is sent as a download.
INLINE_TYPES = ("image/", "audio/", "video/", "text/plain")
CSP = (
    "default-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; "
    "style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; "
    "form-action 'self'"
)


MEDIA_KINDS = ("IMAGE", "AUDIO", "VIDEO", "TEXT", "ARTIFACT", "FILE")
DATA_KINDS = ("HISTOGRAM", "TABLE")
PRELOAD_CARDS = 18  # a screen and a half of the chart grid


def _enc(text):
    """JavaScript's encodeURIComponent, so keys match what the UI asks for."""
    return quote(str(text), safe="-_.!~*'()")


def _group(name):
    i = name.find("/")
    return name[:i] if i > 0 else ""


def _screenful(names):
    """The cards the UI shows first: it lays series out grouped by the
    prefix before "/", groups in alphabetical order."""
    order = sorted(range(len(names)), key=lambda i: (_group(names[i]), i))
    return [names[i] for i in order[:PRELOAD_CARDS]]


class HTTPError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


class Config:
    def __init__(
        self,
        data_dir,
        host="0.0.0.0",
        port=2718,
        auth=True,
        stale_after=300,
        max_upload_mb=2048,
        public_url=None,
        verbose=False,
        secret=None,
    ):
        self.data_dir = data_dir
        self.host = host
        self.port = port
        self.auth = auth
        self.stale_after = stale_after
        self.max_upload = max_upload_mb * 2**20
        self.public_url = public_url.rstrip("/") if public_url else None
        self.verbose = verbose
        self.secret = secret  # unlocks stored provider keys; None = key file


# Addresses the web UI answers with its page; the script in it draws the view.
PAGES = re.compile(r"/(|index\.html|settings|query|projects/[^/]+|runs/\d+(/\w+)?)")


class Static:
    """The web UI: a handful of files read once and served from memory.

    Scripts, styles and images are also served under /assets/<build>/, where
    <build> is a hash of all of them. Those addresses change whenever any
    file does, so browsers and the CDN in front may keep them forever: after
    the first visit a page load asks for no asset at all. The page itself
    is rendered per request (it names the current build, and carries the
    data the view is about to ask for) and is never cached."""

    def __init__(self, root):
        self.files = {}
        self.assets = {}
        self.build = ""
        self.page_template = ""
        self._load(root)
        build = hashlib.sha256()
        for path in sorted(self.files):
            build.update(path.encode() + b"\0" + self.files[path][0])
        self.build = build.hexdigest()[:12]
        for path, entry in self.files.items():
            if not path.endswith(".html"):
                self.assets[f"/assets/{self.build}{path}"] = entry
        if "/index.html" in self.files:
            self.page_template = self.files.pop("/index.html")[0].decode()

    def page(self, boot=None):
        """index.html for one request. `boot` maps API addresses to the
        answers the view would otherwise have to come back and ask for."""
        data = json.dumps(boot or {}, separators=(",", ":"))
        # Inert data in a script element: it must not be able to end it.
        data = data.replace("<", "\\u003c").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
        html = self.page_template.replace("{{assets}}", f"/assets/{self.build}")
        return html.replace("{{boot}}", data).encode()

    def _load(self, root):
        for name in sorted(os.listdir(root)) if os.path.isdir(root) else []:
            path = os.path.join(root, name)
            if not os.path.isfile(path):
                continue
            with open(path, "rb") as f:
                body = f.read()
            ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype.endswith(("javascript", "json")):
                ctype += "; charset=utf-8"
            self.files["/" + name] = (
                body,
                gzip.compress(body, 9),
                ctype,
                '"' + hashlib.sha256(body).hexdigest()[:16] + '"',
            )


ROUTES = []


def route(method, pattern, auth=True, need="read"):
    """`need` is the least access a key must have: read, write or admin.
    Handlers additionally confine project-bound keys to their project."""
    regex = re.compile("^" + re.sub(r"<(\w+)>", r"(?P<\1>[^/]+)", pattern) + "$")

    def register(fn):
        ROUTES.append((method, regex, fn, auth, need))
        return fn

    return register


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "mini-mlop/" + __version__
    sys_version = ""
    timeout = 75  # idle keep-alive connections are dropped after this

    # -- request plumbing -------------------------------------------------

    def log_message(self, format, *args):
        if self.server.config.verbose:
            super().log_message(format, *args)

    def do_GET(self):
        self.dispatch("GET")

    def do_POST(self):
        self.dispatch("POST")

    def do_PUT(self):
        self.dispatch("PUT")

    def do_DELETE(self):
        self.dispatch("DELETE")

    def do_HEAD(self):
        self.dispatch("GET", head=True)

    def dispatch(self, method, head=False):
        self.head = head
        self.body_read = self.body_done = False
        self.store = self.server.store
        self.key, self.access, self.scope = None, "admin", None
        url = urlsplit(self.path)
        self.query = parse_qs(url.query)
        path = unquote(url.path)
        try:
            if method == "GET":
                static = self.server.static
                if path in static.assets:
                    return self.send_static(static.assets[path], forever=True)
                if path in static.files:
                    return self.send_static(static.files[path])
                if PAGES.fullmatch(path) and static.page_template:
                    return self.send_page(path)
            for m, regex, fn, needs_auth, need in ROUTES:
                match = regex.match(path)
                if not match:
                    continue
                if m != method:
                    continue
                if needs_auth:
                    self.authenticate()
                    self.require(need)
                return fn(self, **match.groupdict())
            raise HTTPError(404, "not found")
        except HTTPError as e:
            self.send_error_json(e.status, e.message)
        except NotFound as e:
            self.send_error_json(404, str(e))
        except Invalid as e:
            self.send_error_json(400, str(e))
        except Conflict as e:
            self.send_error_json(409, str(e))
        except (BrokenPipeError, ConnectionError, socket.timeout):
            self.close_connection = True
        except Exception as e:  # keep serving; report without leaking internals
            self.log_error("unhandled error on %s %s: %r", method, path, e)
            self.send_error_json(500, "internal server error")

    def authenticate(self):
        cfg = self.server.config
        self.key = None
        if not cfg.auth:
            return
        header = self.headers.get("Authorization", "")
        if header.startswith("Bearer "):
            self.key = self.store.check_key(header[7:].strip())
            if self.key:
                self.access, self.scope = self.key["access"], self.key["project"]
                return
            raise HTTPError(401, "invalid API key")
        jar = cookies.SimpleCookie()
        try:
            jar.load(self.headers.get("Cookie", ""))
        except cookies.CookieError:
            jar = {}
        if COOKIE in jar:
            self.key = self.store.check_key(jar[COOKIE].value)
        if not self.key:
            raise HTTPError(401, "not logged in")
        self.access, self.scope = self.key["access"], self.key["project"]
        # Cookie-authenticated writes must come from our own pages.
        if self.command not in ("GET", "HEAD"):
            origin = self.headers.get("Origin")
            if origin and urlsplit(origin).netloc != self.headers.get("Host"):
                raise HTTPError(403, "cross-origin request refused")

    def require(self, need):
        if ACCESS[self.access] < ACCESS[need]:
            raise HTTPError(
                403, f"this API key has {self.access} access; this needs {need} access"
            )

    def check_run(self, run_id):
        """Project-bound keys see only their project's runs; anything else
        looks like it does not exist."""
        if self.scope is not None and self.store.run_project(run_id) != self.scope:
            raise HTTPError(404, f"run {run_id} not found")
        return run_id

    def check_project(self, name):
        if self.scope is not None and name != self.scope:
            raise HTTPError(404, "project not found")
        return name

    def run(self, raw):
        return self.check_run(_int_path(raw))

    def tell(self, run_id, type, **fields):
        """Publish a live event about a run to the pages watching it."""
        hub = self.server.hub
        project = self.store.run_project(run_id)
        if hub.watched(run_id, project):
            hub.publish(run_id, project, type, **fields)

    def watched(self, run_id):
        return self.server.hub.watched(run_id, self.store.run_project(run_id))

    def base_url(self):
        cfg = self.server.config
        if cfg.public_url:
            return cfg.public_url
        proto = self.headers.get("X-Forwarded-Proto", "http").split(",")[0].strip()
        host = self.headers.get("X-Forwarded-Host") or self.headers.get("Host")
        if not host or not re.fullmatch(r"[\w.\-:\[\]]+", host):
            host = f"localhost:{cfg.port}"
        return f"{'https' if proto == 'https' else 'http'}://{host}"

    # -- request bodies ---------------------------------------------------

    def iter_body(self, limit):
        """Yield the request body in chunks, whichever way it was framed."""
        self.body_read = True
        total = 0
        if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
            while True:
                line = self.rfile.readline(1024)
                try:
                    size = int(line.split(b";")[0].strip() or b"x", 16)
                except ValueError:
                    self.close_connection = True
                    raise HTTPError(400, "malformed chunked body")
                if size == 0:
                    while self.rfile.readline(8192) not in (b"\r\n", b"\n", b""):
                        pass  # trailers
                    self.body_done = True
                    return
                total += size
                if total > limit:
                    self.close_connection = True
                    raise HTTPError(413, "request body too large")
                while size:
                    part = self.rfile.read(min(size, CHUNK))
                    if not part:
                        self.close_connection = True
                        raise HTTPError(400, "connection closed mid-body")
                    size -= len(part)
                    yield part
                self.rfile.readline(8)  # CRLF after each chunk
        else:
            try:
                remaining = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                raise HTTPError(400, "bad Content-Length")
            if remaining > limit or remaining < 0:
                self.close_connection = True
                raise HTTPError(413, "request body too large")
            while remaining:
                part = self.rfile.read(min(remaining, CHUNK))
                if not part:
                    self.close_connection = True
                    raise HTTPError(400, "connection closed mid-body")
                remaining -= len(part)
                yield part
            self.body_done = True

    def read_json(self):
        raw = b"".join(self.iter_body(MAX_JSON_BODY))
        try:
            body = json.loads(raw) if raw.strip() else {}
        except ValueError:
            raise HTTPError(400, "body is not valid JSON")
        if not isinstance(body, dict):
            raise HTTPError(400, "body must be a JSON object")
        return body

    def iter_json_lines(self):
        """Parse a newline-delimited JSON body as it streams in."""
        tail = b""
        for chunk in self.iter_body(self.server.config.max_upload):
            lines = (tail + chunk).split(b"\n")
            tail = lines.pop()
            if len(tail) > MAX_LINE:
                self.close_connection = True
                raise HTTPError(413, "line too long")
            for line in lines:
                if line.strip():
                    yield self._parse_line(line)
        if tail.strip():
            yield self._parse_line(tail)

    def _parse_line(self, line):
        try:
            return json.loads(line)
        except ValueError:
            raise HTTPError(400, "body is not valid newline-delimited JSON")

    def drain(self):
        """Discard an unread request body so the connection can be reused;
        give up on the connection if that is not cheaply possible."""
        if self.body_done or self.command not in ("POST", "PUT"):
            return
        if self.body_read:
            self.close_connection = True  # partially consumed: cannot resync
            return
        try:
            for _ in self.iter_body(2**20):
                pass
        except HTTPError:
            self.close_connection = True

    def run_id(self, body=None):
        value = (body or {}).get("runId")
        if value is None:
            value = self.headers.get("X-Run-Id")
        try:
            value = int(value)
        except (TypeError, ValueError):
            raise HTTPError(400, "missing or invalid run id")
        return self.check_run(value)

    def arg(self, name, default=None):
        values = self.query.get(name)
        return values[0] if values else default

    def int_arg(self, name, default):
        value = self.arg(name, default)
        if value is None:
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            raise HTTPError(400, f"{name} must be an integer")

    # -- responses --------------------------------------------------------

    def send_body(self, status, body, ctype, headers=(), level=1):
        self.drain()
        encoded = False
        if len(body) > 1024 and "gzip" in self.headers.get("Accept-Encoding", ""):
            body, encoded = gzip.compress(body, level), True
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if encoded:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        if self.close_connection:
            self.send_header("Connection", "close")
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        if not self.head:
            self.wfile.write(body)

    def start_stream(self, ctype="application/x-ndjson"):
        """Begin a response whose length is not known up front. The
        connection closes when the handler returns."""
        self.drain()
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")  # ask proxies not to buffer
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        self.end_headers()

    def send_event(self, obj):
        self.wfile.write(json.dumps(obj, separators=(",", ":")).encode() + b"\n")
        self.wfile.flush()

    def send_json(self, obj, status=200, headers=()):
        if getattr(self, "_answering", False):
            self._answer = obj
            return
        self.send_body(
            status,
            json.dumps(obj, separators=(",", ":")).encode(),
            "application/json",
            headers,
        )

    def send_error_json(self, status, message):
        try:
            self.send_json({"error": message}, status)
        except (BrokenPipeError, ConnectionError, socket.timeout):
            self.close_connection = True

    def send_page(self, path):
        boot = {}
        try:
            self.authenticate()
            boot = self.bootstrap(path)
        except HTTPError:
            pass  # not signed in: the page asks, is refused, and shows the login
        self.send_body(
            200,
            self.server.static.page(boot),
            "text/html; charset=utf-8",
            [("Content-Security-Policy", CSP), ("Referrer-Policy", "same-origin")],
            level=6,  # the page carries its data; worth squeezing before the tunnel
        )

    def answer(self, url):
        """What a GET of `url` would send back to this caller, or None if it
        would be an error. Runs the same handler, so the same access rules."""
        parts = urlsplit(url)
        path = unquote(parts.path)
        saved, self.query = self.query, parse_qs(parts.query)
        self._answer, self._answering = None, True
        try:
            for method, regex, fn, _, need in ROUTES:
                match = regex.match(path) if method == "GET" else None
                if match:
                    self.require(need)
                    fn(self, **match.groupdict())
                    return self._answer
            return None
        except (HTTPError, NotFound, Invalid):
            return None
        finally:
            self.query, self._answering = saved, False

    def bootstrap(self, path):
        """Answers to the requests the view at `path` is about to make, to
        send inside the page. A page load is then one round trip instead of
        one for the page, one for the view's data and one for its cards.

        Keys are the exact addresses web/app.js asks for; a key it never
        asks for is only wasted bytes, and one that is missing is fetched
        as before, so the two can drift without breaking anything. Chart
        data goes under "#series", which seeds the browser's series cache."""
        boot, series = {}, []

        def add(url):
            out = self.answer(url)
            if out is not None:
                boot[url] = out
            return out

        def add_series(run, names, points, axis):
            if not names:
                return
            query = "&".join(f"name={_enc(n)}" for n in names)
            data = self.answer(f"/api/runs/{run['id']}/metrics?{query}&points={points}&x={axis}")
            if data:
                # `of` lets the browser tell whether the run has moved on since.
                of = {k: run[k] for k in ("status", "heartbeat_at", "finished_at")}
                series.append({"run": run["id"], "axis": axis, "points": points,
                               "of": of, "data": data})

        add("/api/me")
        parts = [p for p in path.split("/") if p]
        if not parts or parts[0] == "index.html":
            add("/api/projects")
        elif parts[0] == "projects":
            listing = add(f"/api/projects/{_enc(parts[1])}/runs")
            # The compare view starts with the five newest runs ticked.
            chosen = (listing or {}).get("runs", [])[:5]
            names = sorted({n for r in chosen for n in r["metrics"] if _group(n) != "sys"})
            first = set(_screenful(names))
            for r in chosen:
                add_series(r, [n for n in r["metrics"] if n in first], 400, "step")
        elif parts[0] == "runs":
            run_id = parts[1]
            run = add(f"/api/runs/{run_id}")
            if run:
                metrics = [s["name"] for s in run["series"] if s["kind"] == "METRIC"]
                kinds = {s["name"]: s["kind"] for s in run["series"]}
                tab = parts[2] if len(parts) > 2 else "charts"
                sys_names = [n for n in metrics if _group(n) == "sys"]
                media = [n for n, k in kinds.items() if k in MEDIA_KINDS]
                if tab == "system" and sys_names:
                    # Numbered sets (a series per core) share one card there,
                    # so a screenful of cards is more series than elsewhere.
                    add_series(run, sys_names[:PRELOAD_CARDS * 3], 600, "time")
                elif tab == "media" and media:
                    for name in media[:12]:
                        add(f"/api/runs/{run_id}/files?name={_enc(name)}")
                elif tab == "logs" and run["log_lines"]:
                    add(f"/api/runs/{run_id}/logs?limit=1000")
                elif tab == "model" and run["has_graph"]:
                    add(f"/api/runs/{run_id}/graph")
                elif tab != "overview":
                    data = [n for n, k in kinds.items() if k in DATA_KINDS]
                    cards = _screenful([n for n in metrics if _group(n) != "sys"] + data)
                    add_series(run, [n for n in cards if kinds[n] == "METRIC"], 600, "step")
                    for name in [n for n in cards if kinds[n] in DATA_KINDS][:3]:
                        add(f"/api/runs/{run_id}/data?name={_enc(name)}&limit=64&budget=262144&after=0")
        if series:
            boot["#series"] = series
        return boot

    def send_static(self, entry, forever=False):
        body, gz, ctype, etag = entry
        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.end_headers()
            return
        if "gzip" in self.headers.get("Accept-Encoding", ""):
            body, encoded = gz, True
        else:
            encoded = False
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if encoded:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("ETag", etag)
        self.send_header(
            "Cache-Control",
            "public, max-age=31536000, immutable" if forever else "no-cache",
        )
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("Referrer-Policy", "same-origin")
        self.end_headers()
        if not self.head:
            self.wfile.write(body)

    def send_file(self, path, name):
        try:
            f = open(path, "rb")
        except OSError:
            raise HTTPError(404, "file content not found")
        with f:
            size = os.fstat(f.fileno()).st_size
            ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
            start, end, status = 0, size - 1, 200
            m = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
            if m and (m.group(1) or m.group(2)) and size:
                if m.group(1):
                    start = int(m.group(1))
                    end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
                else:
                    start = max(0, size - int(m.group(2)))
                if start > end:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                status = 206
            length = end - start + 1 if size else 0
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            inline = ctype.startswith(INLINE_TYPES)
            self.send_header(
                "Content-Disposition",
                f"{'inline' if inline else 'attachment'}; "
                f"filename*=UTF-8''{quote(name)}",
            )
            # Uploaded content never gets to run as a page on this origin.
            self.send_header("Content-Security-Policy", "sandbox; default-src 'none'")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "private, max-age=86400, immutable")
            self.end_headers()
            if self.head:
                return
            f.seek(start)
            while length > 0:
                part = f.read(min(CHUNK, length))
                if not part:
                    break
                self.wfile.write(part)
                length -= len(part)


# -- session ---------------------------------------------------------------


@route("GET", "/api/health", auth=False)
def health(h):
    h.send_json({"status": "ok", "version": __version__, "auth": h.server.config.auth})


@route("POST", "/api/login", auth=False)
def login(h):
    key = str(h.read_json().get("key") or "").strip()
    if h.server.config.auth and not h.store.check_key(key):
        time.sleep(0.5)
        raise HTTPError(401, "invalid API key")
    h.send_json({"ok": True}, headers=[_session_cookie(h, key)])


def _session_cookie(h, key):
    secure = "; Secure" if h.base_url().startswith("https://") else ""
    cookie = f"{COOKIE}={quote(key)}; Path=/; HttpOnly; SameSite=Strict; Max-Age=31536000"
    return ("Set-Cookie", cookie + secure)


@route("POST", "/api/logout", auth=False)
def logout(h):
    h.send_json(
        {"ok": True},
        headers=[("Set-Cookie", f"{COOKIE}=; Path=/; HttpOnly; Max-Age=0")],
    )


@route("GET", "/api/me")
def me(h):
    h.send_json(
        {
            "auth": h.server.config.auth,
            "key": h.key["name"] if h.key else None,
            "access": h.access,
            "project": h.scope,
            "version": __version__,
            "url": h.base_url(),
        }
    )


# -- client API (the Python logger talks to these) -------------------------


@route("POST", "/api/slug")
def slug(h):
    # Kept for wire compatibility with upstream mlop clients.
    h.send_json({"organization": {"slug": "mini-mlop"}, "version": __version__})


def _start_reply(h, res):
    run_id = res["run_id"]
    if res["resumed"]:
        if res["rewind_step"] is not None:
            h.tell(run_id, "rewind", step=res["rewind_step"])
        else:
            h.tell(run_id, "run")
            h.tell(run_id, "logs")
    else:
        h.tell(run_id, "run")
    out = {
        "runId": run_id,
        "projectName": res["project"],
        "runName": res["name"],
        "organizationSlug": "mini-mlop",
        "url": f"{h.base_url()}/runs/{run_id}",
        "resumed": res["resumed"],
        "lastStep": res["last_step"],
    }
    if res["client_id"] is not None:
        out["clientId"] = res["client_id"]
    if res["config"] is not None:
        out["config"] = res["config"]
    if res["rewind_step"] is not None:
        out["rewindStep"] = res["rewind_step"]
        out["rewound"] = res["rewound"]
    h.send_json(out)


@route("POST", "/api/runs/create", need="write")
def runs_create(h):
    b = h.read_json()
    project = b.get("projectName")
    if h.scope is not None and project != h.scope:
        if not (project is None and b.get("resume") in ("allow", "must")):
            raise HTTPError(
                403,
                f"this API key can only log to the project {h.scope!r}; "
                f"pass project={h.scope!r} or use a different key",
            )
    res = h.store.create_or_resume_run(
        project=project,
        name=b.get("runName"),
        run_id=b.get("runId"),
        resume=b.get("resume"),
        resume_step=b.get("resumeStep"),
        config=b.get("config"),
        system=b.get("systemMetadata"),
        settings=b.get("loggerSettings"),
        scope=h.scope,
    )
    _start_reply(h, res)


@route("POST", "/api/runs/status/update", need="write")
def runs_status(h):
    b = h.read_json()
    run_id = h.run_id(b)
    h.store.set_status(run_id, b.get("status"), b.get("statusMetadata"))
    h.tell(run_id, "run")
    h.send_json({"success": True})


@route("POST", "/api/runs/logName/add", need="write")
def runs_log_name(h):
    b = h.read_json()
    run_id = h.run_id(b)
    h.store.declare_series(run_id, b.get("logName"), b.get("logType"))
    h.tell(run_id, "run")
    h.send_json({"success": True})


@route("POST", "/api/runs/modelGraph/create", need="write")
def runs_graph(h):
    b = h.read_json()
    if not isinstance(b.get("graph"), dict):
        raise HTTPError(400, "graph must be an object")
    run_id = h.run_id(b)
    h.store.set_graph(run_id, b["graph"])
    h.tell(run_id, "run")
    h.send_json({"success": True})


@route("POST", "/api/runs/trigger", need="write")
def runs_trigger(h):
    # Doubles as the client's heartbeat; a CANCELLED status tells it to stop.
    h.send_json({"status": h.store.heartbeat(h.run_id(h.read_json()))})


@route("POST", "/api/runs/alert", need="write")
def runs_alert(h):
    b = h.read_json()
    if not isinstance(b.get("alert"), dict):
        raise HTTPError(400, "alert must be an object")
    run_id = h.run_id(b)
    h.store.add_alert(run_id, b["alert"])
    h.tell(run_id, "run")
    h.send_json({"success": True})


def _watching(h, run_id, lines, note):
    """Pass `lines` through to the store, showing each to `note` on the way,
    so that what was just stored can be told to the pages watching the run.
    `note` sees a line before the store does, and must not trust its shape."""
    for line in lines:
        if isinstance(line, dict):
            note(line)
        yield line


@route("POST", "/ingest/metrics", need="write")
def ingest_metrics(h):
    run_id = h.run_id()
    if not h.watched(run_id):
        return h.send_json({"ingested": h.store.ingest_metrics(run_id, h.iter_json_lines())})
    points, count, fresh = {}, 0, False

    def note(line):
        nonlocal count, fresh
        data = line.get("data")
        try:
            step, t = int(line.get("step")), int(line.get("time"))
        except (TypeError, ValueError):
            return
        if not isinstance(data, dict):
            return
        for name, value in data.items():
            # The same filter the store applies: plottable numbers only.
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                continue
            if value != value or value in (float("inf"), float("-inf")):
                continue
            if name not in points:
                fresh = fresh or not h.store.knows_series(run_id, name)
                points[name] = []
            if count < live.MAX_POINTS:
                points[name].append([step, t, value])
            count += 1

    ingested = h.store.ingest_metrics(run_id, _watching(h, run_id, h.iter_json_lines(), note))
    if fresh:
        h.tell(run_id, "run")  # a series the page has no card for yet
    if count > live.MAX_POINTS:
        h.tell(run_id, "resync")
    elif points:
        h.tell(run_id, "metrics", points=points)
    h.send_json({"ingested": ingested})


@route("POST", "/ingest/data", need="write")
def ingest_data(h):
    run_id = h.run_id()
    names, fresh = set(), False

    def note(line):
        nonlocal fresh
        name = line.get("logName")
        if isinstance(name, str) and name not in names:
            fresh = fresh or not h.store.knows_series(run_id, name)
            names.add(name)

    ingested = h.store.ingest_data(run_id, _watching(h, run_id, h.iter_json_lines(), note))
    if fresh:
        h.tell(run_id, "run")
    if names:
        h.tell(run_id, "data", names=sorted(names))
    h.send_json({"ingested": ingested})


@route("POST", "/ingest/logs", need="write")
def ingest_logs(h):
    run_id = h.run_id()
    ingested = h.store.ingest_logs(run_id, h.iter_json_lines())
    if ingested:
        h.tell(run_id, "logs")
    h.send_json({"ingested": ingested})


@route("POST", "/files", need="write")
def files_register(h):
    b = h.read_json()
    out = {}
    run_id = h.run_id()
    for log_name, file_name, fid in h.store.register_files(run_id, b.get("files")):
        out.setdefault(log_name, []).append({file_name: f"/api/files/{fid}"})
    if out:
        h.tell(run_id, "run")  # a media series may be new
    h.send_json(out)


@route("PUT", "/api/files/<file_id>", need="write")
def files_upload(h, file_id):
    try:
        fid = int(file_id)
    except ValueError:
        raise HTTPError(404, "file not found")
    run_id = h.check_run(h.store.get_file(fid)["run_id"])
    size = h.store.save_file(fid, h.iter_body(h.server.config.max_upload))
    h.tell(run_id, "files")
    h.send_json({"size": size})


# -- read API (the web UI talks to these) ----------------------------------


def _int_path(value):
    try:
        return int(value)
    except ValueError:
        raise HTTPError(404, "not found")


@route("GET", "/api/files/<file_id>")
def files_get(h, file_id):
    f = h.store.get_file(_int_path(file_id))
    h.check_run(f["run_id"])
    h.send_file(f["path"], f"{f['name']}")


@route("GET", "/api/projects")
def projects_list(h):
    projects = h.store.list_projects()
    if h.scope is not None:
        projects = [p for p in projects if p["name"] == h.scope]
    h.send_json({"projects": projects})


@route("GET", "/api/projects/<project>/runs")
def project_runs(h, project):
    h.send_json(
        h.store.list_runs(
            h.check_project(project),
            limit=max(1, min(h.int_arg("limit", 200), 1000)),
            offset=max(0, h.int_arg("offset", 0)),
        )
    )


@route("DELETE", "/api/projects/<project>", need="admin")
def project_delete(h, project):
    h.send_json({"deleted_runs": h.store.delete_project(project)})


@route("GET", "/api/runs/<run_id>")
def run_get(h, run_id):
    h.send_json(h.store.get_run(h.run(run_id)))


@route("DELETE", "/api/runs/<run_id>", need="write")
def run_delete(h, run_id):
    run_id = h.run(run_id)
    project = h.store.run_project(run_id)
    h.store.delete_run(run_id)
    h.server.hub.publish(run_id, project, "run")
    h.send_json({"ok": True})


@route("POST", "/api/runs/<run_id>/stop", need="write")
def run_stop(h, run_id):
    run_id = h.run(run_id)
    h.store.cancel_run(run_id)
    h.tell(run_id, "run")
    h.send_json({"ok": True})


@route("POST", "/api/runs/<run_id>/resume", need="write")
def run_resume(h, run_id):
    run_id = h.run(run_id)
    b = h.read_json()
    res = h.store.resume_run(
        run_id,
        resume_step=b.get("resumeStep"),
        config=b.get("config"),
        system=b.get("systemMetadata"),
        settings=b.get("loggerSettings"),
    )
    _start_reply(h, res)


@route("GET", "/api/runs/<run_id>/metrics")
def run_metrics(h, run_id):
    names = h.query.get("name", [])
    if not names or len(names) > 500:
        raise HTTPError(400, "pass 1 to 500 name parameters")
    h.send_json(
        h.store.read_metrics(
            h.run(run_id),
            names,
            points=h.int_arg("points", 500),
            axis=h.arg("x", "step"),
        )
    )


@route("GET", "/api/runs/<run_id>/data")
def run_data(h, run_id):
    h.send_json(
        h.store.read_data(
            h.run(run_id),
            h.arg("name", ""),
            limit=h.int_arg("limit", 64),
            budget=h.int_arg("budget", None),
            after=h.int_arg("after", 0),
            entry=h.int_arg("entry", None),
        )
    )


@route("GET", "/api/runs/<run_id>/files")
def run_files(h, run_id):
    h.send_json(
        h.store.read_files(
            h.run(run_id), h.arg("name", ""), limit=h.int_arg("limit", 500)
        )
    )


@route("GET", "/api/runs/<run_id>/logs")
def run_logs(h, run_id):
    after = h.arg("after")
    h.send_json(
        {
            "lines": h.store.read_logs(
                h.run(run_id),
                after=int(after) if after and after.isdigit() else 0,
                limit=h.int_arg("limit", 1000),
                tail=after is None,
            )
        }
    )


@route("GET", "/api/events")
def events(h):
    """Server-sent events for one run (?run=<id>) or every run of a project
    (?project=<name>). See live.py for what is sent. The response stays open;
    a comment line every 15 s keeps proxies from closing it and lets a
    vanished reader be noticed."""
    hub = h.server.hub
    if h.arg("run") is not None:
        sub = hub.subscribe(run=h.run(h.arg("run")))
    elif h.arg("project") is not None:
        sub = hub.subscribe(project=h.check_project(h.arg("project")))
    else:
        raise HTTPError(400, "pass run=<id> or project=<name>")
    try:
        h.start_stream("text/event-stream")
        h.wfile.write(b"retry: 2000\n\n")
        h.wfile.flush()
        while not hub.closed:
            event = sub.get(timeout=15)
            if event is None:
                h.wfile.write(b": still here\n\n")
            elif event["type"] == "close":
                break
            else:
                h.wfile.write(b"data: " + json.dumps(event, separators=(",", ":")).encode() + b"\n\n")
            h.wfile.flush()
    finally:
        hub.unsubscribe(sub)


@route("GET", "/api/runs/<run_id>/graph")
def run_graph(h, run_id):
    h.send_json({"graph": h.store.get_graph(h.run(run_id))})


@route("GET", "/api/keys", need="admin")
def keys_list(h):
    h.send_json({"keys": h.store.list_keys(), "current": h.key and h.key["id"]})


@route("POST", "/api/keys", need="admin")
def keys_create(h):
    b = h.read_json()
    h.send_json(
        h.store.create_key(
            str(b.get("name") or "").strip(),
            access=b.get("access") or None,
            project=str(b.get("project") or "").strip() or None,
        )
    )


@route("DELETE", "/api/keys/<key_id>", need="admin")
def keys_delete(h, key_id):
    key_id = _int_path(key_id)
    if h.key and h.key["id"] == key_id:
        raise HTTPError(400, "refusing to revoke the key you are signed in with")
    h.store.delete_key(key_id)
    h.send_json({"ok": True})


@route("POST", "/api/keys/<key_id>/rotate", need="admin")
def keys_rotate(h, key_id):
    made = h.store.rotate_key(_int_path(key_id))
    # Rotating the key this browser signed in with: move the session to the
    # new secret so the page keeps working.
    current = h.key and h.key["id"] == made["id"]
    h.send_json(
        {**made, "current": bool(current)},
        headers=[_session_cookie(h, made["key"])] if current else (),
    )


@route("GET", "/api/stats", need="admin")
def stats(h):
    h.send_json(h.store.stats())


# -- open-ended read access: SQL -------------------------------------------


def _scoped(h, project):
    """The project a request is confined to: the key's, else the one asked for."""
    if h.scope is not None:
        if project not in (None, "", h.scope):
            raise HTTPError(403, f"this API key is limited to the project {h.scope!r}")
        return h.scope
    return project or None


def _run_query(h, sql, params, limit, fmt, project=None):
    project = _scoped(h, project)
    if project is not None and (
        not isinstance(project, str) or not h.store.project_exists(project)
    ):
        raise HTTPError(400, "no such project; SELECT name FROM projects lists them")
    try:
        result = h.store.query(sql, params, limit, project=project)
    except QueryError as e:
        raise HTTPError(400, str(e))
    if fmt == "csv":
        out = io.StringIO()
        w = csv.writer(out, lineterminator="\n")
        w.writerow(result["columns"])
        w.writerows(result["rows"])
        headers = [("X-Truncated", "1")] if result["truncated"] else []
        return h.send_body(200, out.getvalue().encode(), "text/csv; charset=utf-8", headers)
    if fmt not in (None, "json"):
        raise HTTPError(400, "format must be json or csv")
    h.send_json(result)


@route("GET", "/api/query/schema")
def query_schema(h):
    h.send_json(describe_query())


@route("GET", "/api/query")
def query_get(h):
    if h.arg("sql") is None:
        return h.send_json(describe_query())
    _run_query(h, h.arg("sql"), None, h.arg("limit"), h.arg("format"), h.arg("project"))


@route("POST", "/api/query")
def query_post(h):
    body = h.read_json()
    _run_query(
        h, body.get("sql"), body.get("params"), body.get("limit"),
        body.get("format") or h.arg("format"), body.get("project"),
    )


# -- the built-in agent ------------------------------------------------------


@route("GET", "/api/agent/config")
def agent_config(h):
    public = agent.public_config(h.store)
    # Everyone may know whether the assistant is usable; its setup is for admins.
    h.send_json(public if h.access == "admin" else {"ready": public["ready"]})


@route("PUT", "/api/agent/config", need="admin")
def agent_config_update(h):
    try:
        agent.update_config(h.store, h.read_json())
    except agent.AgentError as e:
        raise HTTPError(400, str(e))
    h.send_json(agent.public_config(h.store))


@route("GET", "/api/agent/models", need="admin")
def agent_models(h):
    try:
        models = llm.list_models(agent.load_config(h.store)["llm"])
    except llm.LLMError as e:
        raise HTTPError(502, str(e))
    h.send_json({"models": models})


@route("GET", "/api/chats")
def chats(h):
    found = h.store.list_chats()
    if h.scope is not None:
        found = [c for c in found if c["project"] == h.scope]
    h.send_json({"chats": found})


@route("GET", "/api/chats/<chat_id>")
def chat_get(h, chat_id):
    chat = _chat(h, chat_id)
    h.send_json({
        "id": chat["id"], "title": chat["title"], "project": chat["project"],
        "usage": chat["usage"],
        "messages": agent.transcript(chat["messages"]),
    })


@route("DELETE", "/api/chats/<chat_id>", need="write")
def chat_delete(h, chat_id):
    h.store.delete_chat(_chat(h, chat_id)["id"])
    h.send_json({"ok": True})


def _chat(h, chat_id):
    chat = h.store.get_chat(_int_id(chat_id))
    if h.scope is not None and chat["project"] != h.scope:
        raise HTTPError(404, "no such conversation")
    return chat


def _int_id(value):
    try:
        return int(value)
    except ValueError:
        raise HTTPError(404, "not found")


@route("POST", "/api/chat")
def chat_post(h):
    """Send a message to the agent. The response is newline-delimited JSON
    events: chat, text, tool_call, tool_result, notice, error, done."""
    body = h.read_json()
    text = body.get("message")
    if not isinstance(text, str) or not text.strip():
        raise HTTPError(400, "message is required")
    if len(text) > 20_000:
        raise HTTPError(400, "message is too long")
    text = text.strip()
    if body.get("chat_id") is not None:
        chat = _chat(h, str(body["chat_id"]))
    else:
        # A new conversation is confined to one project for its whole life:
        # the one asked for, else the one on screen, else all projects.
        project = body.get("project")
        if project is None and "project" not in body:
            project = agent.page_project(h.store, body.get("context"))
        project = _scoped(h, project)
        if project is not None and (
            not isinstance(project, str) or not h.store.project_exists(project)
        ):
            raise HTTPError(400, "no such project")
        chat = h.store.get_chat(h.store.create_chat(text.split("\n")[0][:80], project))
    if not h.server.agent_slots.acquire(blocking=False):
        raise HTTPError(429, "the agent is busy with other questions; try again in a moment")
    try:
        h.start_stream()
        connected = True

        def emit(event):
            nonlocal connected
            if connected:
                try:
                    h.send_event(event)
                except (BrokenPipeError, ConnectionError, socket.timeout):
                    connected = False  # finish the turn anyway so it is saved

        emit({"type": "chat", "id": chat["id"], "title": chat["title"], "project": chat["project"]})
        try:
            agent.run_turn(h.store, chat, text, body.get("context"), emit)
        except (agent.AgentError, llm.LLMError) as e:
            emit({"type": "error", "text": str(e)})
        except Exception as e:
            h.log_error("agent turn failed: %r", e)
            emit({"type": "error", "text": "the agent hit an internal error"})
        finally:
            h.store.save_chat(chat["id"], chat["messages"], chat.get("usage") or {})
        emit({"type": "done", "usage": chat.get("usage") or {}})
    finally:
        h.server.agent_slots.release()


# -- Model Context Protocol ----------------------------------------------------


@route("POST", "/mcp")
def mcp_post(h):
    raw = b"".join(h.iter_body(MAX_JSON_BODY))
    try:
        payload = json.loads(raw)
    except ValueError:
        return h.send_json(
            {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}},
            400,
        )
    reply = mcp.handle(h.store, payload, h.scope)
    if reply is None:
        return h.send_body(202, b"", "application/json")
    h.send_json(reply)


@route("GET", "/mcp")
def mcp_get(h):
    # No server-initiated messages, so there is no event stream to open.
    h.send_body(405, b"", "application/json", [("Allow", "POST")])


# -- server ----------------------------------------------------------------


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128

    def __init__(self, config, store=None):
        self.config = config
        self.store = store or Store(config.data_dir, secret=config.secret)
        agent.encrypt_stored_secrets(self.store)
        self.static = Static(WEB_DIR)
        self.hub = live.Hub()
        self._stop = threading.Event()
        self.agent_slots = threading.BoundedSemaphore(2)  # agent turns at once
        if ":" in config.host:
            self.address_family = socket.AF_INET6
        super().__init__((config.host, config.port), Handler)
        self._janitor = threading.Thread(target=self._watch_runs, daemon=True)
        self._janitor.start()

    def _watch_runs(self):
        while not self._stop.wait(30):
            try:
                self.store.mark_stalled(self.config.stale_after * 1000)
            except Exception:
                pass

    def handle_error(self, request, client_address):
        if self.config.verbose:
            super().handle_error(request, client_address)

    def close(self):
        self._stop.set()
        self.hub.close()
        self.server_close()
        self.store.close()


def make_server(config, store=None):
    # Connection threads mostly sit idle on keep-alive; small stacks keep a
    # busy server's footprint low on memory-constrained boards.
    try:
        threading.stack_size(512 * 1024)
    except (ValueError, RuntimeError):
        pass
    return Server(config, store)
