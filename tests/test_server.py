"""The server on its own, driven over plain HTTP."""

import http.client
import json
import os
import subprocess
import sys
from urllib.parse import urlsplit

import urllib.error

import pytest

from mini_mlop_server import store as store_module

from conftest import Api


def metric_lines(n, name="loss", start=0):
    return [
        {"time": 1_700_000_000_000 + i, "step": i, "data": {name: float(i)}}
        for i in range(start, start + n)
    ]


# -- authentication ----------------------------------------------------------


def test_health_is_public(server):
    status, body = Api(server.url).get("/api/health")
    assert status == 200 and body["status"] == "ok" and body["auth"] is True


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/api/projects"),
        ("GET", "/api/runs/1"),
        ("GET", "/api/files/1"),
        ("GET", "/api/keys"),
        ("POST", "/api/runs/create"),
        ("POST", "/api/runs/1/resume"),
        ("POST", "/ingest/metrics"),
        ("POST", "/files"),
        ("PUT", "/api/files/1"),
        ("DELETE", "/api/runs/1"),
    ],
)
def test_everything_else_needs_a_key(server, method, path):
    body = b"{}" if method in ("POST", "PUT") else None
    for key in (None, "mini_mlop_not-a-real-key"):
        status, _ = Api(server.url).request(method, path, body, key=key)
        assert status == 401, (method, path, key)


def test_keys_are_stored_hashed(server):
    with open(server.store.path, "rb") as f:
        assert server.key.encode() not in f.read()


