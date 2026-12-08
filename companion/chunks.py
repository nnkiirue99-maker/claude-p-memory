"""Chunks: the long-term, word-for-word memory.

Every CHUNK_SIZE consecutive messages of a session become one row in `chunks`
(original text kept). The rolling summary forgets details by design; the chunks never
do. recall / the catalog search the chunks, so "what exactly did she say on 11-30"
is always one tool call away, no matter how many times the summary was rewritten.

Run `python -m companion.maintain` from cron (e.g. every 10 minutes) to chunk new messages.

Coverage is tracked by id intervals, not by "max id so far": a message is new iff no chunk
of its session covers it. That also fills holes (deleted/failed chunks) and old sessions.
"""
import bisect
from collections import defaultdict

from . import config
from . import db as _db

_MODEL = None


def get_embedder():
    """-> callable(list[str], is_query) -> list[bytes] or None when no model is installed."""
    global _MODEL
    if not config.EMBED_MODEL:
        return None
    if _MODEL is None:
        try:
            from sentence_transformers import SentenceTransformer  # type: ignore
            _MODEL = SentenceTransformer(config.EMBED_MODEL)
        except Exception:
            _MODEL = False
    if not _MODEL:
        return None
    import numpy as np

    def embed(texts, is_query=False):
        if is_query:
            texts = [config.EMBED_QUERY_PREFIX + t for t in texts]
        vecs = _MODEL.encode(texts, normalize_embeddings=True, batch_size=32)
        return [np.asarray(v, dtype=np.float32).tobytes() for v in vecs]
    return embed


def uncovered_ids(conn, session_id=None):
    where, args = ('WHERE session_id=?', (session_id,)) if session_id is not None else ('', ())
    spans = defaultdict(list)
    for r in conn.execute(f'SELECT session_id, msg_id_start, msg_id_end FROM chunks {where}', args):
        spans[r[0]].append((r[1], r[2]))
    merged = {}
    for sid, lst in spans.items():
        lst.sort()
        starts, ends = [], []
        for a, b in lst:
            if starts and a <= ends[-1] + 1:
                ends[-1] = max(ends[-1], b)
            else:
                starts.append(a)
                ends.append(b)
        merged[sid] = (starts, ends)
    out = []
    for mid, sid in conn.execute(f'SELECT id, session_id FROM messages {where} ORDER BY id', args):
        se = merged.get(sid)
        if se:
            i = bisect.bisect_right(se[0], mid) - 1
            if i >= 0 and se[1][i] >= mid:
                continue
        out.append(mid)
    return out


def chunk_text(rows):
    lines = []
    for m in rows:
        who = config.USER_NAME if m['role'] == 'user' else config.AI_NAME
        lines.append(f"{who}: {m['content'][:200]}")
    return '\n'.join(lines)


def build_chunks(conn=None, size=None, flush=False, summarize=None, embed='auto'):
    """Chunk every uncovered message. Only full chunks unless flush=True, so a chunk is
    never split in the middle of a conversation that is still going.
    summarize: optional callable(text) -> one-line title for the catalog.
    Returns the number of chunks written."""
    own = conn is None
    conn = conn or _db.connect()
    size = size or config.CHUNK_SIZE
    embedder = get_embedder() if embed == 'auto' else embed
    try:
        ids = uncovered_ids(conn)
        if not ids:
            return 0
        rows = []
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            rows += conn.execute(f"SELECT * FROM messages WHERE id IN ({','.join('?' * len(part))})",
                                 part).fetchall()
        by_session = defaultdict(list)
        for r in sorted(rows, key=lambda r: (r['session_id'], r['id'])):
            by_session[r['session_id']].append(r)
        new = []
        for sid, msgs in by_session.items():
            for i in range(0, len(msgs), size):
                part = msgs[i:i + size]
                if len(part) < size and not flush:
                    break
                text = chunk_text(part)
                new.append({'session_id': sid, 'start': part[0]['id'], 'end': part[-1]['id'],
                            'text': text, 'created_at': part[0]['created_at'],
                            'summary': (summarize(text) or '').strip() if summarize else ''})
        vecs = embedder([c['text'][:500] for c in new]) if (embedder and new) else [None] * len(new)
        for c, v in zip(new, vecs):
            conn.execute("INSERT INTO chunks(session_id, msg_id_start, msg_id_end, chunk_text, summary, "
                         "embedding, created_at) VALUES (?,?,?,?,?,?,?)",
                         (c['session_id'], c['start'], c['end'], c['text'], c['summary'], v, c['created_at']))
        conn.commit()
        return len(new)
    finally:
        if own:
            conn.close()
