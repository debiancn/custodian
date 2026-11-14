"""Durable task progress; aptly remains the package inventory authority."""

import json
import sqlite3
import time
from pathlib import Path


class State:
    def __init__(self, directory):
        Path(directory).mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(Path(directory) / "state.sqlite3")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, source TEXT NOT NULL, artifact TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS targets (
                job TEXT NOT NULL REFERENCES jobs(id), repo TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending', error TEXT,
                PRIMARY KEY (job, repo)
            );
            CREATE TABLE IF NOT EXISTS publications (
                repo TEXT PRIMARY KEY, error TEXT
            );
            CREATE TABLE IF NOT EXISTS checks (
                source TEXT PRIMARY KEY, checked_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS flags (
                name TEXT PRIMARY KEY, value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS maintenance_run (
                id INTEGER PRIMARY KEY CHECK (id=1), started_at REAL,
                finished_at REAL, last_success_at REAL, error TEXT
            );
        """)
        for table in ("targets", "publications"):
            columns = {row[1] for row in self.db.execute(f"PRAGMA table_info({table})")}
            if "since" not in columns:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN since REAL")
        self.db.commit()

    def run_started(self):
        with self.db:
            self.db.execute(
                "INSERT INTO maintenance_run(id,started_at) VALUES (1,?) "
                "ON CONFLICT(id) DO UPDATE SET started_at=excluded.started_at,finished_at=NULL",
                (time.time(),),
            )

    def run_finished(self, errors):
        now = time.time()
        with self.db:
            self.db.execute(
                "UPDATE maintenance_run SET finished_at=?,error=?, "
                "last_success_at=CASE WHEN ? IS NULL THEN ? ELSE last_success_at END WHERE id=1",
                (
                    now,
                    "\n".join(errors) if errors else None,
                    "\n".join(errors) if errors else None,
                    now,
                ),
            )

    def close(self):
        self.db.close()

    def enqueue(self, job_id, source, artifact, targets, reopen=()):
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO jobs VALUES (?, ?, ?)",
                (job_id, source, json.dumps(artifact)),
            )
            self.db.executemany(
                "INSERT OR IGNORE INTO targets(job,repo,since) VALUES (?,?,?)",
                [(job_id, target, time.time()) for target in targets],
            )

            self.db.executemany(
                "UPDATE targets SET status='pending',error=NULL,since=? WHERE job=? AND repo=? AND status='complete'",
                [(time.time(), job_id, target) for target in reopen],
            )

    def pending(self):
        return self.db.execute("""SELECT jobs.*, targets.repo FROM jobs JOIN targets
            ON jobs.id=targets.job WHERE targets.status='pending' ORDER BY jobs.rowid,targets.repo""").fetchall()

    def target(self, job_id, repo, status, error=None):
        with self.db:
            self.db.execute(
                "UPDATE targets SET since=CASE WHEN status=? THEN COALESCE(since,?) ELSE ? END, "
                "status=?,error=? WHERE job=? AND repo=?",
                (status, time.time(), time.time(), status, error, job_id, repo),
            )

    def dirty(self, repo, error=None):
        with self.db:
            self.db.execute(
                "INSERT INTO publications(repo,error,since) VALUES (?,?,?) "
                "ON CONFLICT(repo) DO UPDATE SET error=excluded.error,since=COALESCE(since,excluded.since)",
                (repo, error, time.time()),
            )

    def published(self, repo):
        with self.db:
            self.db.execute("DELETE FROM publications WHERE repo=?", (repo,))

    def publications(self):
        return [row[0] for row in self.db.execute("SELECT repo FROM publications ORDER BY repo")]

    def checked(self, source, timestamp):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO checks VALUES (?,?)", (source, timestamp))

    def last_check(self, source):
        row = self.db.execute("SELECT checked_at FROM checks WHERE source=?", (source,)).fetchone()
        return row[0] if row else None

    def clear_flag(self, name):
        with self.db:
            self.db.execute("DELETE FROM flags WHERE name=?", (name,))

    def flag(self, name, value=None):
        if value is None:
            row = self.db.execute("SELECT value FROM flags WHERE name=?", (name,)).fetchone()
            return row[0] if row else None
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO flags VALUES (?,?)", (name, value))


def status(directory):
    path = Path(directory) / "state.sqlite3"
    if not path.exists():
        return {
            "tasks": [],
            "publications": [],
            "checks": [],
            "metadata_pending": False,
            "source_errors": [],
        }
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        return {
            "tasks": [
                dict(row)
                for row in connection.execute(
                    "SELECT jobs.id,jobs.source,targets.repo,targets.status,targets.error FROM jobs JOIN targets ON jobs.id=targets.job ORDER BY jobs.rowid,targets.repo"
                )
            ],
            "publications": [dict(row) for row in connection.execute("SELECT * FROM publications")],
            "checks": [dict(row) for row in connection.execute("SELECT * FROM checks")],
            "source_errors": [
                json.loads(row[0])
                for row in connection.execute(
                    "SELECT value FROM flags WHERE name LIKE 'source:%' ORDER BY name"
                )
            ],
            "metadata_pending": connection.execute(
                "SELECT value FROM flags WHERE name='metadata'"
            ).fetchone()
            is not None,
        }
    finally:
        connection.close()


def health_state(directory):
    """Read one consistent snapshot, including databases from before health tracking."""
    path = Path(directory) / "state.sqlite3"
    if not path.is_file():
        raise FileNotFoundError(f"Missing maintenance state database: {path}")
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("BEGIN")
        tables = {
            row[0]
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        result = {
            "tasks": [dict(row) for row in connection.execute("SELECT * FROM targets")],
            "publications": [dict(row) for row in connection.execute("SELECT * FROM publications")],
            "checks": [dict(row) for row in connection.execute("SELECT * FROM checks")],
            "flags": {row[0]: row[1] for row in connection.execute("SELECT name,value FROM flags")},
            "run": None,
        }
        if "maintenance_run" in tables:
            row = connection.execute("SELECT * FROM maintenance_run WHERE id=1").fetchone()
            result["run"] = dict(row) if row else None
        return result
    finally:
        connection.close()
