"""
Database connection and schema management for Marriage Calculator.

Auto-detection logic:
  1. If DB_BACKEND env var is set to "postgres" or "sqlite", use that.
  2. Otherwise try Postgres on localhost; fall back to SQLite if unavailable.
"""

import os
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path

DB_HOST     = os.environ.get("DB_HOST", "localhost")
DB_PORT     = os.environ.get("DB_PORT", "5432")
DB_NAME     = os.environ.get("DB_NAME", "marriage_calculator")
DB_USER     = os.environ.get("DB_USER", "postgres")
DB_PASSWORD = os.environ.get("DB_PASSWORD", "")

SQLITE_PATH = os.environ.get(
    "SQLITE_PATH",
    str(Path(__file__).parent / "marriage_calculator.db"),
)

DB_BACKEND: str = "sqlite"


# ── Backend detection ─────────────────────────────────────────────────────────

def _try_postgres() -> bool:
    try:
        import psycopg2
        conn = psycopg2.connect(
            host=DB_HOST, port=DB_PORT, dbname="postgres",
            user=DB_USER, password=DB_PASSWORD, connect_timeout=2,
        )
        conn.close()
        return True
    except Exception:
        return False


def _detect_backend() -> str:
    forced = os.environ.get("DB_BACKEND", "").lower()
    print(f"DB_BACKEND={forced}")
    if forced in ("postgres", "postgresql"):
        return "postgres"
    if forced == "sqlite":
        return "sqlite"
    return "postgres" if _try_postgres() else "sqlite"


DB_BACKEND = _detect_backend()


# ── SQLite connection wrapper ─────────────────────────────────────────────────

class _SQLiteConn:
    def __init__(self, path: str):
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self.autocommit = False

    def cursor(self):   return _SQLiteCursor(self._conn.cursor())
    def commit(self):   self._conn.commit()
    def rollback(self): self._conn.rollback()
    def close(self):    self._conn.close()


class _SQLiteCursor:
    def __init__(self, cur):
        self._cur = cur
        self.lastrowid = None

    def execute(self, sql, params=()):
        sql = sql.replace("%s", "?")
        self._cur.execute(sql, params)
        self.lastrowid = self._cur.lastrowid
        return self

    def fetchone(self):
        row = self._cur.fetchone()
        return dict(row) if row else None

    def fetchall(self):
        return [dict(r) for r in self._cur.fetchall()]

    def close(self): self._cur.close()


# ── Public helpers ────────────────────────────────────────────────────────────

def get_connection():
    """A raw, unpooled connection. Only used for schema setup and migrations;
    application code should use `db()` instead."""
    if DB_BACKEND == "postgres":
        import psycopg2
        from psycopg2.extras import RealDictCursor
        return psycopg2.connect(
            host=DB_HOST, port=DB_PORT, dbname=DB_NAME,
            user=DB_USER, password=DB_PASSWORD,
            cursor_factory=RealDictCursor,
        )
    return _SQLiteConn(SQLITE_PATH)


_pg_pool = None
_pg_pool_lock = threading.Lock()


def _get_pg_pool():
    """Lazily create a thread-safe Postgres connection pool (reused across requests)."""
    global _pg_pool
    if _pg_pool is None:
        with _pg_pool_lock:
            if _pg_pool is None:
                from psycopg2.pool import ThreadedConnectionPool
                from psycopg2.extras import RealDictCursor
                _pg_pool = ThreadedConnectionPool(
                    1, int(os.environ.get("DB_POOL_MAX", "10")),
                    host=DB_HOST, port=DB_PORT, dbname=DB_NAME,
                    user=DB_USER, password=DB_PASSWORD,
                    cursor_factory=RealDictCursor,
                )
    return _pg_pool


