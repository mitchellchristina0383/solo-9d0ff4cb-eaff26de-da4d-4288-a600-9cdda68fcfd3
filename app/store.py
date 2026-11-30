"""SQLite persistence shared by the web, runner and manager processes.

The web process creates previews and records stop requests.  The runner starts
preview processes and records their pid.  The manager owns reclamation.  They
coordinate only through this database, and every check-then-act on a port or a
preview runs inside ``BEGIN IMMEDIATE`` so the resource cannot be used twice.
"""
import os
import sqlite3
import threading
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS previews (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    port             INTEGER NOT NULL,
    pid              INTEGER,
    pid_start        INTEGER,
    token            TEXT NOT NULL DEFAULT '',
    label            TEXT NOT NULL DEFAULT '',
    ttl_seconds      INTEGER NOT NULL,
    created_at       REAL NOT NULL,
    started_at       REAL,
    expires_at       REAL NOT NULL,
    state            TEXT NOT NULL CHECK (state IN
                         ('starting','running','stopping','terminating',
                          'waiting','exited')),
    reason           TEXT NOT NULL DEFAULT '',
    detail           TEXT NOT NULL DEFAULT '',
    stopping_at      REAL,
    sigterm_at       REAL,
    sigkill_at       REAL,
    verify_at        REAL,
    confirm_count    INTEGER NOT NULL DEFAULT 0,
    reclaimed_at     REAL,
    reap_owner       TEXT,
    reap_lease_until REAL,
    -- A preview created with "allow yield" ticked may be reclaimed to make
    -- room for an expedited request.
    allow_yield      INTEGER NOT NULL DEFAULT 0,
    -- 1 for previews born from an expedited ("urgent") request.
    urgent           INTEGER NOT NULL DEFAULT 0,
    -- On a yielding victim: the expedite preview id it gave its port to.
    -- Once set, this preview can never be picked as a victim again.
    yielded_for      INTEGER,
    -- On a waiting expedite row: when the wait started / when it goes stale.
    waiting_since    REAL,
    -- On a waiting expedite row: the port it is waiting to receive.
    granted_port     INTEGER,
    updated_at       REAL NOT NULL
);

