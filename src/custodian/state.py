"""Durable task progress; aptly remains the package inventory authority."""

import json
import sqlite3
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
        """)
        self.db.commit()

    def close(self):
        self.db.close()

    def enqueue(self, job_id, source, artifact, targets, reopen=()):
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO jobs VALUES (?, ?, ?)",
                (job_id, source, json.dumps(artifact)),
            )
            self.db.executemany(
                "INSERT OR IGNORE INTO targets(job,repo) VALUES (?,?)",
                [(job_id, target) for target in targets],
            )

            self.db.executemany(
                "UPDATE targets SET status='pending',error=NULL WHERE job=? AND repo=? AND status='complete'",
                [(job_id, target) for target in reopen],
            )

    def pending(self):
        return self.db.execute("""SELECT jobs.*, targets.repo FROM jobs JOIN targets
            ON jobs.id=targets.job WHERE targets.status='pending' ORDER BY jobs.rowid,targets.repo""").fetchall()

    def target(self, job_id, repo, status, error=None):
        with self.db:
            self.db.execute(
                "UPDATE targets SET status=?,error=? WHERE job=? AND repo=?",
                (status, error, job_id, repo),
            )

    def dirty(self, repo, error=None):
        with self.db:
            self.db.execute(
                "INSERT INTO publications VALUES (?,?) ON CONFLICT(repo) DO UPDATE SET error=excluded.error",
                (repo, error),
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