@contextmanager
def db():
    """
    Yield a cursor inside one transaction:
      with db() as cur:
          cur.execute(...)
    Commits when the block finishes, rolls back if it raises, and always
    releases the connection (back to the pool on Postgres).
    """
    if DB_BACKEND == "postgres":
        import psycopg2
        pool = _get_pg_pool()
        conn = pool.getconn()
    else:
        conn = _SQLiteConn(SQLITE_PATH)
    cur = conn.cursor()
    broken = False
    try:
        yield cur
        conn.commit()
    except Exception as exc:
        try:
            conn.rollback()
        except Exception:
            broken = True
        if DB_BACKEND == "postgres" and isinstance(exc, (psycopg2.OperationalError, psycopg2.InterfaceError)):
            broken = True  # e.g. the server dropped the connection; don't reuse it
        raise
    finally:
        try:
            cur.close()
        except Exception:
            pass
        if DB_BACKEND == "postgres":
            pool.putconn(conn, close=broken or bool(conn.closed))
        else:
            conn.close()


def bool_val(v: bool) -> bool | int:
    """The boolean representation the active backend expects (SQLite has no BOOLEAN)."""
    return bool(v) if DB_BACKEND == "postgres" else (1 if v else 0)


def insert_returning(cur, sql_pg: str, sql_sqlite: str, params: tuple) -> dict:
    if DB_BACKEND == "postgres":
        cur.execute(sql_pg, params)
        return dict(cur.fetchone())
    cur.execute(sql_sqlite, params)
    rowid = cur.lastrowid
    table = sql_sqlite.strip().split()[2]
    cur.execute(f"SELECT * FROM {table} WHERE rowid = %s", (rowid,))
    return dict(cur.fetchone())


def where_in(column: str, values: list):
    if DB_BACKEND == "postgres":
        return f"{column} = ANY(%s)", (values,)
    ph = ",".join(["%s"] * len(values))
    return f"{column} IN ({ph})", tuple(values)


# ── Schema ────────────────────────────────────────────────────────────────────

_SCHEMA_PG = [
    """CREATE TABLE IF NOT EXISTS users (
        id         SERIAL PRIMARY KEY,
        name       TEXT NOT NULL UNIQUE,
        pin_hash   TEXT NOT NULL,
        created_at TIMESTAMPTZ DEFAULT NOW()
    )""",
    """CREATE TABLE IF NOT EXISTS games (
        id              SERIAL PRIMARY KEY,
        user_id         INTEGER REFERENCES users(id) ON DELETE CASCADE,
        name            TEXT NOT NULL,
        join_code       TEXT UNIQUE,
        created_at      TIMESTAMPTZ DEFAULT NOW(),
        is_active       BOOLEAN DEFAULT TRUE,
        stake_per_point    NUMERIC(10,2) DEFAULT 0.25,
        currency           TEXT DEFAULT 'USD',
        allow_better_game  BOOLEAN DEFAULT FALSE,
        penalty_seen       INTEGER DEFAULT 3,
        penalty_unseen     INTEGER DEFAULT 10,
        duplee_bonus       INTEGER DEFAULT 0,
        penalty_punish     INTEGER DEFAULT 15
    )""",
    """CREATE TABLE IF NOT EXISTS players (
        id        SERIAL PRIMARY KEY,
        game_id   INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
        name      TEXT NOT NULL,
        position  INTEGER NOT NULL,
        is_active BOOLEAN DEFAULT TRUE,
        UNIQUE(game_id, position)
    )""",
    """CREATE TABLE IF NOT EXISTS hands (
        id          SERIAL PRIMARY KEY,
        game_id     INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
        hand_number INTEGER NOT NULL,
        better_game BOOLEAN DEFAULT FALSE,
        played_at   TIMESTAMPTZ DEFAULT NOW(),
        client_id   TEXT,            -- set by the phone so retried saves are not duplicated
        UNIQUE(game_id, hand_number)
    )""",
    """CREATE TABLE IF NOT EXISTS hand_entries (
        id        SERIAL PRIMARY KEY,
        hand_id   INTEGER NOT NULL REFERENCES hands(id) ON DELETE CASCADE,
        player_id INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
        status    TEXT NOT NULL CHECK (status IN ('seen','unseen','duplee')),
        maal      INTEGER NOT NULL DEFAULT 0,
        points    INTEGER NOT NULL DEFAULT 0,
        is_winner BOOLEAN NOT NULL DEFAULT FALSE,
        is_punished BOOLEAN NOT NULL DEFAULT FALSE,
        UNIQUE(hand_id, player_id)
    )""",
    """CREATE TABLE IF NOT EXISTS game_members (
        game_id    INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
        user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        joined_at  TIMESTAMPTZ DEFAULT NOW(),
        is_admin   BOOLEAN NOT NULL DEFAULT FALSE,
        PRIMARY KEY (game_id, user_id)
    )""",
    # Indexes for common query patterns
    "CREATE INDEX IF NOT EXISTS idx_players_game_id   ON players(game_id)",
    "CREATE INDEX IF NOT EXISTS idx_hands_game_id     ON hands(game_id)",
    "CREATE INDEX IF NOT EXISTS idx_hand_entries_hand ON hand_entries(hand_id)",
    "CREATE INDEX IF NOT EXISTS idx_hand_entries_player ON hand_entries(player_id)",
    "CREATE INDEX IF NOT EXISTS idx_game_members_user ON game_members(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_games_user_id     ON games(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_hands_game_hand    ON hands(game_id, hand_number DESC)",
]