def test_browser_session_cookie(server):
    anon = Api(server.url)
    status, _, headers = anon.request("POST", "/api/login", {"key": "nope"}, raw=True)
    assert status == 401 and "Set-Cookie" not in headers

    status, _, headers = anon.request("POST", "/api/login", {"key": server.key}, raw=True)
    assert status == 200
    cookie = headers["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie
    session = {"Cookie": cookie.split(";")[0]}

    status, me = anon.get("/api/me", headers=session)
    assert status == 200 and me["key"] == "test"

    # a page on another site cannot use the cookie to write
    status, _ = anon.post(
        "/api/keys", {"name": "x"}, headers={**session, "Origin": "http://evil.example"}
    )
    assert status == 403
    own = {**session, "Origin": server.url}
    assert anon.post("/api/keys", {"name": "x"}, headers=own)[0] == 200


def test_key_management(api, server):
    _, made = api.post("/api/keys", {"name": "laptop"})
    assert made["key"].startswith("mini_mlop_")
    assert Api(server.url, made["key"]).get("/api/projects")[0] == 200

    _, listing = api.get("/api/keys")
    assert [k["name"] for k in listing["keys"]] == ["test", "laptop"]
    assert all("key" not in k and "hash" not in k for k in listing["keys"])

    assert api.delete(f"/api/keys/{listing['current']}")[0] == 400  # not your own
    assert api.delete(f"/api/keys/{made['id']}")[0] == 200
    assert Api(server.url, made["key"]).get("/api/projects")[0] == 401


def test_no_auth_mode(open_server):
    anon = Api(open_server.url)
    assert anon.get("/api/health")[1]["auth"] is False
    run_id = anon.new_run()
    assert anon.ingest("metrics", run_id, metric_lines(3))[1] == {"ingested": 3}


# -- ingest ------------------------------------------------------------------


def test_metrics_ingest_and_read(api):
    run_id = api.new_run(config=json.dumps({"lr": 0.1}))
    assert api.ingest("metrics", run_id, metric_lines(50))[1] == {"ingested": 50}
    _, m = api.get(f"/api/runs/{run_id}/metrics?name=loss&name=missing")
    assert m == {"loss": {"x": list(range(50)), "y": [float(i) for i in range(50)], "count": 50}}

    _, runs = api.get("/api/projects/proj/runs")
    assert runs["runs"][0]["config"] == {"lr": 0.1}
    assert runs["runs"][0]["metrics"] == ["loss"]


def test_resent_batches_do_not_duplicate_points(api):
    run_id = api.new_run()
    api.ingest("metrics", run_id, metric_lines(20))
    api.ingest("metrics", run_id, metric_lines(20))  # a client retry
    _, m = api.get(f"/api/runs/{run_id}/metrics?name=loss")
    assert m["loss"]["count"] == 20


def test_non_finite_values_are_dropped_not_fatal(api):
    run_id = api.new_run()
    body = b'{"time":1,"step":1,"data":{"a":NaN,"b":Infinity,"c":2.5,"d":"x","e":true}}\n'
    status, out = api.post("/ingest/metrics", body, headers={"X-Run-Id": str(run_id)})
    assert status == 200 and out == {"ingested": 1}
    _, m = api.get(f"/api/runs/{run_id}/metrics?name=a&name=c")
    assert m == {"c": {"x": [1], "y": [2.5], "count": 1}}


def test_large_series_is_downsampled_with_envelope(api):
    run_id = api.new_run()
    api.ingest("metrics", run_id, metric_lines(20_000))
    _, m = api.get(f"/api/runs/{run_id}/metrics?name=loss&points=100")
    s = m["loss"]
    assert s["count"] == 20_000
    assert 90 <= len(s["x"]) <= 100
    assert s["x"] == sorted(s["x"]) and s["x"][-1] == 19_999
    assert s["min"][0] == 0.0 and s["max"][-1] == 19_999.0
    assert all(lo <= y <= hi for lo, y, hi in zip(s["min"], s["y"], s["max"]))
    # the buckets partition the data: bucket means average back to the mean
    assert sum(s["y"]) / len(s["y"]) == pytest.approx(9999.5, rel=0.01)


def test_time_axis(api):
    run_id = api.new_run()
    lines = [{"time": 5000 + 10 * i, "step": 7, "data": {"sys/cpu": float(i)}} for i in range(5)]
    api.ingest("metrics", run_id, lines)
    _, m = api.get(f"/api/runs/{run_id}/metrics?name=sys/cpu&x=time")
    assert m["sys/cpu"]["x"] == [5000, 5010, 5020, 5030, 5040]
    assert api.get(f"/api/runs/{run_id}/metrics?name=sys/cpu&x=value")[0] == 400


def test_chunked_streaming_upload(server, api):
    """The client streams batches with chunked transfer encoding."""
    run_id = api.new_run()
    u = urlsplit(server.url)
    conn = http.client.HTTPConnection(u.hostname, u.port, timeout=10)
    lines = ("".join(json.dumps(l) + "\n" for l in metric_lines(1000))).encode()
    # split mid-line on purpose: lines must be reassembled across chunks
    chunks = [lines[i : i + 777] for i in range(0, len(lines), 777)]
    conn.request(
        "POST",
        "/ingest/metrics",
        body=iter(chunks),
        headers={"Authorization": f"Bearer {server.key}", "X-Run-Id": str(run_id)},
        encode_chunked=True,
    )
    r = conn.getresponse()
    assert r.status == 200 and json.loads(r.read()) == {"ingested": 1000}
    # and the connection is still usable afterwards (keep-alive)
    conn.request("GET", "/api/health")
    assert conn.getresponse().status == 200
    conn.close()


@pytest.mark.parametrize(
    "body",
    [b"not json\n", b'{"time":1,"step":1}\n', b'{"time":"x","step":1,"data":{}}\n', b"[1,2]\n"],
)
def test_bad_ingest_is_a_400(api, body):
    run_id = api.new_run()
    status, out = api.post("/ingest/metrics", body, headers={"X-Run-Id": str(run_id)})
    assert status == 400 and "error" in out


def test_unknown_run_is_a_404(api):
    assert api.ingest("metrics", 999, metric_lines(1))[0] == 404
    assert api.get("/api/runs/999")[0] == 404
    assert api.post("/ingest/metrics", b"{}\n")[0] == 400  # no run id at all


def test_logs_and_structured_data(api):
    run_id = api.new_run()
    api.ingest(
        "logs",
        run_id,
        [{"time": i, "message": f"line {i}", "lineNumber": i, "logType": "INFO"} for i in range(30)],
    )
    _, tail = api.get(f"/api/runs/{run_id}/logs?limit=10")
    assert [l["message"] for l in tail["lines"]] == [f"line {i}" for i in range(20, 30)]
    _, more = api.get(f"/api/runs/{run_id}/logs?after={tail['lines'][-1]['id']}")
    assert more["lines"] == []

    api.post("/api/runs/logName/add", {"runId": run_id, "logName": ["h"], "logType": "HISTOGRAM"})
    api.ingest(
        "data",
        run_id,
        [
            {"time": i, "step": i, "logName": "h", "dataType": "HISTOGRAM",
             "data": json.dumps({"freq": [i], "bins": {"min": 0, "max": 1, "num": 1}})}
            for i in range(200)
        ],
    )
    _, h = api.get(f"/api/runs/{run_id}/data?name=h&limit=10")
    assert h["kind"] == "HISTOGRAM" and h["total"] == 200
    steps = [e["step"] for e in h["entries"]]
    assert len(steps) == 10 and steps[0] == 0 and steps[-1] == 199
    assert all("data" in e and "id" in e for e in h["entries"])  # no budget: every body

    # A budget fills bodies newest first; the newest always comes, even alone over budget.
    _, h = api.get(f"/api/runs/{run_id}/data?name=h&limit=10&budget=1")
    with_body = [e["step"] for e in h["entries"] if "data" in e]
    assert with_body == [199]
    _, h = api.get(f"/api/runs/{run_id}/data?name=h&limit=10&budget=100000")
    assert all("data" in e for e in h["entries"])

    # `after` skips bodies the caller already has; `entry` fetches one.
    newest = h["entries"][-1]["id"]
    _, h = api.get(f"/api/runs/{run_id}/data?name=h&limit=10&after={newest}")
    assert len(h["entries"]) == 10 and not any("data" in e for e in h["entries"])
    first = h["entries"][0]
    _, one = api.get(f"/api/runs/{run_id}/data?name=h&entry={first['id']}")
    assert one["entry"]["step"] == 0 and one["entry"]["data"]["freq"] == [0]
    status, _ = api.get(f"/api/runs/{run_id}/data?name=h&entry=999999")
    assert status == 404


# -- files -------------------------------------------------------------------


def upload(api, run_id, name="shot.png", content=b"\x89PNG fake", log_name="img", ext="png"):
    status, urls = api.post(
        "/files",
        {"files": [{"fileName": name, "fileSize": len(content), "fileType": ext,
                    "logName": log_name, "step": 3, "time": 1}]},
        headers={"X-Run-Id": str(run_id)},
    )
    assert status == 200, urls
    path = urls[log_name][0][name]
    status, _ = api.request("PUT", path, content, headers={"Content-Type": "image/png"})
    assert status == 200
    return path


def test_file_upload_download_and_range(api, server):
    run_id = api.new_run()
    path = upload(api, run_id, content=b"0123456789")
    status, body, headers = api.get(path, raw=True)
    assert (status, body) == (200, b"0123456789")
    assert headers["Content-Type"] == "image/png"
    assert "sandbox" in headers["Content-Security-Policy"]

    status, body, headers = api.get(path, raw=True, headers={"Range": "bytes=2-5"})
    assert (status, body) == (206, b"2345")
    assert headers["Content-Range"] == "bytes 2-5/10"
    status, body, _ = api.get(path, raw=True, headers={"Range": "bytes=-3"})
    assert (status, body) == (206, b"789")

    _, listing = api.get(f"/api/runs/{run_id}/files?name=img")
    assert listing["kind"] == "IMAGE"
    assert listing["files"][0]["size"] == 10 and listing["files"][0]["step"] == 3


def test_uploaded_html_is_never_served_as_a_page(api):
    run_id = api.new_run()
    path = upload(api, run_id, name="x.html", content=b"<script>alert(1)</script>",
                  log_name="art", ext="html")
    _, _, headers = api.get(path, raw=True)
    assert headers["Content-Disposition"].startswith("attachment")
    assert headers["X-Content-Type-Options"] == "nosniff"


def test_file_names_cannot_escape_the_data_directory(api, server):
    run_id = api.new_run()
    upload(api, run_id, name="../../../../etc/evil.png", log_name="../../up", ext="../../sh")
    stored = []
    for root, _, names in os.walk(server.store.dir):
        stored += [os.path.join(root, n) for n in names]
    inside = os.path.join(server.store.files_dir, str(run_id))
    blobs = [p for p in stored if not os.path.basename(p).startswith(("mini-mlop.db", "secret."))]
    assert blobs and all(os.path.dirname(p) == inside for p in blobs)
    assert all(os.path.basename(p).split(".")[0].isdigit() for p in blobs)


def test_upload_size_limit(tmp_path):
    from conftest import _serve

    server, thread = _serve(tmp_path, max_upload_mb=1)
    try:
        api = Api(f"http://127.0.0.1:{server.server_address[1]}", server.store.create_key("k")["key"])
        run_id = api.new_run()
        _, urls = api.post(
            "/files",
            {"files": [{"fileName": "big.bin", "fileSize": 1, "fileType": "bin", "logName": "a"}]},
            headers={"X-Run-Id": str(run_id)},
        )
        # The server answers 413 and hangs up without reading the body, so a
        # client still sending may see the reset instead of the status.
        try:
            status, _ = api.request("PUT", urls["a"][0]["big.bin"], b"x" * (2 * 2**20))
            assert status == 413
        except (urllib.error.URLError, ConnectionError):
            pass
        assert api.get(f"/api/runs/{run_id}/files?name=a")[1]["files"] == []
    finally:
        server.shutdown()
        thread.join()
        server.close()


# -- run lifecycle -----------------------------------------------------------


def test_status_updates_and_cancel(api):
    run_id = api.new_run()
    assert api.get(f"/api/runs/{run_id}")[1]["status"] == "RUNNING"
    assert api.post("/api/runs/trigger", {"runId": run_id})[1] == {"status": "RUNNING"}

    api.post(f"/api/runs/{run_id}/stop")
    assert api.post("/api/runs/trigger", {"runId": run_id})[1] == {"status": "CANCELLED"}
    # the client reporting its exit does not overwrite the cancellation
    api.post("/api/runs/status/update", {"runId": run_id, "status": "COMPLETED"})
    info = api.get(f"/api/runs/{run_id}")[1]
    assert info["status"] == "CANCELLED" and info["finished_at"]

    assert api.post("/api/runs/status/update", {"runId": run_id, "status": "BOGUS"})[0] == 400


def test_stalled_runs_fail_and_recover(api, server, monkeypatch):
    run_id = api.new_run()
    assert server.store.mark_stalled(older_than_ms=60_000) == 0  # fresh heartbeat
    assert server.store.mark_stalled(older_than_ms=-1) == 1
    info = api.get(f"/api/runs/{run_id}")[1]
    assert info["status"] == "FAILED" and info["stalled"] == 1

    # the client was only asleep: its next heartbeat revives the run
    monkeypatch.setattr(store_module, "HEARTBEAT_WRITE_INTERVAL_MS", 0)
    assert api.post("/api/runs/trigger", {"runId": run_id})[1] == {"status": "RUNNING"}
    info = api.get(f"/api/runs/{run_id}")[1]
    assert info["status"] == "RUNNING" and info["stalled"] == 0 and info["finished_at"] is None


def test_delete_run_and_project_remove_everything(api, server):
    keep = api.new_run(project="keep")
    api.ingest("metrics", keep, metric_lines(5))
    gone = [api.new_run(project="gone", name=f"r{i}") for i in range(2)]
    for run_id in gone:
        api.ingest("metrics", run_id, metric_lines(100))
        api.ingest("logs", run_id, [{"time": 1, "message": "m", "logType": "INFO"}])
        upload(api, run_id)
    run_dir = os.path.join(server.store.files_dir, str(gone[0]))
    assert os.listdir(run_dir)

    assert api.delete(f"/api/runs/{gone[0]}")[0] == 200
    assert not os.path.exists(run_dir)
    assert api.get(f"/api/runs/{gone[0]}")[0] == 404
    assert api.ingest("metrics", gone[0], metric_lines(1))[0] == 404

    assert api.delete("/api/projects/gone")[1] == {"deleted_runs": 1}
    assert [p["name"] for p in api.get("/api/projects")[1]["projects"]] == ["keep"]
    counts = {
        t: server.store._w.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
        for t in ("runs", "series", "metrics", "logs", "files")
    }
    assert counts == {"runs": 1, "series": 1, "metrics": 5, "logs": 0, "files": 0}


def test_data_survives_a_restart(tmp_path):
    from conftest import _serve

    server, thread = _serve(tmp_path)
    key = server.store.create_key("k")["key"]
    api = Api(f"http://127.0.0.1:{server.server_address[1]}", key)
    run_id = api.new_run()
    api.ingest("metrics", run_id, metric_lines(10))
    server.shutdown(); thread.join(); server.close()

    server, thread = _serve(tmp_path)
    try:
        api = Api(f"http://127.0.0.1:{server.server_address[1]}", key)
        assert api.get(f"/api/runs/{run_id}/metrics?name=loss")[1]["loss"]["count"] == 10
    finally:
        server.shutdown(); thread.join(); server.close()


# -- web UI and CLI ----------------------------------------------------------


def test_web_ui_is_served(server):
    anon = Api(server.url)
    status, body, headers = anon.get("/", raw=True)
    assert status == 200 and b"app.js" in body
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    for asset in ("/app.js", "/chart.js", "/style.css", "/favicon.svg"):
        assert anon.get(asset, raw=True)[0] == 200, asset
    etag = anon.get("/app.js", raw=True)[2]["ETag"]
    assert anon.get("/app.js", raw=True, headers={"If-None-Match": etag})[0] == 304
    assert anon.get("/../store.py", raw=True)[0] == 404
    assert anon.get("/%2e%2e/store.py", raw=True)[0] == 404


def test_events_stream_what_a_run_logs(server, api):
    import socket
    import time
    from urllib.parse import urlsplit

    run_id = api.new_run(project="live", name="r1")
    other = api.new_run(project="elsewhere", name="r2")

    def listen(query, key=None):
        host, port = urlsplit(server.url).netloc.split(":")
        sock = socket.create_connection((host, int(port)), timeout=5)
        sock.sendall(f"GET /api/events?{query} HTTP/1.1\r\nHost: x\r\n"
                     f"Authorization: Bearer {key or server.key}\r\n\r\n".encode())
        f = sock.makefile("rb")
        status = f.readline()
        while f.readline() not in (b"\r\n", b""):
            pass
        return sock, f, int(status.split()[1])

    def events(f, n):
        out = []
        while len(out) < n:
            line = f.readline()
            assert line, "stream closed early"
            if line.startswith(b"data: "):
                out.append(json.loads(line[6:]))
        return out

    sock, f, status = listen(f"run={run_id}")
    assert status == 200
    psock, pf, _ = listen("project=live")
    time.sleep(0.2)  # let both subscribe

    # A first metric is a new series (the run changed) and its points.
    api.ingest("metrics", run_id, [{"time": 5, "step": 1, "data": {"loss": 0.5, "note": "text", "bad": float("nan")}}])
    api.ingest("metrics", other, [{"time": 5, "step": 1, "data": {"loss": 9}}])  # not ours
    api.ingest("metrics", run_id, [{"time": 6, "step": 2, "data": {"loss": 0.25}}])
    got = events(f, 3)
    assert [e["type"] for e in got] == ["run", "metrics", "metrics"]
    assert got[1] == {"type": "metrics", "run": run_id, "points": {"loss": [[1, 5, 0.5]]}}
    assert got[2]["points"] == {"loss": [[2, 6, 0.25]]}  # a known series: no "run" this time
    assert [e["type"] for e in events(pf, 3)] == ["run", "metrics", "metrics"]

    api.ingest("data", run_id, [{"time": 1, "step": 1, "logName": "t", "dataType": "TABLE",
                                 "data": json.dumps({"table": [[1]]})}])
    api.ingest("logs", run_id, [{"time": 1, "message": "hi", "lineNumber": 1, "logType": "INFO"}])
    api.post("/api/runs/status/update", {"runId": run_id, "status": "COMPLETED"})
    types = [e["type"] for e in events(f, 4)]
    assert types == ["run", "data", "logs", "run"]

    # The project stream hears about new runs; streams end when the reader goes.
    api.new_run(project="live", name="r3")
    assert [e["type"] for e in events(pf, 5)][-1] == "run"
    sock.close()
    psock.close()

    # Access is the API's: no key, no stream; a project key only its project.
    assert listen(f"run={run_id}", key="nope")[2] == 401
    _, made = api.post("/api/keys", {"name": "k", "access": "read", "project": "elsewhere"})
    assert listen(f"run={run_id}", key=made["key"])[2] == 404
    assert listen("project=live", key=made["key"])[2] == 404
    assert listen("", key=made["key"])[2] == 400


def test_page_carries_the_data_its_view_asks_for(server, api):
    import re

    run_id = api.new_run(project="boot", name="r1")
    api.ingest("metrics", run_id, [{"time": i, "step": i, "data": {"loss": 1.0 / (i + 1), "sys/cpu": 5}}
                                   for i in range(20)])
    api.ingest("data", run_id, [{"time": 1, "step": 1, "logName": "t", "dataType": "TABLE",
                                 "data": json.dumps({"table": [["</script><b>x"]]})}])

    def boot(path, key="default"):
        status, body, _ = api.get(path, raw=True, key=key)
        assert status == 200
        raw = re.search(rb'<script type="application/json" id="boot">(.*?)</script>', body, re.S).group(1)
        assert b"</script" not in raw and b"<b>" not in raw  # logged text cannot break out
        return json.loads(raw)

    # Each answer is exactly what the API would have said.
    b = boot(f"/runs/{run_id}")
    assert b["/api/me"]["access"] == "admin"
    assert b[f"/api/runs/{run_id}"] == api.get(f"/api/runs/{run_id}")[1]
    table = f"/api/runs/{run_id}/data?name=t&limit=64&budget=262144&after=0"
    assert b[table] == api.get(table)[1]
    assert b[table]["entries"][0]["data"]["table"] == [["</script><b>x"]]
    (seed,) = b["#series"]
    assert (seed["run"], seed["axis"], seed["points"]) == (run_id, "step", 600)
    assert list(seed["data"]) == ["loss"] and seed["data"]["loss"]["count"] == 20
    assert seed["of"]["status"] == "RUNNING"
    (seed,) = boot(f"/runs/{run_id}/system")["#series"]
    assert seed["axis"] == "time" and list(seed["data"]) == ["sys/cpu"]
    assert "/api/projects" in boot("/")
    b = boot("/projects/boot")
    assert b["/api/projects/boot/runs"]["total"] == 1 and b["#series"][0]["points"] == 400

    # Nothing is given away: no key, no data; a project key gets only its project.
    assert boot(f"/runs/{run_id}", key=None) == {}
    _, other = api.post("/api/keys", {"name": "elsewhere", "access": "read", "project": "other"})
    b = boot(f"/runs/{run_id}", key=other["key"])
    assert list(b) == ["/api/me"] and b["/api/me"]["project"] == "other"


def test_pages_have_addresses_and_assets_cache_forever(server):
    import re

    anon = Api(server.url)
    # Every view's address answers with the page, which is never cached.
    for path in ("/", "/projects/demo", "/runs/3", "/runs/3/system", "/settings", "/query"):
        status, body, headers = anon.get(path, raw=True)
        assert status == 200 and b'id="boot"' in body, path
        assert headers["Cache-Control"] == "no-store"
    assert anon.get("/runs/nope", raw=True)[0] == 404
    # The page names its assets under a build hash; those never change, so
    # they may be kept forever.
    _, body, _ = anon.get("/", raw=True)
    assets = set(re.findall(rb'"(/assets/[0-9a-f]{12}/[\w.]+)"', body))
    assert {a.rsplit(b"/", 1)[1] for a in assets} >= {b"app.js", b"style.css", b"chart.js"}
    for asset in assets:
        status, _, headers = anon.get(asset.decode(), raw=True)
        assert status == 200 and "immutable" in headers["Cache-Control"], asset
    assert b"{{" not in body


@pytest.mark.skipif(sys.version_info < (3, 10), reason="needs sys.stdlib_module_names")
def test_server_imports_nothing_but_the_standard_library():
    code = (
        "import sys, mini_mlop_server.app, mini_mlop_server.__main__\n"
        "std = set(sys.stdlib_module_names) | {'mini_mlop_server', 'sitecustomize', 'usercustomize'}\n"
        "print(sorted({m.split('.')[0] for m in sys.modules} - std))"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    extra = [m for m in eval(out.stdout) if not m.startswith("_")]
    assert extra == [], f"server pulled in third-party modules: {extra}"


def test_cli_key_commands(tmp_path):
    def cli(*args):
        return subprocess.run(
            [sys.executable, "-m", "mini_mlop_server", "--data", str(tmp_path), "keys", *args],
            capture_output=True, text=True, check=True,
        )

    key = cli("create", "ci").stdout.strip()
    assert key.startswith("mini_mlop_")
    assert "ci" in cli("list").stdout and key not in cli("list").stdout
    cli("revoke", "1")
    assert "no keys yet" in cli("list").stdout


# -- resume & step rewind ----------------------------------------------------


def upload_at_step(api, run_id, step, name="shot.png", content=b"\x89PNG fake", log_name="img", ext="png"):
    status, urls = api.post(
        "/files",
        {"files": [{"fileName": name, "fileSize": len(content), "fileType": ext,
                    "logName": log_name, "step": step, "time": 1000 + step}]},
        headers={"X-Run-Id": str(run_id)},
    )
    assert status == 200, urls
    path = urls[log_name][0][name]
    status, _ = api.request("PUT", path, content, headers={"Content-Type": "image/png"})
    assert status == 200
    return path, int(path.rsplit("/", 1)[1])


@pytest.mark.parametrize("prior", ["COMPLETED", "FAILED", "TERMINATED", "CANCELLED", "STALLED", "RUNNING"])
def test_resume_from_every_status(api, server, prior):
    run_id = api.new_run(project="proj", name="orig", config={"lr": 1e-3})
    if prior == "STALLED":
        assert server.store.mark_stalled(older_than_ms=-1) == 1
    elif prior == "CANCELLED":
        api.post(f"/api/runs/{run_id}/stop")
    elif prior != "RUNNING":
        api.post(
            "/api/runs/status/update",
            {"runId": run_id, "status": prior, "statusMetadata": json.dumps({"message": "boom"})},
        )

    status, res = api.post(
        "/api/runs/create",
        {"projectName": "proj", "runName": "ignored-name", "runId": run_id, "resume": "must"},
    )
    assert status == 200, res
    assert res["runId"] == run_id and res["resumed"] is True
    assert res["runName"] == "orig" and res["projectName"] == "proj"

    info = api.get(f"/api/runs/{run_id}")[1]
    assert info["status"] == "RUNNING"
    assert info["stalled"] == 0
    assert info["finished_at"] is None
    assert info["status_meta"] is None
    assert info["name"] == "orig"
    assert len(info["resumes"]) == 1
    assert info["resumes"][0]["previous_status"] == prior

    # Finishing after resuming a CANCELLED run records COMPLETED cleanly.
    api.post("/api/runs/status/update", {"runId": run_id, "status": "COMPLETED"})
    assert api.get(f"/api/runs/{run_id}")[1]["status"] == "COMPLETED"


def test_resume_modes_and_client_id(api):
    # resume="allow" with a caller-chosen string id creates on first call, resumes on second.
    status, first = api.post(
        "/api/runs/create",
        {"projectName": "proj", "runName": "exp", "runId": "ckpt-exp-1", "resume": "allow",
         "config": {"lr": 0.01, "batch": 32}},
    )
    assert status == 200 and first["resumed"] is False and first["clientId"] == "ckpt-exp-1"
    run_id = first["runId"]

    # resume="never" (or omitted) rejects reusing an existing client_id or numeric id with 409.
    assert api.post(
        "/api/runs/create",
        {"projectName": "proj", "runName": "dup", "runId": "ckpt-exp-1"},
    )[0] == 409
    assert api.post(
        "/api/runs/create",
        {"projectName": "proj", "runName": "dup", "runId": run_id, "resume": "never"},
    )[0] == 409

    # resume="allow" reattaches to the same run and merges updated config with diff.
    status, second = api.post(
        "/api/runs/create",
        {"projectName": "proj", "runName": "new-name-ignored", "runId": "ckpt-exp-1",
         "resume": "allow", "config": {"lr": 0.005, "warmup": 10}},
    )
    assert status == 200 and second["runId"] == run_id and second["resumed"] is True
    assert second["runName"] == "exp"
    info = api.get(f"/api/runs/{run_id}")[1]
    assert info["client_id"] == "ckpt-exp-1"
    assert info["config"] == {"lr": 0.005, "batch": 32, "warmup": 10}
    assert info["resumes"][-1]["config_diff"] == {
        "lr": {"from": 0.01, "to": 0.005},
        "warmup": {"from": None, "to": 10},
    }

    # Same string client_id in another project is independent.
    status, other = api.post(
        "/api/runs/create",
        {"projectName": "other", "runName": "exp", "runId": "ckpt-exp-1", "resume": "allow"},
    )
    assert status == 200 and other["resumed"] is False and other["runId"] != run_id

    # resume="must" without an existing run is 404; wrong project for numeric id is 400.
    assert api.post(
        "/api/runs/create",
        {"projectName": "proj", "runName": "x", "runId": "missing", "resume": "must"},
    )[0] == 404
    assert api.post(
        "/api/runs/create",
        {"projectName": "other", "runName": "x", "runId": run_id, "resume": "must"},
    )[0] == 400

    # Numeric string id works without projectName for an unbound key.
    status, by_str = api.post(
        "/api/runs/create", {"runId": str(run_id), "resume": "must"}
    )
    assert status == 200 and by_str["runId"] == run_id and by_str["projectName"] == "proj"

    # Validation errors return 400.
    assert api.post("/api/runs/create", {"projectName": "proj", "runName": "x", "resume": "bogus"})[0] == 400
    assert api.post("/api/runs/create", {"projectName": "proj", "runName": "x", "resume": "must"})[0] == 400
    assert api.post("/api/runs/create", {"projectName": "proj", "runName": "x", "runId": run_id, "resumeStep": 5})[0] == 400
    assert api.post("/api/runs/create", {"projectName": "proj", "runName": "x", "runId": run_id, "resume": "must", "resumeStep": -1})[0] == 400
    assert api.post("/api/runs/create", {"projectName": "proj", "runName": "x", "runId": 99999})[0] == 400


def test_atomic_rewind_metrics_data_files_and_sys(api, server):
    run_id = api.new_run(project="ckpt", name="train")
    # Log steps 1..80 of train/loss, a late-only series at step 78, and sys/cpu points.
    api.ingest(
        "metrics",
        run_id,
        [
            {"time": 1000 + s, "step": s, "data": {"train/loss": 100.0 - s, "sys/cpu": float(s)}}
            for s in range(1, 81)
        ]
        + [{"time": 2000, "step": 78, "data": {"late/only": 9.0}}],
    )
    # Structured data at steps 75 and 78, plus a late-only table at step 79.
    api.ingest(
        "data",
        run_id,
        [
            {"time": 1075, "step": 75, "logName": "eval/table", "dataType": "TABLE",
             "data": json.dumps({"table": [[75]]})},
            {"time": 1078, "step": 78, "logName": "eval/table", "dataType": "TABLE",
             "data": json.dumps({"table": [[78]]})},
            {"time": 1079, "step": 79, "logName": "eval/late", "dataType": "TABLE",
             "data": json.dumps({"table": [[79]]})},
        ],
    )
    # Files at step 75 (keep) and step 78 (delete from DB + disk), plus a late-only file series.
    keep_url, keep_fid = upload_at_step(api, run_id, 75, name="s75.png", content=b"\x89PNG75", log_name="samples")
    drop_url, drop_fid = upload_at_step(api, run_id, 78, name="s78.png", content=b"\x89PNG78", log_name="samples")
    _, late_fid = upload_at_step(api, run_id, 80, name="s80.png", content=b"\x89PNG80", log_name="late/img")
    keep_path = server.store.file_path(run_id, keep_fid, "png")
    drop_path = server.store.file_path(run_id, drop_fid, "png")
    late_path = server.store.file_path(run_id, late_fid, "png")
    assert os.path.exists(keep_path) and os.path.exists(drop_path) and os.path.exists(late_path)

    api.ingest("logs", run_id, [{"time": 1080, "message": "OOM at step 80", "logType": "ERROR"}])
    api.post("/api/runs/status/update", {"runId": run_id, "status": "FAILED"})

    # Resume via dedicated endpoint with rewind to step 75.
    status, res = api.post(f"/api/runs/{run_id}/resume", {"resumeStep": 75})
    assert status == 200, res
    assert res["resumed"] is True and res["rewindStep"] == 75 and res["lastStep"] == 75
    assert res["rewound"] == {"metrics": 6, "data": 2, "files": 2}

    # Metrics <= 75 kept, > 75 deleted; sys/* preserved continuously.
    m = api.get(f"/api/runs/{run_id}/metrics?name=train/loss&name=late/only&name=sys/cpu&x=step")[1]
    assert m["train/loss"]["x"] == list(range(1, 76))
    assert "late/only" not in m
    sys_m = api.get(f"/api/runs/{run_id}/metrics?name=sys/cpu&x=time")[1]
    assert sys_m["sys/cpu"]["count"] == 80

    # Data <= 75 kept, > 75 deleted; late-only series pruned.
    tbl = api.get(f"/api/runs/{run_id}/data?name=eval/table")[1]
    assert [e["step"] for e in tbl["entries"]] == [75]
    assert api.get(f"/api/runs/{run_id}/data?name=eval/late")[0] == 404

    # Files <= 75 kept on DB + disk; > 75 removed from DB + disk.
    files = api.get(f"/api/runs/{run_id}/files?name=samples")[1]["files"]
    assert [f["step"] for f in files] == [75]
    assert api.get(keep_url, raw=True)[0] == 200
    assert api.get(drop_url, raw=True)[0] == 404
    assert os.path.exists(keep_path)
    assert not os.path.exists(drop_path)
    assert not os.path.exists(late_path)

    # Empty post-checkpoint series pruned from run metadata.
    info = api.get(f"/api/runs/{run_id}")[1]
    series_names = {s["name"] for s in info["series"]}
    assert {"train/loss", "sys/cpu", "eval/table", "samples"} <= series_names
    assert not ({"late/only", "eval/late", "late/img"} & series_names)

    # Logs remain append-only with a resume marker appended.
    logs = [l["message"] for l in api.get(f"/api/runs/{run_id}/logs")[1]["lines"]]
    assert logs[0] == "OOM at step 80"
    assert any("run resumed" in msg and "rewound to step 75" in msg for msg in logs)

    # Re-logging steps 76..80 produces a single clean trajectory.
    api.ingest(
        "metrics",
        run_id,
        [{"time": 5000 + s, "step": s, "data": {"train/loss": 200.0 + s}} for s in range(76, 81)],
    )
    m2 = api.get(f"/api/runs/{run_id}/metrics?name=train/loss")[1]["train/loss"]
    assert m2["x"] == list(range(1, 81)) and m2["count"] == 80
    assert m2["y"][74] == 25.0 and m2["y"][75] == 276.0 and m2["y"][79] == 280.0


def test_idempotent_step_overwrite_for_non_sys_metrics(api):
    run_id = api.new_run()
    # Log steps 1..10 at t=1000..1010, and sys/cpu at step=5 with multiple timestamps.
    api.ingest(
        "metrics",
        run_id,
        [{"time": 1000 + s, "step": s, "data": {"loss": float(s)}} for s in range(1, 11)]
        + [{"time": 2000 + i, "step": 5, "data": {"sys/cpu": float(i)}} for i in range(4)],
    )
    # Re-log steps 8..12 at newer timestamps (e.g. resumed without explicit rewind_step).
    api.ingest(
        "metrics",
        run_id,
        [{"time": 9000 + s, "step": s, "data": {"loss": float(s) * 10}} for s in range(8, 13)]
        + [{"time": 9500, "step": 5, "data": {"sys/cpu": 99.0}}],
    )
    m = api.get(f"/api/runs/{run_id}/metrics?name=loss")[1]["loss"]
    assert m["x"] == list(range(1, 13))
    assert m["count"] == 12
    assert m["y"] == [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 80.0, 90.0, 100.0, 110.0, 120.0]
    # sys/* stays time-indexed: all 5 timestamps at step 5 survive.
    sys_m = api.get(f"/api/runs/{run_id}/metrics?name=sys/cpu&x=time")[1]["sys/cpu"]
    assert sys_m["count"] == 5 and sys_m["y"][-1] == 99.0


def test_rewind_and_resume_broadcast_live_events(server, api):
    import socket
    import time

    run_id = api.new_run(project="live-r", name="r1")
    api.ingest("metrics", run_id, metric_lines(10, start=1))

    def listen(query):
        host, port = urlsplit(server.url).netloc.split(":")
        sock = socket.create_connection((host, int(port)), timeout=5)
        sock.sendall(
            f"GET /api/events?{query} HTTP/1.1\r\nHost: x\r\n"
            f"Authorization: Bearer {server.key}\r\n\r\n".encode()
        )
        f = sock.makefile("rb")
        status = int(f.readline().split()[1])
        while f.readline() not in (b"\r\n", b""):
            pass
        assert status == 200
        return sock, f

    def next_events(f, n):
        out = []
        while len(out) < n:
            line = f.readline()
            assert line, "stream closed early"
            if line.startswith(b"data: "):
                out.append(json.loads(line[6:]))
        return out

    rsock, rf = listen(f"run={run_id}")
    psock, pf = listen("project=live-r")
    time.sleep(0.2)
    try:
        # Resume with rewind emits a "rewind" event to both run and project watchers.
        api.post(f"/api/runs/{run_id}/resume", {"resumeStep": 5})
        assert next_events(rf, 1) == [{"type": "rewind", "run": run_id, "step": 5}]
        assert next_events(pf, 1) == [{"type": "rewind", "run": run_id, "step": 5}]

        # Resume without rewind emits "run" and "logs".
        api.post(f"/api/runs/{run_id}/resume", {})
        assert [e["type"] for e in next_events(rf, 2)] == ["run", "logs"]
        assert [e["type"] for e in next_events(pf, 2)] == ["run", "logs"]
    finally:
        rsock.close()
        psock.close()


def test_schema_v4_migrates_to_v5(tmp_path):
    import sqlite3

    data = tmp_path / "v4"
    store = store_module.Store(str(data), readers=1)
    run_id = store.create_run("proj", "old")
    store.close()

    # Roll the DB back to schema v4 (without client_id / resumes columns).
    db = sqlite3.connect(str(data / "mini-mlop.db"))
    db.executescript(
        "DROP INDEX IF EXISTS runs_by_client_id;"
        "ALTER TABLE runs DROP COLUMN client_id;"
        "ALTER TABLE runs DROP COLUMN resumes;"
        "UPDATE meta SET value = '4' WHERE key = 'schema';"
    )
    db.close()

    store = store_module.Store(str(data), readers=1)
    try:
        assert store.get_run(run_id)["resumes"] == []
        assert store.get_run(run_id)["client_id"] is None
        res = store.create_or_resume_run("proj", "old", run_id=run_id, resume="must")
        assert res["resumed"] is True
        res2 = store.create_or_resume_run("proj", "new", run_id="cid-1", resume="allow")
        assert res2["client_id"] == "cid-1" and res2["resumed"] is False
    finally:
        store.close()


def test_rewind_case_sensitive_sys_and_step_zero(api):
    run_id = api.new_run(project="case", name="r1", config={"flag": 0})
    api.ingest(
        "metrics",
        run_id,
        [
            {"time": 1000, "step": 0, "data": {"loss": 1.0, "Sys/loss": 2.0, "sys/cpu": 10.0}},
            {"time": 1001, "step": 1, "data": {"loss": 0.5, "Sys/loss": 1.5, "sys/cpu": 20.0}},
            {"time": 1002, "step": 2, "data": {"Sys/late": 9.0, "sys/cpu": 30.0}},
        ],
    )
    status, res = api.post(
        f"/api/runs/{run_id}/resume",
        {"resumeStep": 0, "config": {"flag": False}},
    )
    assert status == 200, res
    assert res["lastStep"] == 0
    assert res["rewound"] == {"metrics": 3, "data": 0, "files": 0}

    m = api.get(f"/api/runs/{run_id}/metrics?name=loss&name=Sys/loss&name=Sys/late")[1]
    assert m["loss"]["x"] == [0]
    assert m["Sys/loss"]["x"] == [0]
    assert "Sys/late" not in m
    assert api.get(f"/api/runs/{run_id}/metrics?name=sys/cpu&x=time")[1]["sys/cpu"]["count"] == 3

    info = api.get(f"/api/runs/{run_id}")[1]
    assert info["resumes"][0]["config_diff"] == {"flag": {"from": 0, "to": False}}
    assert api.get("/api/projects/case/runs")[1]["runs"][0]["resume_count"] == 1


def test_leading_zero_client_id_does_not_hijack_numeric_run_id(api):
    first = api.new_run(project="proj", name="orig")
    assert first == 1

    # "001" is a distinct string client_id, never matching numeric runs.id=1.
    status, res = api.post(
        "/api/runs/create",
        {"projectName": "proj", "runName": "padded", "runId": "001", "resume": "allow"},
    )
    assert status == 200 and res["resumed"] is False
    assert res["runId"] != first and res["clientId"] == "001"

    # A second call with "001" resumes the padded run, leaving run 1 untouched.
    status, res2 = api.post(
        "/api/runs/create",
        {"projectName": "proj", "runName": "padded", "runId": "001", "resume": "must"},
    )
    assert status == 200 and res2["resumed"] is True and res2["runId"] == res["runId"]
    assert api.get(f"/api/runs/{first}")[1]["resumes"] == []

    # resume="never" with "002" (when runs.id=2 exists) creates a new run rather than 409.
    status, res3 = api.post(
        "/api/runs/create",
        {"projectName": "proj", "runName": "padded2", "runId": "002", "resume": "never"},
    )
    assert status == 200 and res3["clientId"] == "002"

    # resume="never" without projectName returns 400 (never 409 from default project lookup).
    api.post(
        "/api/runs/create",
        {"projectName": "mini_mlop", "runName": "d", "runId": "dup-default"},
    )
    assert api.post(
        "/api/runs/create",
        {"runName": "x", "runId": "dup-default", "resume": "never"},
    )[0] == 400


def test_file_upload_after_rewind_returns_404_and_leaves_no_orphan(api, server):
    run_id = api.new_run(project="files-r", name="r1")
    # Register a file at step 10, rewind to step 5 BEFORE uploading its bytes.
    status, urls = api.post(
        "/files",
        {"files": [{"fileName": "late.bin", "fileSize": 4, "fileType": "bin",
                    "logName": "art", "step": 10, "time": 10}]},
        headers={"X-Run-Id": str(run_id)},
    )
    assert status == 200
    path = urls["art"][0]["late.bin"]
    fid = int(path.rsplit("/", 1)[1])

    assert api.post(f"/api/runs/{run_id}/resume", {"resumeStep": 5})[0] == 200
    assert api.request("PUT", path, b"abcd")[0] == 404
    assert not os.path.exists(server.store.file_path(run_id, fid, "bin"))

    # Simulate a rewind deleting the file row mid-upload (during chunk iteration).
    status, urls2 = api.post(
        "/files",
        {"files": [{"fileName": "race.bin", "fileSize": 4, "fileType": "bin",
                    "logName": "art", "step": 12, "time": 12}]},
        headers={"X-Run-Id": str(run_id)},
    )
    assert status == 200
    fid2 = int(urls2["art"][0]["race.bin"].rsplit("/", 1)[1])

    def racing_chunks():
        yield b"ab"
        server.store.resume_run(run_id, resume_step=5)
        yield b"cd"

    with pytest.raises(store_module.NotFound):
        server.store.save_file(fid2, racing_chunks())
    assert not os.path.exists(server.store.file_path(run_id, fid2, "bin"))
    assert not os.path.exists(server.store.file_path(run_id, fid2, "bin") + ".part")


def test_step_overwrite_cold_cache_and_in_batch_duplicates(tmp_path):
    store = store_module.Store(str(tmp_path / "cold"), readers=1)
    run_id = store.create_run("proj", "r1")
    # Duplicate step 2 inside a single batch keeps the latest value.
    store.ingest_metrics(
        run_id,
        [
            {"time": 100, "step": 1, "data": {"loss": 1.0}},
            {"time": 101, "step": 2, "data": {"loss": 2.0}},
            {"time": 105, "step": 2, "data": {"loss": 2.5}},
            {"time": 110, "step": 3, "data": {"loss": 3.0}},
        ],
    )
    store.close()

    # Reopen Store (cold _last_step cache) and overwrite step 2 at a newer timestamp.
    store = store_module.Store(str(tmp_path / "cold"), readers=1)
    try:
        store.ingest_metrics(
            run_id,
            [{"time": 900, "step": 2, "data": {"loss": 20.0}}],
        )
        m = store.read_metrics(run_id, ["loss"])["loss"]
        assert m == {"x": [1, 2, 3], "y": [1.0, 20.0, 3.0], "count": 3}
    finally:
        store.close()