-- One row per port the platform reserves.  A claim outlives the preview
-- process: it is removed only after the old instance is proven gone AND the
-- port is proven free.  If another process took the port, the claim is kept
-- (so allocation never assigns it) until that listener disappears.
CREATE TABLE IF NOT EXISTS port_claims (
    port          INTEGER PRIMARY KEY,
    preview_id    INTEGER,
    claimed_at    REAL NOT NULL,
    hold_reported INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS previews_state_idx ON previews(state);
CREATE INDEX IF NOT EXISTS previews_expires_idx ON previews(expires_at);

CREATE TABLE IF NOT EXISTS events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         REAL NOT NULL,
    kind       TEXT NOT NULL,
    preview_id INTEGER,
    message    TEXT NOT NULL
);
"""

ACTIVE_STATES = ("starting", "running", "stopping", "terminating", "waiting")
RECLAIM_STATES = ("starting", "running", "stopping", "terminating")
TERMINAL_STATES = ("exited",)

# Columns added after the first release; an existing database gets them by
# ALTER TABLE, and the state CHECK is widened by rebuilding the table.
_ADDED_COLUMNS = (
    ("allow_yield", "INTEGER NOT NULL DEFAULT 0"),
    ("urgent", "INTEGER NOT NULL DEFAULT 0"),
    ("yielded_for", "INTEGER"),
    ("waiting_since", "REAL"),
    ("granted_port", "INTEGER"),
)

# Full canonical column order of a freshly created previews table.
_PREVIEW_COLUMNS = (
    "id", "port", "pid", "pid_start", "token", "label", "ttl_seconds",
    "created_at", "started_at", "expires_at", "state", "reason", "detail",
    "stopping_at", "sigterm_at", "sigkill_at", "verify_at", "confirm_count",
    "reclaimed_at", "reap_owner", "reap_lease_until", "allow_yield", "urgent",
    "yielded_for", "waiting_since", "granted_port", "updated_at",
)


def now() -> float:
    return time.time()


class Store:
    def __init__(self, db_path: str):
        self.db_path = db_path
        self._local = threading.local()
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        conn = self._connect()
        # Several processes may initialize at the same time on a fresh volume.
        deadline = time.monotonic() + 15
        while True:
            try:
                conn.executescript(SCHEMA)
                conn.commit()
                self._migrate(conn)
                break
            except sqlite3.OperationalError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.2)
        self._local.conn = conn

    def _migrate(self, conn: sqlite3.Connection):
        """Bring an older database up to the current schema in place.

        SQLite cannot alter a CHECK constraint, so when the state constraint
        lacks the ``waiting`` state the previews table is rebuilt inside one
        transaction (the database is a small local demo database).
        """
        existing = {r["name"] for r in conn.execute(
            "PRAGMA table_info(previews)").fetchall()}
        added = [n for n, _decl in _ADDED_COLUMNS if n not in existing]
        check_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='previews'"
        ).fetchone()["sql"]
        needs_rebuild = "'waiting'" not in check_sql
        if not added and not needs_rebuild:
            return
        conn.execute("BEGIN IMMEDIATE")
        try:
            for name, decl in _ADDED_COLUMNS:
                if name in added:
                    conn.execute(
                        f"ALTER TABLE previews ADD COLUMN {name} {decl}")
            if needs_rebuild:
                current = [r["name"] for r in conn.execute(
                    "PRAGMA table_info(previews)").fetchall()]
                copy_cols = [c for c in _PREVIEW_COLUMNS if c in current]
                col_list = ", ".join(copy_cols)
                conn.execute("ALTER TABLE previews RENAME TO previews_old")
                conn.execute(
                    "CREATE TABLE previews ("
                    "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "port INTEGER NOT NULL, pid INTEGER, pid_start INTEGER, "
                    "token TEXT NOT NULL DEFAULT '', "
                    "label TEXT NOT NULL DEFAULT '', "
                    "ttl_seconds INTEGER NOT NULL, "
                    "created_at REAL NOT NULL, started_at REAL, "
                    "expires_at REAL NOT NULL, "
                    "state TEXT NOT NULL CHECK (state IN "
                    "('starting','running','stopping','terminating',"
                    "'waiting','exited')), "
                    "reason TEXT NOT NULL DEFAULT '', "
                    "detail TEXT NOT NULL DEFAULT '', "
                    "stopping_at REAL, sigterm_at REAL, sigkill_at REAL, "
                    "verify_at REAL, confirm_count INTEGER NOT NULL DEFAULT 0, "
                    "reclaimed_at REAL, reap_owner TEXT, reap_lease_until REAL, "
                    "allow_yield INTEGER NOT NULL DEFAULT 0, "
                    "urgent INTEGER NOT NULL DEFAULT 0, "
                    "yielded_for INTEGER, waiting_since REAL, "
                    "granted_port INTEGER, updated_at REAL NOT NULL)")
                conn.execute(
                    f"INSERT INTO previews ({col_list}) "
                    f"SELECT {col_list} FROM previews_old")
                conn.execute("DROP TABLE previews_old")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS previews_state_idx "
                    "ON previews(state)")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS previews_expires_idx "
                    "ON previews(expires_at)")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            self.db_path,
            timeout=30.0,
            isolation_level=None,  # explicit transactions only
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    @property
    def conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._connect()
            self._local.conn = conn
        return conn

    # -- transactions --------------------------------------------------------
    def read(self):
        return _Tx(self.conn, write=False)

    def write(self):
        return _Tx(self.conn, write=True)

    # -- meta ----------------------------------------------------------------
    def get_meta(self, key: str):
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_meta(self, key: str, value) -> None:
        with self.write():
            self.conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, str(value)),
            )

    def update_meta(self, **values) -> None:
        with self.write():
            for key, value in values.items():
                self.conn.execute(
                    "INSERT INTO meta(key, value) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (key, str(value)),
                )

    def preview(self, preview_id: int):
        return self.conn.execute(
            "SELECT * FROM previews WHERE id = ?", (preview_id,)
        ).fetchone()

    def claimed_ports(self) -> set:
        return {r["port"] for r in self.conn.execute("SELECT port FROM port_claims")}


class _Tx:
    def __init__(self, conn: sqlite3.Connection, write: bool):
        self.conn = conn
        self.write = write

    def __enter__(self):
        self.conn.execute("BEGIN IMMEDIATE" if self.write else "BEGIN")
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None:
            self.conn.execute("COMMIT")
        else:
            self.conn.execute("ROLLBACK")
        return False