_SCHEMA_SQLITE = [
    """CREATE TABLE IF NOT EXISTS users (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        name       TEXT NOT NULL UNIQUE,
        pin_hash   TEXT NOT NULL,
        created_at TEXT DEFAULT (datetime('now'))
    )""",
    """CREATE TABLE IF NOT EXISTS games (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id         INTEGER REFERENCES users(id) ON DELETE CASCADE,
        name            TEXT NOT NULL,
        join_code       TEXT UNIQUE,
        created_at      TEXT DEFAULT (datetime('now')),
        is_active       INTEGER DEFAULT 1,
        stake_per_point    REAL DEFAULT 0.25,
        currency           TEXT DEFAULT 'USD',
        allow_better_game  INTEGER DEFAULT 0,
        penalty_seen       INTEGER DEFAULT 3,
        penalty_unseen     INTEGER DEFAULT 10,
        duplee_bonus       INTEGER DEFAULT 0,
        penalty_punish     INTEGER DEFAULT 15
    )""",
    """CREATE TABLE IF NOT EXISTS players (
        id        INTEGER PRIMARY KEY AUTOINCREMENT,
        game_id   INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
        name      TEXT NOT NULL,
        position  INTEGER NOT NULL,
        is_active INTEGER DEFAULT 1,
        UNIQUE(game_id, position)
    )""",
    """CREATE TABLE IF NOT EXISTS hands (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        game_id     INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
        hand_number INTEGER NOT NULL,
        better_game INTEGER DEFAULT 0,
        played_at   TEXT DEFAULT (datetime('now')),
        client_id   TEXT,            -- set by the phone so retried saves are not duplicated
        UNIQUE(game_id, hand_number)
    )""",
    """CREATE TABLE IF NOT EXISTS hand_entries (
        id        INTEGER PRIMARY KEY AUTOINCREMENT,
        hand_id   INTEGER NOT NULL REFERENCES hands(id) ON DELETE CASCADE,
        player_id INTEGER NOT NULL REFERENCES players(id) ON DELETE CASCADE,
        status    TEXT NOT NULL CHECK (status IN ('seen','unseen','duplee')),
        maal      INTEGER NOT NULL DEFAULT 0,
        points    INTEGER NOT NULL DEFAULT 0,
        is_winner INTEGER NOT NULL DEFAULT 0,
        is_punished INTEGER NOT NULL DEFAULT 0,
        UNIQUE(hand_id, player_id)
    )""",
    """CREATE TABLE IF NOT EXISTS game_members (
        game_id   INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE,
        user_id   INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        joined_at TEXT DEFAULT (datetime('now')),
        is_admin  INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (game_id, user_id)
    )""",
    # Indexes for common query patterns
    "CREATE INDEX IF NOT EXISTS idx_players_game_id    ON players(game_id)",
    "CREATE INDEX IF NOT EXISTS idx_hands_game_id      ON hands(game_id)",
    "CREATE INDEX IF NOT EXISTS idx_hand_entries_hand  ON hand_entries(hand_id)",
    "CREATE INDEX IF NOT EXISTS idx_hand_entries_player ON hand_entries(player_id)",
    "CREATE INDEX IF NOT EXISTS idx_game_members_user  ON game_members(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_games_user_id      ON games(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_hands_game_hand     ON hands(game_id, hand_number DESC)",
]

