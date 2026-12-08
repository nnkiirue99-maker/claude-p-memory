"""SQLite storage. The app (not Claude Code) owns every message ever said."""
import datetime
import os
import sqlite3

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions(
  id INTEGER PRIMARY KEY,
  summary TEXT NOT NULL DEFAULT '',          -- layered summary of everything up to the anchor
  compressed_up_to INTEGER NOT NULL DEFAULT 0 -- anchor: last message id folded into the summary
);
CREATE TABLE IF NOT EXISTS messages(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id INTEGER NOT NULL,
  role TEXT NOT NULL,                        -- 'user' | 'assistant'
  content TEXT NOT NULL,
  created_at TEXT NOT NULL                   -- local time 'YYYY-MM-DD HH:MM:SS', never rewritten
);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, id);
CREATE TABLE IF NOT EXISTS notes(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,                        -- 'fact' | 'promise'
  topic TEXT NOT NULL DEFAULT '',
  content TEXT NOT NULL,
  said_on TEXT DEFAULT '',
  status TEXT NOT NULL DEFAULT 'active',     -- active | superseded | done | dropped
  replaced_by INTEGER,
  created_at TEXT,
  closed_at TEXT
);
-- chunks: every CHUNK_SIZE consecutive messages become one searchable memory
CREATE TABLE IF NOT EXISTS chunks(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id INTEGER NOT NULL,
  msg_id_start INTEGER NOT NULL,
  msg_id_end INTEGER NOT NULL,
  chunk_text TEXT NOT NULL,                  -- the original words, never summarized away
  summary TEXT NOT NULL DEFAULT '',          -- optional one-line title (catalog)
  embedding BLOB,                            -- optional float32 vector
  heat REAL NOT NULL DEFAULT 1.0,            -- 0.05 .. 3.0, see heat.py
  pinned INTEGER NOT NULL DEFAULT 0,
  invalidated INTEGER NOT NULL DEFAULT 0,
  last_recalled TEXT,
  created_at TEXT                            -- time of the chunk's first message
);
CREATE INDEX IF NOT EXISTS idx_chunks_session ON chunks(session_id, msg_id_start);
-- how often each chunk came up in the catalog today (passive warming, settled daily)
CREATE TABLE IF NOT EXISTS daily_hits(
  date TEXT NOT NULL, chunk_id INTEGER NOT NULL, cnt INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(date, chunk_id)
);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
"""


def now():
    return datetime.datetime.utcnow() + datetime.timedelta(hours=config.TZ_HOURS)


def now_str():
    return now().strftime('%Y-%m-%d %H:%M:%S')


def connect(path=None):
    path = path or config.DB_PATH
    d = os.path.dirname(path)
    if d:
        os.makedirs(d, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def ensure_session(conn, session_id):
    conn.execute('INSERT OR IGNORE INTO sessions(id) VALUES (?)', (session_id,))
    conn.commit()


def add_message(conn, session_id, role, content, created_at=None):
    ensure_session(conn, session_id)
    cur = conn.execute('INSERT INTO messages(session_id, role, content, created_at) VALUES (?,?,?,?)',
                       (session_id, role, content, created_at or now_str()))
    conn.commit()
    return cur.lastrowid
