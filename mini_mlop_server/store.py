"""SQLite-backed storage for the mini-mlop server.

Everything the server knows lives in one directory:

    <data>/mini-mlop.db        runs, metrics, logs, structured data, file index
    <data>/files/<run>/   uploaded media and artifacts

One connection does all the writing (SQLite allows a single writer anyway),
and a small pool of read-only connections serves queries, so memory use stays
flat no matter how many clients are connected.
"""

import hashlib
import json
import math
import os
import queue
import secrets
import shutil
import sqlite3
import threading
import time
from contextlib import contextmanager

from .query import QueryEngine
from .secretbox import SecretBox

SCHEMA_VERSION = 5

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(
    key TEXT PRIMARY KEY,
    value TEXT
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS api_keys(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    hash TEXT NOT NULL UNIQUE,
    hint TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    last_used_at INTEGER,
    access TEXT NOT NULL DEFAULT 'admin',  -- admin | write | read
    project TEXT                           -- NULL = every project
);

CREATE TABLE IF NOT EXISTS projects(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS runs(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    client_id TEXT,
    status TEXT NOT NULL DEFAULT 'RUNNING',
    stalled INTEGER NOT NULL DEFAULT 0,
    config TEXT,
    system TEXT,
    settings TEXT,
    status_meta TEXT,
    graph TEXT,
    resumes TEXT,
    created_at INTEGER NOT NULL,
    heartbeat_at INTEGER NOT NULL,
    finished_at INTEGER
);
CREATE INDEX IF NOT EXISTS runs_by_project ON runs(project_id, id);
CREATE INDEX IF NOT EXISTS runs_by_status ON runs(status);

-- A series is one named thing logged by a run: a metric, a histogram, a set
-- of images... Rows in the tables below point at it by integer id, so a
-- metric point costs ~20 bytes instead of repeating project/run/name strings.
CREATE TABLE IF NOT EXISTS series(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,
    UNIQUE(run_id, name)
);

CREATE TABLE IF NOT EXISTS metrics(
    series_id INTEGER NOT NULL,
    step INTEGER NOT NULL,
    time INTEGER NOT NULL,
    value REAL NOT NULL,
    PRIMARY KEY(series_id, step, time)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS data(
    id INTEGER PRIMARY KEY,
    series_id INTEGER NOT NULL,
    step INTEGER NOT NULL,
    time INTEGER NOT NULL,
    body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS data_by_series ON data(series_id, step);

CREATE TABLE IF NOT EXISTS files(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL,
    series_id INTEGER NOT NULL,
    step INTEGER NOT NULL,
    time INTEGER NOT NULL,
    name TEXT NOT NULL,
    ext TEXT NOT NULL,
    size INTEGER NOT NULL,
    uploaded INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS files_by_series ON files(series_id, step);
CREATE INDEX IF NOT EXISTS files_by_run ON files(run_id);

CREATE TABLE IF NOT EXISTS logs(
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL,
    time INTEGER NOT NULL,
    level TEXT NOT NULL,
    message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS logs_by_run ON logs(run_id, id);

CREATE TABLE IF NOT EXISTS alerts(
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL,
    time INTEGER NOT NULL,
    level TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS alerts_by_run ON alerts(run_id, id);

-- Server-side settings, including model-provider and sandbox credentials.
-- Never readable through the query interface.
CREATE TABLE IF NOT EXISTS settings(
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
) WITHOUT ROWID;

-- Conversations with the built-in agent.
CREATE TABLE IF NOT EXISTS chats(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    project TEXT,  -- the project the conversation is confined to; NULL = all
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    messages TEXT NOT NULL DEFAULT '[]',
    usage TEXT NOT NULL DEFAULT '{}'
);
"""

ACCESS = {"read": 1, "write": 2, "admin": 3}
ACTIVE = "RUNNING"
STATUSES = ("RUNNING", "COMPLETED", "FAILED", "TERMINATED", "CANCELLED")
RESUME_MODES = ("never", "allow", "must")
FILE_KINDS = {
    "png": "IMAGE", "jpg": "IMAGE", "jpeg": "IMAGE", "gif": "IMAGE",
    "webp": "IMAGE", "svg": "IMAGE", "bmp": "IMAGE",
    "wav": "AUDIO", "mp3": "AUDIO", "ogg": "AUDIO", "flac": "AUDIO",
    "mp4": "VIDEO", "webm": "VIDEO", "mov": "VIDEO",
    "txt": "TEXT",
}  # fmt: skip
KEY_PREFIX = "mini_mlop_"
HEARTBEAT_WRITE_INTERVAL_MS = 15_000
INSERT_BATCH = 5000
MAX_NAME = 512
MAX_MESSAGE = 16_384


class NotFound(Exception):
    pass


class Invalid(Exception):
    pass


class Conflict(Exception):
    pass


def now_ms():
    return int(time.time() * 1000)


def hash_key(key):
    return hashlib.sha256(key.encode("utf-8", "replace")).hexdigest()


def _loads(text):
    if text is None:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def _json_field(value):
    """Clients send nested JSON as strings; store one canonical encoding."""
    if value is None:
        return None
    if isinstance(value, str):
        parsed = _loads(value)
        return None if parsed is None else json.dumps(parsed)
    return json.dumps(value)


def _int(value, what):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise Invalid(f"{what} must be a number")
    if isinstance(value, float) and not math.isfinite(value):
        raise Invalid(f"{what} must be finite")
    value = int(value)
    if not -(2**62) < value < 2**62:
        raise Invalid(f"{what} is out of range")
    return value


def _name(value, what="name"):
    if not isinstance(value, str) or not value.strip():
        raise Invalid(f"{what} must be a non-empty string")
    if len(value) > MAX_NAME:
        raise Invalid(f"{what} is longer than {MAX_NAME} characters")
    return value


class Store:
    def __init__(self, data_dir, readers=4, secret=None):
        self.dir = os.path.abspath(os.path.expanduser(data_dir))
        self.files_dir = os.path.join(self.dir, "files")
        os.makedirs(self.files_dir, exist_ok=True)
        try:
            os.chmod(self.dir, 0o700)
        except OSError:
            pass
        self.path = os.path.join(self.dir, "mini-mlop.db")

        self._lock = threading.RLock()
        self._w = sqlite3.connect(
            self.path, check_same_thread=False, isolation_level=None, timeout=30
        )
        self._w.execute("PRAGMA journal_mode=WAL")
        self._w.execute("PRAGMA synchronous=NORMAL")
        self._w.execute("PRAGMA cache_size=-4096")  # 4 MiB
        self._w.execute("PRAGMA temp_store=MEMORY")
        self._w.executescript(SCHEMA)
        self._migrate()

        self._readers = queue.LifoQueue()
        for _ in range(readers):
            c = sqlite3.connect(
                f"file:{self.path}?mode=ro",
                uri=True,
                check_same_thread=False,
                isolation_level=None,
                timeout=30,
            )
            c.execute("PRAGMA cache_size=-2048")  # 2 MiB each
            c.execute("PRAGMA query_only=ON")
            c.row_factory = sqlite3.Row
            self._readers.put(c)

        self.sql = QueryEngine(self.path)  # opens its connection on first use
        self.sql_scoped = QueryEngine(self.path, scoped=True)

        self.box = SecretBox(self.dir, secret)
        self._series = {}  # (run_id, name) -> series id
        self._last_step = {}  # (run_id, series_id) -> max step seen for non-sys metrics
        self._run_projects = {}  # run id -> project name (never changes)
        self._runs = set()  # run ids known to exist
        self._beats = {}  # run id -> last heartbeat written (ms)

    # -- plumbing ---------------------------------------------------------

    def _migrate(self):
        row = self._w.execute("SELECT value FROM meta WHERE key='schema'").fetchone()
        version = int(row[0]) if row else 0
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"{self.path} was written by a newer mini-mlop server "
                f"(schema {version}, this build understands {SCHEMA_VERSION})"
            )
        columns = [r[1] for r in self._w.execute("PRAGMA table_info(api_keys)")]
        if "access" not in columns:  # keys made before access levels are admins
            self._w.execute("ALTER TABLE api_keys ADD COLUMN access TEXT NOT NULL DEFAULT 'admin'")
            self._w.execute("ALTER TABLE api_keys ADD COLUMN project TEXT")
        columns = [r[1] for r in self._w.execute("PRAGMA table_info(chats)")]
        if "project" not in columns:  # databases created at schema 2
            self._w.execute("ALTER TABLE chats ADD COLUMN project TEXT")
        columns = [r[1] for r in self._w.execute("PRAGMA table_info(runs)")]
        if "client_id" not in columns:  # databases created at schema 4 or earlier
            self._w.execute("ALTER TABLE runs ADD COLUMN client_id TEXT")
        if "resumes" not in columns:
            self._w.execute("ALTER TABLE runs ADD COLUMN resumes TEXT")
        self._w.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS runs_by_client_id "
            "ON runs(project_id, client_id) WHERE client_id IS NOT NULL"
        )
        if version < SCHEMA_VERSION:
            self._w.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES('schema', ?)",
                (str(SCHEMA_VERSION),),
            )

    @contextmanager
    def _write(self):
        with self._lock:
            self._w.execute("BEGIN IMMEDIATE")
            try:
                yield self._w
            except BaseException:
                self._w.execute("ROLLBACK")
                self._series.clear()  # may hold ids from the undone transaction
                self._last_step.clear()
                raise
            else:
                self._w.execute("COMMIT")

    @contextmanager
    def _read(self):
        c = self._readers.get()
        try:
            yield c
        finally:
            self._readers.put(c)

    def close(self):
        self.sql.close()
        self.sql_scoped.close()
        with self._lock:
            try:
                self._w.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
            self._w.close()
        while True:
            try:
                self._readers.get_nowait().close()
            except queue.Empty:
                break

    # -- settings and agent conversations ----------------------------------

    def get_setting(self, key, default=None):
        with self._read() as r:
            row = r.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_setting(self, key, value):
        with self._write() as w:
            w.execute(
                "INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)",
                (key, json.dumps(value)),
            )

    def add_usage(self, day, tokens):
        """Adds to the day's model-token count and returns the new total."""
        key = f"usage:{day}"
        with self._write() as w:
            row = w.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
            total = (json.loads(row[0]) if row else 0) + int(tokens)
            w.execute(
                "INSERT OR REPLACE INTO settings(key, value) VALUES(?, ?)",
                (key, json.dumps(total)),
            )
        return total

    def query(self, sql, params=None, limit=None, project=None):
        """Read-only SQL; with `project`, confined to that project's data."""
        if project is None:
            return self.sql.run(sql, params, limit)
        return self.sql_scoped.run(sql, params, limit, project=project)

    def project_exists(self, name):
        with self._read() as r:
            return r.execute("SELECT 1 FROM projects WHERE name=?", (name,)).fetchone() is not None

    def create_chat(self, title, project=None):
        now = now_ms()
        with self._write() as w:
            cur = w.execute(
                "INSERT INTO chats(title, project, created_at, updated_at) VALUES(?,?,?,?)",
                (str(title)[:120] or "New conversation", project, now, now),
            )
            return cur.lastrowid

    def get_chat(self, chat_id):
        with self._read() as r:
            row = r.execute(
                "SELECT id, title, project, created_at, updated_at, messages, usage "
                "FROM chats WHERE id=?",
                (chat_id,),
            ).fetchone()
        if not row:
            raise NotFound("no such conversation")
        chat = dict(row)
        chat["messages"] = json.loads(chat["messages"])
        chat["usage"] = json.loads(chat["usage"])
        return chat

    def save_chat(self, chat_id, messages, usage):
        with self._write() as w:
            w.execute(
                "UPDATE chats SET messages=?, usage=?, updated_at=? WHERE id=?",
                (json.dumps(messages), json.dumps(usage), now_ms(), chat_id),
            )

    def list_chats(self, limit=50):
        with self._read() as r:
            rows = r.execute(
                "SELECT id, title, project, created_at, updated_at FROM chats "
                "ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def delete_chat(self, chat_id):
        with self._write() as w:
            w.execute("DELETE FROM chats WHERE id=?", (chat_id,))

    # -- api keys ---------------------------------------------------------

    def create_key(self, name, access=None, project=None):
        """`project` confines the key to one project. Access is "read",
        "write" (log runs, stop and delete them) or "admin" (everything,
        including keys and settings; only for keys not tied to a project)."""
        name = _name(name or "default", "key name")
        project = _name(project, "project") if project else None
        access = access or ("write" if project else "admin")
        if access not in ACCESS:
            raise Invalid("access must be read, write or admin")
        if access == "admin" and project:
            raise Invalid("an admin key cannot be limited to one project")
        key = KEY_PREFIX + secrets.token_urlsafe(24)
        with self._write() as w:
            cur = w.execute(
                "INSERT INTO api_keys(name, hash, hint, created_at, access, project) "
                "VALUES(?,?,?,?,?,?)",
                (name, hash_key(key), key[:14] + "…" + key[-4:], now_ms(), access, project),
            )
        return {
            "id": cur.lastrowid, "name": name, "key": key,
            "access": access, "project": project,
        }

    def rotate_key(self, key_id):
        """Give a key a new secret, keeping its id, name, access and project.
        The old secret stops working at once."""
        key = KEY_PREFIX + secrets.token_urlsafe(24)
        with self._write() as w:
            if not w.execute(
                "UPDATE api_keys SET hash=?, hint=?, last_used_at=NULL WHERE id=?",
                (hash_key(key), key[:14] + "…" + key[-4:], key_id),
            ).rowcount:
                raise NotFound("key not found")
            row = w.execute(
                "SELECT name, access, project FROM api_keys WHERE id=?", (key_id,)
            ).fetchone()
        return {
            "id": key_id, "name": row[0], "key": key,
            "access": row[1], "project": row[2],
        }

    def run_project(self, run_id):
        """The name of the project a run belongs to."""
        name = self._run_projects.get(run_id)
        if name is None:
            with self._read() as r:
                row = r.execute(
                    "SELECT p.name FROM runs r JOIN projects p ON p.id=r.project_id "
                    "WHERE r.id=?",
                    (run_id,),
                ).fetchone()
            if row is None:
                raise NotFound(f"run {run_id} not found")
            name = row[0]
            if len(self._run_projects) > 50_000:
                self._run_projects.clear()
            self._run_projects[run_id] = name
        return name

    def check_key(self, key):
        if not key:
            return None
        with self._read() as r:
            row = r.execute(
                "SELECT id, name, last_used_at, access, project FROM api_keys WHERE hash=?",
                (hash_key(key),),
            ).fetchone()
        if row is None:
            return None
        if (row["last_used_at"] or 0) < now_ms() - 3_600_000:  # hourly is plenty
            with self._write() as w:
                w.execute(
                    "UPDATE api_keys SET last_used_at=? WHERE id=?",
                    (now_ms(), row["id"]),
                )
        return {
            "id": row["id"], "name": row["name"],
            "access": row["access"], "project": row["project"],
        }

    def list_keys(self):
        with self._read() as r:
            return [
                dict(row)
                for row in r.execute(
                    "SELECT id, name, hint, created_at, last_used_at, access, project "
                    "FROM api_keys ORDER BY id"
                )
            ]

    def delete_key(self, key_id):
        with self._write() as w:
            if not w.execute("DELETE FROM api_keys WHERE id=?", (key_id,)).rowcount:
                raise NotFound("key not found")

    def count_keys(self):
        with self._read() as r:
            return r.execute("SELECT count(*) FROM api_keys").fetchone()[0]

    # -- runs: write side -------------------------------------------------

    def create_run(
        self, project, name, config=None, system=None, settings=None, client_id=None
    ):
        project, name = _name(project, "projectName"), _name(name, "runName")
        if client_id is not None:
            client_id = _name(client_id, "runId")
        t = now_ms()
        with self._write() as w:
            w.execute(
                "INSERT OR IGNORE INTO projects(name, created_at) VALUES(?,?)",
                (project, t),
            )
            pid = w.execute(
                "SELECT id FROM projects WHERE name=?", (project,)
            ).fetchone()[0]
            try:
                cur = w.execute(
                    "INSERT INTO runs(project_id, name, client_id, config, system, "
                    "settings, created_at, heartbeat_at) VALUES(?,?,?,?,?,?,?,?)",
                    (
                        pid,
                        name,
                        client_id,
                        _json_field(config),
                        _json_field(system),
                        _json_field(settings),
                        t,
                        t,
                    ),
                )
            except sqlite3.IntegrityError:
                raise Conflict(
                    f"run {client_id!r} already exists; pass resume='allow' or "
                    "resume='must' to resume it"
                ) from None
        self._runs.add(cur.lastrowid)
        self._beats[cur.lastrowid] = t
        return cur.lastrowid

    def _step_arg(self, value, what="resumeStep"):
        if isinstance(value, bool) or not isinstance(value, int):
            raise Invalid(f"{what} must be a non-negative integer")
        if value < 0 or value >= 2**62:
            raise Invalid(f"{what} must be a non-negative integer")
        return value

    def create_or_resume_run(
        self,
        project,
        name,
        run_id=None,
        resume=None,
        resume_step=None,
        config=None,
        system=None,
        settings=None,
        scope=None,
    ):
        """Create a new run or reattach to an existing one atomically.

        `resume` is "never" (default), "allow" (resume if found, else create),
        or "must" (resume an existing run or raise NotFound). When `resume_step`
        is given on a resumed run, all step-indexed metrics (excluding `sys/*`),
        structured data, and files past that step are atomically removed.
        """
        mode = "never" if resume is None else resume
        if not isinstance(mode, str) or mode not in RESUME_MODES:
            raise Invalid(f"resume must be one of {', '.join(RESUME_MODES)}")
        if resume_step is not None:
            if mode not in ("allow", "must"):
                raise Invalid("resumeStep requires resume='allow' or 'must'")
            resume_step = self._step_arg(resume_step, "resumeStep")

        if project is not None:
            project = _name(project, "projectName")
            if scope is not None and project != scope:
                raise Invalid(f"project must be {scope!r}")

        if run_id is None:
            if mode == "must":
                raise Invalid("resume='must' requires runId")
            if resume_step is not None:
                raise Invalid("resumeStep requires runId")
            is_numeric_only = False
            numeric_id = None
            client_id = None
        elif isinstance(run_id, bool):
            raise Invalid("runId must be a positive integer or non-empty string")
        elif isinstance(run_id, int):
            if run_id <= 0 or run_id >= 2**62:
                raise Invalid("runId must be a positive integer")
            is_numeric_only = True
            numeric_id = run_id
            client_id = None
        elif isinstance(run_id, str):
            client_id = _name(run_id, "runId")
            is_numeric_only = False
            if (
                client_id.isascii()
                and client_id.isdigit()
                and not client_id.startswith("0")
            ):
                val = int(client_id)
                numeric_id = val if 0 < val < 2**62 else None
            else:
                numeric_id = None
        else:
            raise Invalid("runId must be a positive integer or non-empty string")

        orphan_files = []
        with self._write() as w:
            row = None
            lookup_project = project if project is not None else scope
            if client_id is not None:
                target_proj = lookup_project or (
                    "mini_mlop" if mode in ("allow", "must") else None
                )
                if target_proj is not None:
                    row = w.execute(
                        "SELECT r.id, p.name, r.name, r.status, r.stalled, r.config, "
                        "r.resumes, r.client_id "
                        "FROM runs r JOIN projects p ON p.id=r.project_id "
                        "WHERE p.name=? AND r.client_id=?",
                        (target_proj, client_id),
                    ).fetchone()
            if row is None and numeric_id is not None:
                cand = w.execute(
                    "SELECT r.id, p.name, r.name, r.status, r.stalled, r.config, "
                    "r.resumes, r.client_id "
                    "FROM runs r JOIN projects p ON p.id=r.project_id "
                    "WHERE r.id=?",
                    (numeric_id,),
                ).fetchone()
                if cand is not None:
                    cand_proj = cand[1]
                    if scope is not None and cand_proj != scope:
                        cand = None  # project-scoped keys never discover other projects
                    elif project is not None and cand_proj != project:
                        if is_numeric_only or mode == "must":
                            raise Invalid(
                                f"run {numeric_id} belongs to project "
                                f"{cand_proj!r}, not {project!r}"
                            )
                        cand = None
                row = cand

            if row is not None:
                if mode == "never":
                    raise Conflict(
                        f"run {run_id!r} already exists; pass resume='allow' or "
                        "resume='must' to resume it"
                    )
                res, orphan_files = self._resume_in_tx(
                    w,
                    row,
                    resume_step=resume_step,
                    config=config,
                    system=system,
                    settings=settings,
                )
            else:
                if mode == "must":
                    raise NotFound(f"run {run_id!r} not found")
                if mode == "never" and is_numeric_only:
                    raise Invalid(
                        "cannot assign a numeric runId when creating a new run; "
                        "omit runId or pass a string id"
                    )
                create_project = (
                    project
                    if project is not None
                    else (scope or ("mini_mlop" if mode == "allow" else None))
                )
                create_project = _name(create_project, "projectName")
                create_name = _name(name, "runName")
                store_client_id = None if is_numeric_only else client_id
                t = now_ms()
                cfg_json = _json_field(config)
                w.execute(
                    "INSERT OR IGNORE INTO projects(name, created_at) VALUES(?,?)",
                    (create_project, t),
                )
                pid = w.execute(
                    "SELECT id FROM projects WHERE name=?", (create_project,)
                ).fetchone()[0]
                cur = w.execute(
                    "INSERT INTO runs(project_id, name, client_id, config, system, "
                    "settings, created_at, heartbeat_at) VALUES(?,?,?,?,?,?,?,?)",
                    (
                        pid,
                        create_name,
                        store_client_id,
                        cfg_json,
                        _json_field(system),
                        _json_field(settings),
                        t,
                        t,
                    ),
                )
                new_id = cur.lastrowid
                self._runs.add(new_id)
                self._beats[new_id] = t
                res = {
                    "run_id": new_id,
                    "project": create_project,
                    "name": create_name,
                    "client_id": store_client_id,
                    "resumed": False,
                    "last_step": None,
                    "rewind_step": None,
                    "rewound": None,
                    "config": _loads(cfg_json),
                }

        if orphan_files:
            self._remove_files(res["run_id"], orphan_files)
        return res

    def resume_run(
        self, run_id, resume_step=None, config=None, system=None, settings=None
    ):
        """Reattach to an existing run by numeric id, optionally rewinding past
        `resume_step`."""
        run_id = _int(run_id, "runId")
        if resume_step is not None:
            resume_step = self._step_arg(resume_step, "resumeStep")
        orphan_files = []
        with self._write() as w:
            row = w.execute(
                "SELECT r.id, p.name, r.name, r.status, r.stalled, r.config, "
                "r.resumes, r.client_id "
                "FROM runs r JOIN projects p ON p.id=r.project_id WHERE r.id=?",
                (run_id,),
            ).fetchone()
            if row is None:
                raise NotFound(f"run {run_id} not found")
            res, orphan_files = self._resume_in_tx(
                w,
                row,
                resume_step=resume_step,
                config=config,
                system=system,
                settings=settings,
            )
        if orphan_files:
            self._remove_files(res["run_id"], orphan_files)
        return res

    def _resume_in_tx(
        self, w, row, resume_step=None, config=None, system=None, settings=None
    ):
        """Transition a run back to RUNNING and optionally rewind steps > N.
        Must be called inside `_write()`."""
        run_id, project, name, status, stalled, old_cfg_raw, old_resumes_raw, client_id = row
        t = now_ms()
        prev_status = "STALLED" if stalled else status

        old_cfg = _loads(old_cfg_raw)
        new_cfg = _loads(_json_field(config)) if config is not None else None
        config_diff = None
        config_diff_keys = None
        if new_cfg is not None:
            if isinstance(old_cfg, dict) and isinstance(new_cfg, dict):
                merged_cfg = {**old_cfg, **new_cfg}
                diff = {
                    k: {"from": old_cfg.get(k), "to": v}
                    for k, v in new_cfg.items()
                    if k not in old_cfg
                    or json.dumps(old_cfg[k], sort_keys=True)
                    != json.dumps(v, sort_keys=True)
                }
                if diff:
                    config_diff = diff
                    config_diff_keys = sorted(str(k) for k in diff)
                final_cfg = merged_cfg
            else:
                if json.dumps(old_cfg, sort_keys=True) != json.dumps(
                    new_cfg, sort_keys=True
                ):
                    if isinstance(new_cfg, dict) and old_cfg is None:
                        config_diff = {
                            k: {"from": None, "to": v} for k, v in new_cfg.items()
                        }
                        config_diff_keys = sorted(str(k) for k in config_diff)
                    else:
                        config_diff = {"from": old_cfg, "to": new_cfg}
                final_cfg = new_cfg
            final_cfg_raw = json.dumps(final_cfg)
        else:
            final_cfg = old_cfg
            final_cfg_raw = old_cfg_raw

        sys_raw = _json_field(system) if system is not None else None
        sets_raw = _json_field(settings) if settings is not None else None

        rewound = None
        orphan_files = []
        if resume_step is not None:
            m_del = w.execute(
                "DELETE FROM metrics WHERE series_id IN ("
                "SELECT id FROM series WHERE run_id=? AND name NOT GLOB 'sys/*'"
                ") AND step > ?",
                (run_id, resume_step),
            ).rowcount
            d_del = w.execute(
                "DELETE FROM data WHERE series_id IN ("
                "SELECT id FROM series WHERE run_id=?"
                ") AND step > ?",
                (run_id, resume_step),
            ).rowcount
            orphan_files = w.execute(
                "SELECT id, ext FROM files WHERE run_id=? AND step > ?",
                (run_id, resume_step),
            ).fetchall()
            f_del = w.execute(
                "DELETE FROM files WHERE run_id=? AND step > ?",
                (run_id, resume_step),
            ).rowcount
            # Remove non-sys series that only existed past the rewind point.
            w.execute(
                "DELETE FROM series WHERE run_id=? AND name NOT GLOB 'sys/*' "
                "AND NOT EXISTS (SELECT 1 FROM metrics m WHERE m.series_id=series.id) "
                "AND NOT EXISTS (SELECT 1 FROM data d WHERE d.series_id=series.id) "
                "AND NOT EXISTS (SELECT 1 FROM files f WHERE f.series_id=series.id)",
                (run_id,),
            )
            for k in [k for k in self._series if k[0] == run_id]:
                del self._series[k]
            for k in [k for k in self._last_step if k[0] == run_id]:
                del self._last_step[k]
            rewound = {"metrics": m_del, "data": d_del, "files": f_del}

        resumes = _loads(old_resumes_raw)
        if not isinstance(resumes, list):
            resumes = []
        event = {"time": t, "previous_status": prev_status}
        if resume_step is not None:
            event["rewind_step"] = resume_step
            event["rewound"] = rewound
        if config_diff:
            event["config_diff"] = config_diff
        sys_parsed = _loads(sys_raw) if sys_raw else None
        host = (
            ((sys_parsed or {}).get("platform") or {}).get("node")
            if isinstance(sys_parsed, dict)
            else None
        )
        if host:
            event["host"] = host
        resumes.append(event)

        w.execute(
            "UPDATE runs SET status='RUNNING', stalled=0, finished_at=NULL, "
            "status_meta=NULL, heartbeat_at=?, config=?, "
            "system=coalesce(?, system), settings=coalesce(?, settings), "
            "resumes=? WHERE id=?",
            (t, final_cfg_raw, sys_raw, sets_raw, json.dumps(resumes), run_id),
        )

        # Leave console logs append-only and insert a clear resume marker.
        parts = [f"was {prev_status}"]
        if resume_step is not None:
            parts.append(f"rewound to step {resume_step}")
        if config_diff_keys:
            changed = ", ".join(config_diff_keys[:8])
            if len(config_diff_keys) > 8:
                changed += f", +{len(config_diff_keys) - 8} more"
            parts.append(f"config updated: {changed}")
        elif config_diff:
            parts.append("config updated")
        marker = f"--- run resumed ({'; '.join(parts)}) ---"
        w.execute(
            "INSERT INTO logs(run_id, time, level, message) VALUES(?,?,?,?)",
            (run_id, t, "INFO", marker),
        )

        last_step = w.execute(
            "SELECT max(step) FROM ("
            "  SELECT max((SELECT max(m.step) FROM metrics m WHERE m.series_id=s.id)) AS step "
            "    FROM series s WHERE s.run_id=? AND s.name NOT GLOB 'sys/*' "
            "  UNION ALL "
            "  SELECT max((SELECT max(d.step) FROM data d WHERE d.series_id=s.id)) AS step "
            "    FROM series s WHERE s.run_id=? "
            "  UNION ALL "
            "  SELECT max(f.step) AS step FROM files f "
            "    WHERE f.run_id=? AND f.uploaded=1"
            ")",
            (run_id, run_id, run_id),
        ).fetchone()[0]

        self._runs.add(run_id)
        self._beats[run_id] = t
        return (
            {
                "run_id": run_id,
                "project": project,
                "name": name,
                "client_id": client_id,
                "resumed": True,
                "last_step": last_step,
                "rewind_step": resume_step,
                "rewound": rewound,
                "config": final_cfg,
            },
            orphan_files,
        )

    def _remove_files(self, run_id, file_entries):
        for fid, ext in file_entries:
            path = self.file_path(run_id, fid, ext)
            for p in (path, path + ".part"):
                try:
                    os.remove(p)
                except OSError:
                    pass

    def require_run(self, run_id):
        run_id = _int(run_id, "runId")
        if run_id in self._runs:
            return run_id
        with self._read() as r:
            found = r.execute("SELECT 1 FROM runs WHERE id=?", (run_id,)).fetchone()
        if not found:
            raise NotFound(f"run {run_id} not found")
        self._runs.add(run_id)
        return run_id

    def set_status(self, run_id, status, status_meta=None):
        run_id = self.require_run(run_id)
        if status not in STATUSES:
            raise Invalid(f"status must be one of {', '.join(STATUSES)}")
        t = now_ms()
        with self._write() as w:
            # A run cancelled from the UI stays cancelled, even though the
            # client reports its own exit status on the way out.
            w.execute(
                "UPDATE runs SET "
                "status=CASE WHEN status='CANCELLED' AND ?2!='RUNNING' "
                "  THEN status ELSE ?2 END, "
                "status_meta=coalesce(?3, status_meta), stalled=0, heartbeat_at=?4, "
                "finished_at=CASE WHEN ?2='RUNNING' THEN NULL ELSE ?4 END "
                "WHERE id=?1",
                (run_id, status, _json_field(status_meta), t),
            )

    def cancel_run(self, run_id):
        run_id = self.require_run(run_id)
        with self._write() as w:
            w.execute(
                "UPDATE runs SET status='CANCELLED', stalled=0, finished_at=? "
                "WHERE id=? AND status='RUNNING'",
                (now_ms(), run_id),
            )

    def heartbeat(self, run_id, force=False):
        """Record that a run is alive; returns its current status."""
        run_id = self.require_run(run_id)
        t = now_ms()
        if force or t - self._beats.get(run_id, 0) >= HEARTBEAT_WRITE_INTERVAL_MS:
            self._beats[run_id] = t
            with self._write() as w:
                w.execute(
                    "UPDATE runs SET heartbeat_at=?, "
                    "status=CASE WHEN stalled=1 THEN 'RUNNING' ELSE status END, "
                    "finished_at=CASE WHEN stalled=1 THEN NULL ELSE finished_at END, "
                    "stalled=0 WHERE id=?",
                    (t, run_id),
                )
        with self._read() as r:
            row = r.execute("SELECT status FROM runs WHERE id=?", (run_id,)).fetchone()
        return row["status"] if row else None

    def mark_stalled(self, older_than_ms):
        """Flag running runs that stopped reporting as failed. Reversible:
        if the client comes back, heartbeat() puts the run back to RUNNING."""
        t = now_ms()
        with self._write() as w:
            return w.execute(
                "UPDATE runs SET status='FAILED', stalled=1, finished_at=heartbeat_at "
                "WHERE status='RUNNING' AND heartbeat_at < ?",
                (t - older_than_ms,),
            ).rowcount

    def set_graph(self, run_id, graph):
        run_id = self.require_run(run_id)
        with self._write() as w:
            w.execute(
                "UPDATE runs SET graph=? WHERE id=?", (json.dumps(graph), run_id)
            )

    def add_alert(self, run_id, alert):
        run_id = self.require_run(run_id)
        t = alert.get("timestamp")
        with self._write() as w:
            w.execute(
                "INSERT INTO alerts(run_id, time, level, title, body) VALUES(?,?,?,?,?)",
                (
                    run_id,
                    _int(t, "timestamp") if t is not None else now_ms(),
                    str(alert.get("level") or "INFO")[:32],
                    str(alert.get("title") or "Alert")[:MAX_NAME],
                    str(alert.get("body") or "")[:MAX_MESSAGE],
                ),
            )

    # -- series -----------------------------------------------------------

    def knows_series(self, run_id, name):
        """Whether this series has been seen since the server started. False
        negatives are possible (after a restart), false positives are not."""
        return (run_id, name) in self._series

    def _series_id(self, w, run_id, name, kind):
        """Must be called inside a write transaction."""
        sid = self._series.get((run_id, name))
        if sid is not None:
            return sid
        row = w.execute(
            "SELECT id FROM series WHERE run_id=? AND name=?", (run_id, name)
        ).fetchone()
        if row:
            sid = row[0]
        else:
            sid = w.execute(
                "INSERT INTO series(run_id, name, kind) VALUES(?,?,?)",
                (run_id, _name(name, "log name"), kind),
            ).lastrowid
        if len(self._series) > 200_000:
            self._series.clear()
        self._series[(run_id, name)] = sid
        return sid

    def declare_series(self, run_id, names, kind):
        """The client announces names before (or while) logging to them. For
        anything but plain metrics the declared kind is authoritative."""
        run_id = self.require_run(run_id)
        kind = _name(kind, "logType").upper()[:32]
        if not isinstance(names, list):
            raise Invalid("logName must be a list")
        with self._write() as w:
            for name in names:
                sid = self._series_id(w, run_id, _name(name, "logName"), kind)
                if kind != "METRIC":
                    w.execute(
                        "UPDATE series SET kind=? WHERE id=? AND kind!=?",
                        (kind, sid, kind),
                    )

    # -- ingest -----------------------------------------------------------

    def ingest_metrics(self, run_id, lines):
        """lines: iterable of {"time": ms, "step": n, "data": {name: value}}"""
        run_id = self.require_run(run_id)
        total, rows = 0, []

        def flush():
            with self._write() as w:
                sids = {}
                sys_rows = []
                step_rows = {}  # sid -> {step: (time, value)}
                for n, s, t, v in rows:
                    sid = sids.get(n)
                    if sid is None:
                        sid = sids[n] = self._series_id(w, run_id, n, "METRIC")
                    if n.startswith("sys/"):
                        sys_rows.append((sid, s, t, v))
                    else:
                        d = step_rows.get(sid)
                        if d is None:
                            d = step_rows[sid] = {}
                        d[s] = (t, v)

                to_delete = []
                to_insert = list(sys_rows)
                next_max = {}
                for sid, by_step in step_rows.items():
                    key = (run_id, sid)
                    prev_max = self._last_step.get(key)
                    if prev_max is None:
                        prev_max = w.execute(
                            "SELECT max(step) FROM metrics WHERE series_id=?",
                            (sid,),
                        ).fetchone()[0]
                    min_step = min(by_step)
                    max_step = max(by_step)
                    if prev_max is not None and min_step <= prev_max:
                        to_delete.extend((sid, s) for s in by_step if s <= prev_max)
                    next_max[key] = (
                        max_step if prev_max is None else max(prev_max, max_step)
                    )
                    to_insert.extend(
                        (sid, s, t, v) for s, (t, v) in by_step.items()
                    )

                if to_delete:
                    w.executemany(
                        "DELETE FROM metrics WHERE series_id=? AND step=?",
                        to_delete,
                    )
                if to_insert:
                    w.executemany(
                        "INSERT OR REPLACE INTO metrics(series_id, step, time, value) "
                        "VALUES(?,?,?,?)",
                        to_insert,
                    )
                if len(self._last_step) > 200_000:
                    self._last_step.clear()
                self._last_step.update(next_max)
            rows.clear()

        for line in lines:
            if not isinstance(line, dict) or not isinstance(line.get("data"), dict):
                raise Invalid('expected {"time", "step", "data": {...}} per line')
            t, s = _int(line.get("time"), "time"), _int(line.get("step"), "step")
            for name, value in line["data"].items():
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    continue
                if not math.isfinite(value):
                    continue  # NaN/inf cannot be plotted; drop rather than fail
                rows.append((name, s, t, float(value)))
                total += 1
            if len(rows) >= INSERT_BATCH:
                flush()
        if rows:
            flush()
        self.heartbeat(run_id)
        return total

    def ingest_data(self, run_id, lines):
        """lines: {"time", "step", "logName", "dataType", "data": json-string}"""
        run_id = self.require_run(run_id)
        total, rows = 0, []

        def flush():
            with self._write() as w:
                w.executemany(
                    "INSERT INTO data(series_id, step, time, body) VALUES(?,?,?,?)",
                    [
                        (self._series_id(w, run_id, n, k), s, t, b)
                        for n, k, s, t, b in rows
                    ],
                )
            rows.clear()

        for line in lines:
            if not isinstance(line, dict):
                raise Invalid("expected one JSON object per line")
            body = line.get("data")
            if not isinstance(body, str):
                body = json.dumps(body)
            rows.append(
                (
                    _name(line.get("logName"), "logName"),
                    str(line.get("dataType") or "DATA").upper()[:32],
                    _int(line.get("step"), "step"),
                    _int(line.get("time"), "time"),
                    body,
                )
            )
            total += 1
            if len(rows) >= 500:
                flush()
        if rows:
            flush()
        self.heartbeat(run_id)
        return total

    def ingest_logs(self, run_id, lines):
        """lines: {"time", "message", "logType"}"""
        run_id = self.require_run(run_id)
        total, rows = 0, []

        def flush():
            with self._write() as w:
                w.executemany(
                    "INSERT INTO logs(run_id, time, level, message) VALUES(?,?,?,?)",
                    rows,
                )
            rows.clear()

        for line in lines:
            if not isinstance(line, dict):
                raise Invalid("expected one JSON object per line")
            rows.append(
                (
                    run_id,
                    _int(line.get("time"), "time"),
                    str(line.get("logType") or "INFO").upper()[:16],
                    str(line.get("message") or "")[:MAX_MESSAGE],
                )
            )
            total += 1
            if len(rows) >= INSERT_BATCH:
                flush()
        if rows:
            flush()
        return total

    # -- files ------------------------------------------------------------

    def register_files(self, run_id, files):
        """Record file metadata; returns [(logName, fileName, file id)]. The
        bytes follow in a separate upload per file."""
        run_id = self.require_run(run_id)
        if not isinstance(files, list):
            raise Invalid("files must be a list")
        out = []
        with self._write() as w:
            for f in files:
                if not isinstance(f, dict):
                    raise Invalid("each file must be an object")
                log_name = _name(f.get("logName"), "logName")
                file_name = _name(f.get("fileName"), "fileName")
                ext = str(f.get("fileType") or "").lower().lstrip(".")
                if not ext.isalnum() or len(ext) > 16:
                    ext = "bin"
                sid = self._series_id(
                    w, run_id, log_name, FILE_KINDS.get(ext, "ARTIFACT")
                )
                fid = w.execute(
                    "INSERT INTO files(run_id, series_id, step, time, name, ext, size) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (
                        run_id,
                        sid,
                        _int(f.get("step", 0), "step"),
                        _int(f.get("time", now_ms()), "time"),
                        file_name,
                        ext,
                        _int(f.get("fileSize", 0), "fileSize"),
                    ),
                ).lastrowid
                out.append((log_name, file_name, fid))
        self.heartbeat(run_id)
        return out

    def file_path(self, run_id, file_id, ext):
        # Built only from integers and a validated extension: no client
        # supplied text ever reaches the filesystem path.
        return os.path.join(self.files_dir, str(int(run_id)), f"{int(file_id)}.{ext}")

    def get_file(self, file_id):
        with self._read() as r:
            row = r.execute(
                "SELECT id, run_id, name, ext, size, uploaded FROM files WHERE id=?",
                (file_id,),
            ).fetchone()
        if row is None:
            raise NotFound("file not found")
        d = dict(row)
        d["path"] = self.file_path(d["run_id"], d["id"], d["ext"])
        return d

    def save_file(self, file_id, chunks):
        """Write an upload to disk atomically; returns the byte count."""
        f = self.get_file(file_id)
        os.makedirs(os.path.dirname(f["path"]), exist_ok=True)
        tmp, size = f["path"] + ".part", 0
        try:
            with open(tmp, "wb") as out:
                for chunk in chunks:
                    out.write(chunk)
                    size += len(chunk)
            os.replace(tmp, f["path"])
        except FileNotFoundError:
            with self._read() as r:
                exists = r.execute(
                    "SELECT 1 FROM files WHERE id=?", (file_id,)
                ).fetchone()
            if not exists:
                raise NotFound("file not found") from None
            raise
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        with self._write() as w:
            updated = w.execute(
                "UPDATE files SET uploaded=1, size=? WHERE id=?", (size, file_id)
            ).rowcount
        if not updated:
            try:
                os.remove(f["path"])
            except OSError:
                pass
            raise NotFound("file not found")
        return size

    # -- reads ------------------------------------------------------------

    def list_projects(self):
        with self._read() as r:
            return [
                dict(row)
                for row in r.execute(
                    "SELECT p.id, p.name, p.created_at, count(r.id) AS runs, "
                    "coalesce(sum(r.status='RUNNING'), 0) AS running, "
                    "coalesce(max(r.heartbeat_at), p.created_at) AS last_activity "
                    "FROM projects p LEFT JOIN runs r ON r.project_id=p.id "
                    "GROUP BY p.id ORDER BY last_activity DESC"
                )
            ]

    def list_runs(self, project, limit=200, offset=0):
        with self._read() as r:
            p = r.execute("SELECT id FROM projects WHERE name=?", (project,)).fetchone()
            if p is None:
                raise NotFound(f"project {project!r} not found")
            rows = r.execute(
                "SELECT id, name, status, stalled, config, resumes, created_at, "
                "heartbeat_at, finished_at FROM runs WHERE project_id=? "
                "ORDER BY id DESC LIMIT ? OFFSET ?",
                (p["id"], limit, offset),
            ).fetchall()
            total = r.execute(
                "SELECT count(*) FROM runs WHERE project_id=?", (p["id"],)
            ).fetchone()[0]
            names = {}
            ids = [row["id"] for row in rows]
            for i in range(0, len(ids), 500):
                part = ids[i : i + 500]
                for s in r.execute(
                    "SELECT run_id, name FROM series WHERE kind='METRIC' "
                    f"AND run_id IN ({','.join('?' * len(part))})",
                    part,
                ):
                    names.setdefault(s["run_id"], []).append(s["name"])
        runs = []
        for row in rows:
            d = dict(row)
            d["config"] = _loads(d["config"])
            resumes = _loads(d.pop("resumes"))
            d["resume_count"] = len(resumes) if isinstance(resumes, list) else 0
            d["metrics"] = sorted(names.get(d["id"], []))
            runs.append(d)
        return {"project": project, "total": total, "runs": runs}

    def get_run(self, run_id):
        with self._read() as r:
            row = r.execute(
                "SELECT r.*, p.name AS project FROM runs r "
                "JOIN projects p ON p.id=r.project_id WHERE r.id=?",
                (run_id,),
            ).fetchone()
            if row is None:
                raise NotFound(f"run {run_id} not found")
            series = [
                dict(s)
                for s in r.execute(
                    "SELECT name, kind FROM series WHERE run_id=? ORDER BY name",
                    (run_id,),
                )
            ]
            alerts = [
                dict(a)
                for a in r.execute(
                    "SELECT time, level, title, body FROM alerts WHERE run_id=? "
                    "ORDER BY id DESC LIMIT 100",
                    (run_id,),
                )
            ]
            logs = r.execute(
                "SELECT count(*) FROM logs WHERE run_id=?", (run_id,)
            ).fetchone()[0]
        d = dict(row)
        for k in ("config", "system", "settings", "status_meta"):
            d[k] = _loads(d[k])
        d["resumes"] = _loads(d.get("resumes")) or []
        d["has_graph"] = d.pop("graph") is not None
        d.pop("project_id")
        d.update(series=series, alerts=alerts, log_lines=logs)
        return d

    def get_graph(self, run_id):
        with self._read() as r:
            row = r.execute("SELECT graph FROM runs WHERE id=?", (run_id,)).fetchone()
        if row is None:
            raise NotFound(f"run {run_id} not found")
        return _loads(row["graph"])

    def _find_series(self, r, run_id, names):
        found = {}
        for i in range(0, len(names), 500):
            part = names[i : i + 500]
            for row in r.execute(
                "SELECT id, name, kind FROM series WHERE run_id=? "
                f"AND name IN ({','.join('?' * len(part))})",
                [run_id] + part,
            ):
                found[row["name"]] = (row["id"], row["kind"])
        return found

    def read_metrics(self, run_id, names, points=500, axis="step"):
        """Return each series reduced to at most ~`points` buckets, with the
        mean, min and max of every bucket, so a chart of a million-step run
        costs the browser the same as a chart of a thousand-step one."""
        if axis not in ("step", "time"):
            raise Invalid("x must be 'step' or 'time'")
        points = max(10, min(int(points), 5000))
        out = {}
        with self._read() as r:
            for name, (sid, _) in self._find_series(r, run_id, names).items():
                n, lo, hi = r.execute(
                    f"SELECT count(*), min({axis}), max({axis}) FROM metrics "
                    "WHERE series_id=?",
                    (sid,),
                ).fetchone()
                if not n:
                    out[name] = {"x": [], "y": [], "count": 0}
                    continue
                if n <= points:
                    rows = r.execute(
                        f"SELECT {axis}, value FROM metrics WHERE series_id=? "
                        f"ORDER BY {axis}",
                        (sid,),
                    ).fetchall()
                    out[name] = {
                        "x": [row[0] for row in rows],
                        "y": [row[1] for row in rows],
                        "count": n,
                    }
                    continue
                span = hi - lo + 1
                rows = r.execute(
                    f"SELECT max({axis}), avg(value), min(value), max(value) "
                    f"FROM metrics WHERE series_id=?1 "
                    f"GROUP BY ({axis} - ?2) * ?3 / ?4 ORDER BY 1",
                    (sid, lo, points, span),
                ).fetchall()
                out[name] = {
                    "x": [row[0] for row in rows],
                    "y": [row[1] for row in rows],
                    "min": [row[2] for row in rows],
                    "max": [row[3] for row in rows],
                    "count": n,
                }
        return out

    def read_data(self, run_id, name, limit=64, budget=None, after=0, entry=None):
        """Entries of a structured series, evenly thinned to `limit` steps.

        Every entry carries its id, step and time. Bodies (a histogram, a
        whole table) can be large, so a caller that only shows one at a time
        can ask for less: with `budget` (bytes), bodies are filled newest
        first until the budget is spent, always including the newest one;
        with `after`, only entries with a larger id get a body (the caller
        already has the rest). Entries without a body have no "data" key and
        can be fetched one at a time with `entry=<id>`."""
        limit = max(1, min(int(limit), 500))
        with self._read() as r:
            found = self._find_series(r, run_id, [name])
            if name not in found:
                raise NotFound(f"series {name!r} not found")
            sid, kind = found[name]
            if entry is not None:
                row = r.execute(
                    "SELECT id, step, time, body FROM data WHERE id=? AND series_id=?",
                    (int(entry), sid),
                ).fetchone()
                if row is None:
                    raise NotFound(f"entry {entry} of {name!r} not found")
                return {
                    "name": name,
                    "kind": kind,
                    "entry": {"id": row["id"], "step": row["step"], "time": row["time"],
                              "data": _loads(row["body"])},
                }
            rows = r.execute(
                "SELECT id, step, time, length(body) AS size FROM data "
                "WHERE series_id=? ORDER BY step, id",
                (sid,),
            ).fetchall()
            total = len(rows)
            if total > limit:
                stride = (total - 1) / (limit - 1) if limit > 1 else total
                rows = [rows[round(i * stride)] for i in range(limit)]
            want, spent = [], 0
            for row in reversed(rows):
                if row["id"] <= after:
                    continue
                if budget is not None and want and spent + row["size"] > budget:
                    break
                want.append(row["id"])
                spent += row["size"]
            bodies = {}
            for i in range(0, len(want), 500):
                part = want[i : i + 500]
                for row in r.execute(
                    f"SELECT id, body FROM data WHERE id IN ({','.join('?' * len(part))})",
                    part,
                ):
                    bodies[row["id"]] = row["body"]
        entries = []
        for row in rows:
            e = {"id": row["id"], "step": row["step"], "time": row["time"]}
            if row["id"] in bodies:
                e["data"] = _loads(bodies[row["id"]])
            entries.append(e)
        return {"name": name, "kind": kind, "total": total, "entries": entries}

    def read_files(self, run_id, name, limit=500):
        limit = max(1, min(int(limit), 2000))
        with self._read() as r:
            found = self._find_series(r, run_id, [name])
            if name not in found:
                raise NotFound(f"series {name!r} not found")
            sid, kind = found[name]
            rows = r.execute(
                "SELECT id, step, time, name, ext, size FROM files "
                "WHERE series_id=? AND uploaded=1 ORDER BY step DESC, id DESC LIMIT ?",
                (sid, limit),
            ).fetchall()
        return {"name": name, "kind": kind, "files": [dict(row) for row in rows][::-1]}

    def read_logs(self, run_id, after=0, limit=1000, tail=False):
        limit = max(1, min(int(limit), 5000))
        with self._read() as r:
            if tail:
                rows = r.execute(
                    "SELECT id, time, level, message FROM logs WHERE run_id=? "
                    "ORDER BY id DESC LIMIT ?",
                    (run_id, limit),
                ).fetchall()[::-1]
            else:
                rows = r.execute(
                    "SELECT id, time, level, message FROM logs WHERE run_id=? "
                    "AND id>? ORDER BY id LIMIT ?",
                    (run_id, after, limit),
                ).fetchall()
        return [dict(row) for row in rows]

    # -- deletion ---------------------------------------------------------

    def _delete_runs(self, w, run_ids):
        for run_id in run_ids:
            w.execute(
                "DELETE FROM metrics WHERE series_id IN "
                "(SELECT id FROM series WHERE run_id=?)",
                (run_id,),
            )
            w.execute(
                "DELETE FROM data WHERE series_id IN "
                "(SELECT id FROM series WHERE run_id=?)",
                (run_id,),
            )
            for table in ("files", "logs", "alerts", "series"):
                w.execute(f"DELETE FROM {table} WHERE run_id=?", (run_id,))
            w.execute("DELETE FROM runs WHERE id=?", (run_id,))
        self._series.clear()
        deleted = set(run_ids)
        for k in [k for k in self._last_step if k[0] in deleted]:
            del self._last_step[k]
        self._runs.difference_update(run_ids)
        for run_id in run_ids:
            self._beats.pop(run_id, None)

    def _remove_run_files(self, run_ids):
        for run_id in run_ids:
            shutil.rmtree(
                os.path.join(self.files_dir, str(int(run_id))), ignore_errors=True
            )

    def delete_run(self, run_id):
        run_id = self.require_run(run_id)
        with self._write() as w:
            self._delete_runs(w, [run_id])
        self._remove_run_files([run_id])

    def delete_project(self, project):
        with self._write() as w:
            p = w.execute("SELECT id FROM projects WHERE name=?", (project,)).fetchone()
            if p is None:
                raise NotFound(f"project {project!r} not found")
            run_ids = [
                row[0]
                for row in w.execute("SELECT id FROM runs WHERE project_id=?", p)
            ]
            self._delete_runs(w, run_ids)
            w.execute("DELETE FROM projects WHERE id=?", p)
        self._remove_run_files(run_ids)
        return len(run_ids)

    def stats(self):
        with self._read() as r:
            runs = r.execute("SELECT count(*) FROM runs").fetchone()[0]
            projects = r.execute("SELECT count(*) FROM projects").fetchone()[0]
        db = sum(
            os.path.getsize(self.path + s)
            for s in ("", "-wal")
            if os.path.exists(self.path + s)
        )
        files = 0
        for root, _, names in os.walk(self.files_dir):
            for n in names:
                try:
                    files += os.path.getsize(os.path.join(root, n))
                except OSError:
                    pass
        return {
            "projects": projects,
            "runs": runs,
            "db_bytes": db,
            "file_bytes": files,
        }