_MIGRATIONS_PG = [
    "ALTER TABLE players ADD COLUMN IF NOT EXISTS is_active BOOLEAN DEFAULT TRUE",
    "ALTER TABLE hands   ADD COLUMN IF NOT EXISTS better_game BOOLEAN DEFAULT FALSE",
    "CREATE TABLE IF NOT EXISTS users (id SERIAL PRIMARY KEY, name TEXT NOT NULL UNIQUE, pin_hash TEXT NOT NULL, created_at TIMESTAMPTZ DEFAULT NOW())",
    "ALTER TABLE games ADD COLUMN IF NOT EXISTS user_id INTEGER REFERENCES users(id) ON DELETE CASCADE",
    "ALTER TABLE games ADD COLUMN IF NOT EXISTS join_code TEXT UNIQUE",
    "CREATE TABLE IF NOT EXISTS game_members (game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, joined_at TIMESTAMPTZ DEFAULT NOW(), PRIMARY KEY (game_id, user_id))",
    "ALTER TABLE games ADD COLUMN IF NOT EXISTS stake_per_point NUMERIC(10,2) DEFAULT 0.25",
    "ALTER TABLE games ADD COLUMN IF NOT EXISTS currency TEXT DEFAULT 'USD'",
    "UPDATE games SET stake_per_point = 0.25 WHERE stake_per_point IS NULL",
    "UPDATE games SET currency = 'USD' WHERE currency IS NULL",
    "ALTER TABLE games ADD COLUMN IF NOT EXISTS allow_better_game BOOLEAN DEFAULT FALSE",
    "ALTER TABLE games ADD COLUMN IF NOT EXISTS penalty_seen INTEGER DEFAULT 3",
    "ALTER TABLE games ADD COLUMN IF NOT EXISTS penalty_unseen INTEGER DEFAULT 10",
    "ALTER TABLE games ADD COLUMN IF NOT EXISTS duplee_bonus INTEGER DEFAULT 0",
    "ALTER TABLE games ADD COLUMN IF NOT EXISTS penalty_punish INTEGER DEFAULT 15",
    "ALTER TABLE hand_entries ADD COLUMN IF NOT EXISTS is_punished BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE game_members ADD COLUMN IF NOT EXISTS is_admin BOOLEAN NOT NULL DEFAULT FALSE",
    "ALTER TABLE hands ADD COLUMN IF NOT EXISTS client_id TEXT",
    # Index lives here (not in the schema) so it runs after the column exists on old databases
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_hands_client_id ON hands(game_id, client_id)",
    "UPDATE games SET allow_better_game = FALSE WHERE allow_better_game IS NULL",
    "UPDATE games SET penalty_seen = 3 WHERE penalty_seen IS NULL",
    "UPDATE games SET penalty_unseen = 10 WHERE penalty_unseen IS NULL",
    "CREATE INDEX IF NOT EXISTS idx_players_game_id    ON players(game_id)",
    "CREATE INDEX IF NOT EXISTS idx_hands_game_id      ON hands(game_id)",
    "CREATE INDEX IF NOT EXISTS idx_hand_entries_hand  ON hand_entries(hand_id)",
    "CREATE INDEX IF NOT EXISTS idx_hand_entries_player ON hand_entries(player_id)",
    "CREATE INDEX IF NOT EXISTS idx_game_members_user  ON game_members(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_games_user_id      ON games(user_id)",
]

