"""The `recall` tool: the model opens its own memories.

Two channels, both return ORIGINAL words with dates (never a summary of a summary):
  * semantic - hybrid search over chunks (vector + BM25 + heat). Opening = warming.
  * verbatim - keyword search over every single message, ranked by how rare the matched
               words are (idf), the user's own words x1.5, each hit with ±2 messages of context.
               "What exactly did she say" questions live here.

The tool text tells the model: not finding something does NOT mean it was never said.
Without that line models will happily accuse the user of lying when search misses.
"""
import math
import re

from . import config
from . import history as _history
from . import search as _search

RECALL_TOOL_DEF = {
    "name": "recall",
    "description": (
        "主动翻记忆库。这是你自己的回忆，勤翻，不要等对方要求。"
        "【记忆目录】里出现和当前话题相关的条目，要用到细节就调 recall 拿原文，凭标题脑补等于失忆；"
        "对方提到过去的事、旧约定、说过的话，先 recall 再回答。纯闲聊、细节不影响回复时不用调。"
        "semantic=按意思找相关记忆原文；verbatim=逐字找原话（可给多个词，空格隔开，命中越多越靠前）；auto=两路都查。"
        "翻不到不等于对方没说过：检索会漏。开口说「你没说过」之前必须先 recall，换几组关键词还是没有，"
        "只能说「我没翻到，你再跟我讲一遍」，绝不能说对方没说过。"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "要回忆的内容。语义模式给主题词；逐字模式给确切的词，多个用空格隔开"},
            "mode": {"type": "string", "enum": ["semantic", "verbatim", "auto"], "description": "默认 auto"},
            "date": {"type": "string", "description": "可选，限定日期 YYYY-MM-DD 或月份 YYYY-MM"},
        },
        "required": ["query"],
    },
}


def terms(query):
    out = []
    for t in re.split(r'[\s,，、;；|/]+', query or ''):
        if t and t not in out:
            out.append(t)
    return out[:8]


def verbatim(conn, query, limit=3, date=None, session_id=None):
    ts = terms(query)
    if not ts:
        return []
    likes = ['%' + t + '%' for t in ts]
    weights = [1.0] * len(ts)
    if len(ts) > 1:   # rare words count more than common ones
        row = conn.execute('SELECT COUNT(*), ' + ', '.join(['SUM(content LIKE ?)'] * len(ts))
                           + ' FROM messages', likes).fetchone()
        n = row[0] or 1
        weights = [math.log((n + 1) / ((df or 0) + 1)) + 1e-6 for df in row[1:]]
    score = ' + '.join('(content LIKE ?) * %.4f' % w for w in weights)
    sql = (f"SELECT id, session_id, role, content, created_at, "
           f"({score}) * (CASE WHEN role = 'user' THEN 1.5 ELSE 1.0 END) AS sc "
           f"FROM messages WHERE ({' OR '.join(['content LIKE ?'] * len(ts))}) ")
    args = likes + likes
    if date:
        sql += 'AND created_at LIKE ? '
        args.append(date + '%')
    cut = _history.context_cut(conn, session_id) if session_id else None
    if cut is not None:
        sql += 'AND NOT (session_id = ? AND id > ?) '
        args += [session_id, cut]
    sql += 'ORDER BY sc DESC, id DESC LIMIT ?'
    args.append(limit * 4)
    hits, taken = [], []
    for h in conn.execute(sql, args).fetchall():
        if any(h['session_id'] == s and abs(h['id'] - i) <= 4 for s, i in taken):
            continue          # one hit per stretch of conversation
        taken.append((h['session_id'], h['id']))
        hits.append(h)
        if len(hits) >= limit:
            break
    out = []
    for h in hits:
        ctx = conn.execute('SELECT id, role, content FROM messages WHERE session_id=? AND id BETWEEN ? AND ? '
                           'ORDER BY id', (h['session_id'], h['id'] - 2, h['id'] + 2)).fetchall()
        lines = [f"{config.USER_NAME if m['role'] == 'user' else config.AI_NAME}: {m['content'][:200]}"
                 f"{' ◀' if m['id'] == h['id'] else ''}" for m in ctx]
        out.append(f"〔原话 · {h['created_at'][:16]}〕\n" + '\n'.join(lines))
    return out


def semantic(conn, query, limit=4, date=None, session_id=None):
    hits = _search.search(conn, query, limit=limit, session_id=session_id, date=date, warm=True, track=True)
    return [f"〔对话记忆 · {h['created_at'][:16]}〕\n{h['text'][:600]}" for h in hits]


def run_recall(conn, tool_input, session_id=None):
    a = tool_input or {}
    query = (a.get('query') or '').strip()
    if not query:
        return 'recall 需要 query 参数。'
    mode, date = a.get('mode') or 'auto', a.get('date') or None
    parts = []
    if mode in ('semantic', 'auto'):
        try:
            parts += semantic(conn, query, date=date, session_id=session_id)
        except Exception:
            # say it out loud: "search failed" must not look like "it never happened"
            parts.append('〔注意〕按意思检索这次没跑成，下面只有逐字检索的结果。没翻到很可能是这个原因。')
    if mode in ('verbatim', 'auto'):
        parts += verbatim(conn, query, date=date, session_id=session_id)
    if not parts:
        return (f'没翻到与「{query}」相关的记忆。翻不到不代表对方没说过，检索会漏。'
                '换几组关键词再试；还是没有就说你没翻到、请对方再讲一遍，不要说对方没说过。')
    return '\n\n'.join(parts[:7])
