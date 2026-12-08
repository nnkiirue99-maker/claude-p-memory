"""Hybrid memory search over chunks: vectors + BM25 keywords, fused by rank, weighted by heat.

    vector  (meaning)  ─┐
                        ├─ RRF (rank fusion, immune to score-scale differences)
    BM25    (keywords) ─┘        × heat weight (0.8..1.0)  + pinned bonus
                                 - drop chunks already verbatim in the prompt
                                 - optional date filter

Two callers, two rules ("the catalog is free, details are fetched"):
  * catalog()  every turn, titles only, warm=False / track=True  -> passive warming
  * recall     on demand, original text, warm=True               -> active warming
"""
import re

from . import bm25 as _bm25
from . import chunks as _chunks
from . import heat as _heat
from . import history as _history

_K = 60                 # RRF constant
VEC_MIN = 0.30          # cosine floor for the vector channel
BM25_MIN = 0.30         # normalized BM25 floor for keyword-only candidates


def _cos(a, b):
    import numpy as np
    return float(np.dot(np.frombuffer(a, dtype=np.float32), np.frombuffer(b, dtype=np.float32)))


def search(conn, query, limit=8, session_id=None, date=None, warm=True, track=True, embed='auto'):
    query = (query or '').strip()
    if not query:
        return []
    rows = conn.execute('SELECT * FROM chunks WHERE invalidated = 0 ORDER BY id').fetchall()
    if not rows:
        return []
    cut = _history.context_cut(conn, session_id) if session_id else None

    def eligible(r):
        # filter BEFORE scoring: chunks already verbatim in the prompt must not set the scale
        if date and not str(r['created_at'] or '').startswith(date):
            return False
        return not (cut is not None and r['session_id'] == session_id and r['msg_id_end'] > cut)
    cand = {}

    embedder = _chunks.get_embedder() if embed == 'auto' else embed
    if embedder:
        qv = embedder([query], is_query=True)[0]
        for r in rows:
            if r['embedding'] and eligible(r):
                sim = _cos(qv, r['embedding'])
                if sim > VEC_MIN:
                    cand[r['id']] = {'row': r, 'vec': sim, 'kw': 0.0}

    scores = _bm25.index_for(rows).score(query)
    ok = [eligible(r) for r in rows]
    top = max((s for s, e in zip(scores, ok) if e), default=0)
    if top > 0:
        for r, s, e in zip(rows, scores, ok):
            if s <= 0 or not e:
                continue
            norm = s / top
            if r['id'] in cand:
                cand[r['id']]['kw'] = norm
            elif norm > BM25_MIN:
                cand[r['id']] = {'row': r, 'vec': 0.0, 'kw': norm}

    items = list(cand.values())
    rrf = {}
    for key in ('vec', 'kw'):
        ranked = sorted((x for x in items if x[key] > 0), key=lambda x: -x[key])
        for rank, x in enumerate(ranked):
            rrf[id(x)] = rrf.get(id(x), 0) + 1.0 / (_K + rank + 1)
    best = max(rrf.values()) if rrf else 1.0
    results = []
    for x in items:
        r = x['row']
        score = rrf.get(id(x), 0) / best * _heat.weight(r['heat'])
        if r['pinned']:
            score += 0.15
        results.append({'id': r['id'], 'score': score, 'created_at': r['created_at'] or '',
                        'session_id': r['session_id'], 'text': r['chunk_text'],
                        'title': r['summary'] or r['chunk_text'], 'heat': r['heat'],
                        'vec': x['vec'], 'kw': x['kw']})
    results.sort(key=lambda x: (-x['score'], -x['id']))
    final = results[:limit]
    ids = [x['id'] for x in final]
    if warm and ids:
        _heat.warm_up(ids, conn)
    if track and ids:
        _heat.track_daily_hits(ids, conn)
    return final


def catalog(conn, messages, session_id=None, limit=8):
    """Per-turn memory index: one line per related chunk, titles only (~150 tokens).
    Goes into the dynamic block (after the cache breakpoint). Browsing is not remembering:
    warm=False here; only `recall` (actually opening one) warms a memory."""
    parts = []
    for m in list(messages)[-4:]:
        c = m.get('content', '')
        if isinstance(c, list):
            c = ' '.join(b.get('text', '') for b in c if isinstance(b, dict) and b.get('type') == 'text')
        parts.append(c)
    query = re.sub(r'\[\d\d-\d\d \d\d:\d\d\]', ' ', ' '.join(p for p in parts if p)).strip()
    if not query:
        return ''
    try:
        hits = search(conn, query, limit=limit, session_id=session_id, warm=False, track=True)
    except Exception:
        return ''
    if not hits:
        return ''
    lines = [f"- [{h['created_at'][:10]}] {h['title'][:42].replace(chr(10), ' ')}" for h in hits]
    return ('【记忆目录】以下是和当前话题相关的旧记忆索引（只有标题）。'
            '想看任何一条的完整内容或原话，用 recall 工具：\n' + '\n'.join(lines))