_MIGRATIONS_SQLITE = [
    "ALTER TABLE players ADD COLUMN is_active INTEGER DEFAULT 1",
    "ALTER TABLE hands   ADD COLUMN better_game INTEGER DEFAULT 0",
    "CREATE TABLE IF NOT EXISTS users (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE, pin_hash TEXT NOT NULL, created_at TEXT DEFAULT (datetime('now')))",
    "ALTER TABLE games ADD COLUMN user_id INTEGER REFERENCES users(id) ON DELETE CASCADE",
    "ALTER TABLE games ADD COLUMN join_code TEXT UNIQUE",
    "CREATE TABLE IF NOT EXISTS game_members (game_id INTEGER NOT NULL REFERENCES games(id) ON DELETE CASCADE, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, joined_at TEXT DEFAULT (datetime('now')), PRIMARY KEY (game_id, user_id))",
    "ALTER TABLE games ADD COLUMN stake_per_point REAL DEFAULT 0.25",
    "ALTER TABLE games ADD COLUMN currency TEXT DEFAULT 'USD'",
    "UPDATE games SET stake_per_point = 0.25 WHERE stake_per_point IS NULL",
    "UPDATE games SET currency = 'USD' WHERE currency IS NULL",
    "ALTER TABLE games ADD COLUMN allow_better_game INTEGER DEFAULT 0",
    "ALTER TABLE games ADD COLUMN penalty_seen INTEGER DEFAULT 3",
    "ALTER TABLE games ADD COLUMN penalty_unseen INTEGER DEFAULT 10",
    "ALTER TABLE games ADD COLUMN duplee_bonus INTEGER DEFAULT 0",
    "ALTER TABLE games ADD COLUMN penalty_punish INTEGER DEFAULT 15",
    "ALTER TABLE hand_entries ADD COLUMN is_punished INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE game_members ADD COLUMN is_admin INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE hands ADD COLUMN client_id TEXT",
    # Index lives here (not in the schema) so it runs after the column exists on old databases
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_hands_client_id ON hands(game_id, client_id)",
    "UPDATE games SET allow_better_game = 0 WHERE allow_better_game IS NULL",
    "UPDATE games SET penalty_seen = 3 WHERE penalty_seen IS NULL",
    "UPDATE games SET penalty_unseen = 10 WHERE penalty_unseen IS NULL",
    "CREATE INDEX IF NOT EXISTS idx_players_game_id    ON players(game_id)",
    "CREATE INDEX IF NOT EXISTS idx_hands_game_id      ON hands(game_id)",
    "CREATE INDEX IF NOT EXISTS idx_hand_entries_hand  ON hand_entries(hand_id)",
    "CREATE INDEX IF NOT EXISTS idx_hand_entries_player ON hand_entries(player_id)",
    "CREATE INDEX IF NOT EXISTS idx_game_members_user  ON game_members(user_id)",
    "CREATE INDEX IF NOT EXISTS idx_games_user_id      ON games(user_id)",
]


def _run_migrations(cur, conn):
    migrations = _MIGRATIONS_PG if DB_BACKEND == "postgres" else _MIGRATIONS_SQLITE
    for stmt in migrations:
        try:
            cur.execute(stmt)
            conn.commit()
        except Exception:
            if DB_BACKEND == "postgres":
                conn.rollback()


def _ensure_postgres_db():
    import psycopg2
    conn = psycopg2.connect(
        host=DB_HOST, port=DB_PORT, dbname="postgres",
        user=DB_USER, password=DB_PASSWORD,
    )
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute("SELECT 1 FROM pg_database WHERE datname = %s", (DB_NAME,))
    if not cur.fetchone():
        cur.execute(f'CREATE DATABASE "{DB_NAME}"')
        print(f"[db] Created Postgres database '{DB_NAME}'.")
    else:
        print(f"[db] Postgres database '{DB_NAME}' already exists.")
    cur.close()
    conn.close()


def init_db():
    """Create DB + schema, then run any pending migrations."""
    schema = _SCHEMA_PG if DB_BACKEND == "postgres" else _SCHEMA_SQLITE

    if DB_BACKEND == "postgres":
        _ensure_postgres_db()
        print("[db] Using Postgres.")
    else:
        print(f"[db] Using SQLite at {SQLITE_PATH}")

    conn = get_connection()
    cur = conn.cursor()
    for stmt in schema:
        cur.execute(stmt)
    conn.commit()

    _run_migrations(cur, conn)

    cur.close()
    conn.close()
    print("[db] Schema ready.")
