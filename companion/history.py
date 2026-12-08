"""The raw history the model sees each turn: an ANCHORED window.

window = messages of this session with id > compressed_up_to (the summary anchor),
         at most WINDOW_MAX of them.

Why anchored and not "last N messages": a sliding window changes its first message on
every turn, so the prompt prefix changes and the prompt cache misses forever. With an
anchor the prefix only changes when the summary advances (every ~SUMMARY_EVERY messages).

Each user message gets its own send time as a prefix, e.g. "[11-30 18:14] ...". The stamp
comes from the row itself and never changes, so the cached prefix stays byte-identical.
Anything that changes per request (now, gaps, ...) goes into the dynamic block instead.
"""
from . import config


def stamp(created_at):
    v = str(created_at or '')
    if len(v) < 16 or v[4] != '-' or v[13] != ':':
        return ''
    return '[' + v[5:10] + ' ' + v[11:16] + ']'


def anchor(conn, session_id):
    r = conn.execute('SELECT compressed_up_to FROM sessions WHERE id=?', (session_id,)).fetchone()
    return (r[0] or 0) if r else 0


def window_rows(conn, session_id):
    rows = conn.execute('SELECT * FROM messages WHERE session_id=? AND id > ? ORDER BY id',
                        (session_id, anchor(conn, session_id))).fetchall()
    return rows[-config.WINDOW_MAX:]


def context_cut(conn, session_id):
    """Messages of this session with id > cut are already verbatim in the prompt.
    Search/recall skip them: finding what the model already sees only crowds out the
    old memory it is actually looking for."""
    if not session_id:
        return None
    rows = window_rows(conn, session_id)
    return (rows[0]['id'] - 1) if rows else anchor(conn, session_id)


def get_history(conn, session_id):
    """-> Messages API list, starting and ending with a user message."""
    msgs = []
    for r in window_rows(conn, session_id):
        role = 'assistant' if r['role'] == 'assistant' else 'user'
        text = r['content'] or ''
        if role == 'user':
            s = stamp(r['created_at'])
            text = f'{s} {text}' if s else text
        if msgs and msgs[-1]['role'] == role:
            msgs[-1]['content'] += '\n' + text
        else:
            msgs.append({'role': role, 'content': text})
    if msgs and msgs[0]['role'] == 'assistant':
        msgs.insert(0, {'role': 'user', 'content': '...'})
    if msgs and msgs[-1]['role'] != 'user':
        msgs.pop()
    return msgs
