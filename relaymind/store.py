import json
import sqlite3
from contextlib import contextmanager

SCHEMA = """
CREATE TABLE projects(
    id INTEGER PRIMARY KEY, ref TEXT UNIQUE, goal TEXT NOT NULL, base TEXT NOT NULL,
    policy TEXT DEFAULT 'offline', paused INTEGER DEFAULT 0
);
CREATE TABLE tasks(
    id INTEGER PRIMARY KEY, project INTEGER REFERENCES projects,
    objective TEXT NOT NULL, acceptance TEXT NOT NULL,
    dependency INTEGER REFERENCES tasks, state TEXT DEFAULT 'QUEUED',
    fence INTEGER DEFAULT 0
);
CREATE TABLE attempts(
    id INTEGER PRIMARY KEY, task INTEGER REFERENCES tasks,
    provider TEXT DEFAULT 'mock', fence INTEGER, status TEXT,
    UNIQUE(task, fence)
);
CREATE TABLE checkpoints(
    task INTEGER PRIMARY KEY REFERENCES tasks, base TEXT, revision TEXT,
    manifest_hash TEXT, evidence TEXT
);
CREATE TABLE events(
    seq INTEGER PRIMARY KEY, project INTEGER REFERENCES projects,
    type TEXT, payload TEXT, created TEXT DEFAULT CURRENT_TIMESTAMP
);
PRAGMA user_version=1;
"""


MIGRATION_2 = """
ALTER TABLE projects ADD COLUMN privacy TEXT NOT NULL DEFAULT 'private';
ALTER TABLE tasks ADD COLUMN retry_at REAL;
CREATE TABLE provider_state(
    route TEXT PRIMARY KEY, disabled_reason TEXT, cooldown_until REAL,
    transient_failures INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE quota_charges(
    attempt INTEGER NOT NULL REFERENCES attempts,
    route TEXT NOT NULL, dimension TEXT NOT NULL, reserved_at REAL NOT NULL,
    reserved INTEGER NOT NULL, used INTEGER NOT NULL DEFAULT 0, settled_at REAL,
    PRIMARY KEY(attempt, dimension)
);
CREATE INDEX quota_lookup ON quota_charges(route, dimension, settled_at);
CREATE INDEX unsettled_usage ON quota_charges(settled_at) WHERE settled_at IS NULL;
CREATE TABLE provider_drafts(
    attempt INTEGER PRIMARY KEY REFERENCES attempts, body BLOB NOT NULL
);
PRAGMA user_version=2;
"""


MIGRATION_3 = """
ALTER TABLE tasks ADD COLUMN kind TEXT NOT NULL DEFAULT 'work';
CREATE TABLE plans(
    project INTEGER NOT NULL REFERENCES projects, version INTEGER NOT NULL,
    task INTEGER NOT NULL REFERENCES tasks, supervisor TEXT NOT NULL, proposal TEXT NOT NULL,
    PRIMARY KEY(project, version)
);
PRAGMA user_version=3;
"""


MIGRATION_4 = """
ALTER TABLE projects ADD COLUMN coding TEXT;
CREATE TABLE checks(
    attempt INTEGER PRIMARY KEY REFERENCES attempts, revision TEXT, status TEXT NOT NULL,
    exit_code INTEGER, seconds REAL, output BLOB NOT NULL
);
PRAGMA user_version=4;
"""


MIGRATION_5 = """
ALTER TABLE checks ADD COLUMN manifest_hash TEXT;
CREATE TABLE reviews(
    attempt INTEGER PRIMARY KEY REFERENCES attempts, candidate INTEGER NOT NULL REFERENCES attempts,
    review TEXT NOT NULL
);
CREATE INDEX review_of ON reviews(candidate);
PRAGMA user_version=5;
"""


MIGRATION_6 = """
CREATE TABLE dependencies(
    task INTEGER NOT NULL REFERENCES tasks, needs INTEGER NOT NULL REFERENCES tasks, PRIMARY KEY(task, needs)
);
INSERT INTO dependencies SELECT id, dependency FROM tasks WHERE dependency IS NOT NULL;
PRAGMA user_version=6;
"""


MIGRATION_7 = """
ALTER TABLE tasks ADD COLUMN hint TEXT NOT NULL DEFAULT '';
ALTER TABLE tasks ADD COLUMN tries_after INTEGER NOT NULL DEFAULT 0;
PRAGMA user_version=7;
"""


MIGRATION_8 = """
CREATE TABLE handoffs(task INTEGER PRIMARY KEY REFERENCES tasks, base TEXT NOT NULL);
PRAGMA user_version=8;
"""

MIGRATION_9 = """
ALTER TABLE attempts ADD COLUMN kind TEXT;
CREATE INDEX attempts_kind ON attempts(provider, kind);
PRAGMA user_version=9;
"""

MIGRATION_10 = """
ALTER TABLE tasks ADD COLUMN auto_tries INTEGER NOT NULL DEFAULT 0;
PRAGMA user_version=10;
"""


VERSION = 10


class StaleTask(ValueError):
    """Someone else changed the task since it was read."""


def connect(path):
    # Tasks that run at the same time have a connection each and take turns to write.
    db = sqlite3.connect(path, isolation_level=None, timeout=60)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=FULL")
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version == 0:
        db.executescript("BEGIN IMMEDIATE;" + SCHEMA + "COMMIT;")
        version = 1
    if version == 1:
        db.executescript("BEGIN IMMEDIATE;" + MIGRATION_2 + "COMMIT;")
        version = 2
    if version == 2:
        db.executescript("BEGIN IMMEDIATE;" + MIGRATION_3 + "COMMIT;")
        version = 3
    if version == 3:
        db.executescript("BEGIN IMMEDIATE;" + MIGRATION_4 + "COMMIT;")
        version = 4
    if version == 4:
        db.executescript("BEGIN IMMEDIATE;" + MIGRATION_5 + "COMMIT;")
        version = 5
    if version == 5:
        db.executescript("BEGIN IMMEDIATE;" + MIGRATION_6 + "COMMIT;")
        version = 6
    if version == 6:
        db.executescript("BEGIN IMMEDIATE;" + MIGRATION_7 + "COMMIT;")
        version = 7
    if version == 7:
        db.executescript("BEGIN IMMEDIATE;" + MIGRATION_8 + "COMMIT;")
        version = 8
    if version == 8:
        db.executescript("BEGIN IMMEDIATE;" + MIGRATION_9 + "COMMIT;")
        version = 9
    if version == 9:
        db.executescript("BEGIN IMMEDIATE;" + MIGRATION_10 + "COMMIT;")
        version = 10
    elif version != VERSION:
        raise ValueError("Unsupported database version")
    return db


def is_current(path):
    """Whether a database exists that connect() would leave as it is."""
    if not path.exists():
        return False
    db = sqlite3.connect(path, timeout=60)
    try:
        return db.execute("PRAGMA user_version").fetchone()[0] == VERSION
    finally:
        db.close()


@contextmanager
def transaction(db):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise


def event(db, project, kind, **payload):
    db.execute("INSERT INTO events(project,type,payload) VALUES(?,?,?)",
               (project, kind, json.dumps(payload)))
