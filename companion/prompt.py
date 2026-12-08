"""Assemble one request. The layout is what makes it cheap AND forgetful-proof:

  system block 1  persona                              cache ─┐ changes: never
  system block 2  fact card + rolling summary          cache  │ changes: when summary advances
  messages        anchored raw window (stamped)        cache ─┘ changes: every turn, appended only
  last user msg   [dynamic block] now / gaps / memory catalog   ← after the breakpoint, never cached
                  + the user's newest message

Rule: anything that changes per request goes in the dynamic block, never into system or
history, or the whole prefix gets rewritten every turn.
"""
import datetime
import os

from . import config
from . import db as _db
from . import fact_card
from . import history
from . import search

ONE_HOUR = {'type': 'ephemeral', 'ttl': '1h'}


def load_persona():
    try:
        with open(config.PERSONA_FILE, encoding='utf-8') as f:
            return f.read().strip()
    except OSError:
        return f'你是{config.AI_NAME}。'


def system_blocks(conn, session_id, persona=None):
    blocks = [{'type': 'text', 'text': persona or load_persona(), 'cache_control': ONE_HOUR}]
    row = conn.execute('SELECT summary FROM sessions WHERE id=?', (session_id,)).fetchone()
    summary = (row['summary'] if row else '') or ''
    second = '\n\n'.join(x for x in (fact_card.render_card(conn),
                                    f'【本窗口早期对话摘要】\n{summary}' if summary else '') if x)
    if second:
        blocks.append({'type': 'text', 'text': second, 'cache_control': ONE_HOUR})
    return blocks


def _gap(seconds):
    m = max(0, int(seconds // 60))
    if m < 60:
        return f'{m}分钟' if m else '不到1分钟'
    h, m = divmod(m, 60)
    if h < 24:
        return f'{h}小时{m}分钟' if m else f'{h}小时'
    d, h = divmod(h, 24)
    return f'{d}天{h}小时' if h else f'{d}天'


def time_awareness(conn, session_id, now=None):
    now = now or _db.now()
    p = lambda s: datetime.datetime.strptime(str(s)[:19], '%Y-%m-%d %H:%M:%S')
    u = config.USER_NAME
    lines = [f'当前时间：{now:%Y-%m-%d %H:%M}（{"一二三四五六日"[now.weekday()]}）。',
             f'{u}每条消息开头的 [月-日 时:分] 是系统记录的发送时间，不是{u}打的字，你回复时不要模仿。']
    last_ai = conn.execute("SELECT id, created_at FROM messages WHERE session_id=? AND role='assistant' "
                           "ORDER BY id DESC LIMIT 1", (session_id,)).fetchone()
    mine = conn.execute("SELECT created_at FROM messages WHERE session_id=? AND role='user' AND id>? ORDER BY id",
                        (session_id, last_ai['id'] if last_ai else 0)).fetchall()
    if mine:
        first, last = p(mine[0]['created_at']), p(mine[-1]['created_at'])
        if len(mine) == 1:
            lines.append(f'{u}这次的消息是 {last:%H:%M} 发的。')
        else:
            lines.append(f'{u}这次连发了 {len(mine)} 条，{first:%H:%M} 到 {last:%H:%M}。')
        if last_ai:
            lines.append(f'你上一次说话是 {p(last_ai["created_at"]):%m-%d %H:%M}，'
                         f'到{u}这次开口隔了 {_gap((first - p(last_ai["created_at"])).total_seconds())}。')
    return '\n'.join(lines)


def with_breakpoint(messages):
    """Cache mark on the second-to-last message: everything before the newest turn is reused."""
    msgs = [dict(m) for m in messages]
    if len(msgs) >= 2:
        i = len(msgs) - 2
        c = msgs[i]['content']
        blocks = [{'type': 'text', 'text': c}] if isinstance(c, str) else [dict(b) for b in c]
        blocks[-1] = dict(blocks[-1], cache_control=ONE_HOUR)
        msgs[i]['content'] = blocks
    return msgs


def inject_dynamic(messages, dynamic_text):
    if not dynamic_text or not messages or messages[-1]['role'] != 'user':
        return messages
    msgs = list(messages)
    last = dict(msgs[-1])
    c = last['content']
    head = {'type': 'text', 'text': '[以下为系统自动注入的实时上下文，并非对方发送的内容]\n'
                                    + dynamic_text + '\n[实时上下文结束，以下是对方的消息]'}
    last['content'] = [head] + ([{'type': 'text', 'text': c}] if isinstance(c, str) else list(c))
    msgs[-1] = last
    return msgs


def build_request(conn, session_id, tools, persona=None, model=None, max_tokens=8000):
    msgs = history.get_history(conn, session_id)
    dynamic = time_awareness(conn, session_id)
    cat = search.catalog(conn, msgs, session_id=session_id)
    if cat:
        dynamic += '\n\n' + cat
    return {
        'model': model or config.MODEL,
        'max_tokens': max_tokens,
        'system': system_blocks(conn, session_id, persona),
        'messages': inject_dynamic(with_breakpoint(msgs), dynamic),
        'tools': tools,
    }
