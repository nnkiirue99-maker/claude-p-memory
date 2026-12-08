"""Memory heat: memories that keep coming back get easier to find, idle ones cool down.

Two levels of reinforcement:
  * active  - the model explicitly opened a memory with `recall`        -> +WARM_STEP
              (at most once per day per memory: being searched often is not the same
               as being important; one argument can otherwise push the wrong memory to max)
  * passive - a memory showed up in the per-turn catalog ("was thought of") -> counted in
              daily_hits, settled once a day as +PASSIVE_STEP x min(count, PASSIVE_CAP)
Then every memory decays a little each day, never below HEAT_FLOOR (so it can come back).
Pinned memories do not decay. Heat only re-weights ranking (x0.8 .. x1.0), it never hides
a memory: a cold memory with the right words still wins.

Everything here fails silently: memory upkeep must never break a chat turn.
"""
from . import db as _db

WARM_STEP = 0.3
PASSIVE_STEP = 0.08
PASSIVE_CAP = 3
HEAT_MAX = 3.0
HEAT_FLOOR = 0.05
DECAY_RATE = 0.98      # per day; ~half-life of a month


def _today(conn):
    return _db.now().strftime('%Y-%m-%d')


def warm_up(chunk_ids, conn=None):
    """Called by recall for the memories it actually returned."""
    own = conn is None
    try:
        conn = conn or _db.connect()
        today, now = _today(conn), _db.now_str()
        for cid in chunk_ids:
            conn.execute(
                "UPDATE chunks SET heat = CASE "
                "WHEN last_recalled IS NOT NULL AND substr(last_recalled,1,10) = ? THEN heat "
                "ELSE MIN(heat + ?, ?) END, last_recalled = ? WHERE id = ?",
                (today, WARM_STEP, HEAT_MAX, now, cid))
        conn.commit()
    except Exception:
        pass
    finally:
        if own and conn is not None:
            conn.close()


def track_daily_hits(chunk_ids, conn=None):
    """Called when memories appear in the catalog. Only counts; heat moves at settle time."""
    own = conn is None
    try:
        conn = conn or _db.connect()
        today = _today(conn)
        for cid in chunk_ids:
            conn.execute("INSERT INTO daily_hits(date, chunk_id, cnt) VALUES (?,?,1) "
                         "ON CONFLICT(date, chunk_id) DO UPDATE SET cnt = cnt + 1", (today, cid))
        conn.commit()
    except Exception:
        pass
    finally:
        if own and conn is not None:
            conn.close()


def settle_daily_hits(conn=None):
    """Turn finished days of daily_hits into passive warmth. Idempotent (meta.last_settle)."""
    own = conn is None
    conn = conn or _db.connect()
    try:
        row = conn.execute("SELECT value FROM meta WHERE key='last_settle'").fetchone()
        last = row['value'] if row else '1970-01-01'
        today = _today(conn)
        rows = conn.execute("SELECT chunk_id, SUM(cnt) AS n FROM daily_hits WHERE date > ? AND date < ? "
                            "GROUP BY chunk_id", (last, today)).fetchall()
        for r in rows:
            conn.execute("UPDATE chunks SET heat = MIN(heat + ?, ?) WHERE id = ? AND invalidated = 0",
                         (PASSIVE_STEP * min(r['n'], PASSIVE_CAP), HEAT_MAX, r['chunk_id']))
        settled = conn.execute("SELECT date(?, '-1 day')", (today,)).fetchone()[0]
        conn.execute("INSERT INTO meta(key, value) VALUES ('last_settle', ?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (settled,))
        conn.execute("DELETE FROM daily_hits WHERE date < date(?, '-30 days')", (today,))
        conn.commit()
        return len(rows)
    finally:
        if own:
            conn.close()


def decay_all(conn=None, rate=DECAY_RATE):
    """Run once a day, AFTER settle_daily_hits."""
    own = conn is None
    conn = conn or _db.connect()
    try:
        n = conn.execute("UPDATE chunks SET heat = MAX(heat * ?, ?) WHERE pinned = 0 AND invalidated = 0",
                         (rate, HEAT_FLOOR)).rowcount
        conn.commit()
        return n
    finally:
        if own:
            conn.close()


def set_pin(chunk_id, pinned=True, conn=None):
    own = conn is None
    conn = conn or _db.connect()
    try:
        conn.execute("UPDATE chunks SET pinned=?, invalidated=0 WHERE id=?", (1 if pinned else 0, chunk_id))
        conn.commit()
    finally:
        if own:
            conn.close()


def weight(heat):
    """Ranking multiplier: hot memories up to x1.0, cold ones down to x0.8."""
    return 0.8 + 0.2 * min(heat or 1.0, 2.0) / 2.0
