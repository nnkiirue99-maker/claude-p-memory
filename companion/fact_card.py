"""Fact card + the `memo` tool: long-lived facts and promises that must never be summarized away.

The rolling summary is a diary: what happened recently. Things like "her weight is X",
"she takes medicine Y", "we agreed she sleeps before 1am" are not events, they are state.
Left to the summary they survive a few days and then get compressed out, and the model
starts saying "you never told me".

So the model writes them down itself (memo add), and the active card is rendered into
every request, in the same system block as the summary (one cache rewrite when it
changes, no extra breakpoint). Facts are never edited in place: a new note
`replaces` the old one, which is kept as history (superseded).
"""
import datetime

from . import config
from . import db as _db

MAX_FACTS, MAX_PROMISES, MAX_CONTENT, MAX_TOPIC = 40, 20, 200, 12

MEMO_TOOL_DEF = {
    "name": "memo",
    "description": (
        "你的记事卡，就是每轮都在你眼前的【记事卡】。记两类东西："
        "fact=关于对方的长期事实（身体数据、健康和用药、学校和课表、重要日期、喜好和忌口……）；"
        "promise=你们定下的规矩、约定、谁答应了谁的事。"
        "对方告诉你这类事时当场记下；一条一句话，写清数字、日期和原话里的关键词。"
        "事实变了用 add 并填 replaces=旧编号；约定兑现或作废用 close。"
        "不记一次性的情绪和闲聊，那些摘要里有。"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["add", "close", "list"]},
            "kind": {"type": "string", "enum": ["fact", "promise"], "description": "add 时必填"},
            "topic": {"type": "string", "description": "两三个字的主题，如 体重、用药、课表"},
            "content": {"type": "string", "description": "add 时必填，一句话"},
            "said_on": {"type": "string", "description": "YYYY-MM-DD，默认今天"},
            "replaces": {"type": "integer", "description": "add 时可选：被取代的旧条目编号"},
            "id": {"type": "integer", "description": "close 时必填"},
            "outcome": {"type": "string", "enum": ["done", "dropped"], "description": "close 时：兑现 / 作废"},
        },
        "required": ["action"],
    },
}


def _line(r):
    when = f"({r['said_on'][5:]})" if r['said_on'] else ''
    return f"- {r['topic']}{when}：{r['content']} #{r['id']}"


def render_card(conn):
    """Deterministic: the same notes always render the same text (cache friendly)."""
    rows = conn.execute("SELECT * FROM notes WHERE status='active' ORDER BY kind, topic, id").fetchall()
    facts = [r for r in rows if r['kind'] == 'fact']
    promises = [r for r in rows if r['kind'] == 'promise']
    if not rows:
        return ''
    out = [f"【记事卡】你自己记下的、关于{config.USER_NAME}的长期事实和你们之间的约定。卡上写着的就是你知道的事，"
           "不用再问、更不能说没告诉过你；和现在说的对不上时以现在为准，并用 memo 更新。"]
    for title, items, cap in (('事实：', facts, MAX_FACTS), ('约定（兑现或作废之前一直有效）：', promises, MAX_PROMISES)):
        if items:
            shown = sorted(items, key=lambda r: r['id'])[-cap:]
            keep = {r['id'] for r in shown}
            out.append(title)
            out += [_line(r) for r in items if r['id'] in keep]
            if len(items) > cap:
                out.append(f'（还有 {len(items) - cap} 条较早的，memo list 可看）')
    return '\n'.join(out)


def run_memo(conn, a):
    a = a or {}
    action = (a.get('action') or '').strip()
    now = _db.now_str()
    if action == 'add':
        kind = a.get('kind')
        content = ' '.join((a.get('content') or '').split())
        topic = ' '.join((a.get('topic') or '').split())[:MAX_TOPIC] or '其他'
        said_on = (a.get('said_on') or '').strip() or now[:10]
        if kind not in ('fact', 'promise'):
            return 'add 需要 kind: fact 或 promise。'
        if not content:
            return 'add 需要 content。'
        if len(content) > MAX_CONTENT:
            return f'太长了（{len(content)}字），一条一句话，{MAX_CONTENT}字以内。'
        try:
            datetime.date.fromisoformat(said_on)
        except ValueError:
            return 'said_on 要写成 YYYY-MM-DD。'
        dup = conn.execute("SELECT id FROM notes WHERE status='active' AND kind=? AND content=?",
                           (kind, content)).fetchone()
        if dup:
            return f"卡上已经有一模一样的 #{dup['id']}。"
        old = None
        if a.get('replaces') not in (None, '', 0):
            old = conn.execute('SELECT * FROM notes WHERE id=?', (int(a['replaces']),)).fetchone()
            if not old or old['status'] != 'active':
                return f"#{a['replaces']} 不在卡上，没记。先 memo list 看编号。"
        nid = conn.execute('INSERT INTO notes(kind, topic, content, said_on, created_at) VALUES (?,?,?,?,?)',
                           (kind, topic, content, said_on, now)).lastrowid
        msg = f'记下了 #{nid}。'
        if old:
            conn.execute("UPDATE notes SET status='superseded', replaced_by=?, closed_at=? WHERE id=?",
                         (nid, now, old['id']))
            msg += f"旧的 #{old['id']} 已移出卡片，留档。"
        conn.commit()
        return msg + '下一轮起出现在【记事卡】里。'
    if action == 'close':
        try:
            rid = int(a.get('id'))
        except (TypeError, ValueError):
            return 'close 需要 id。'
        outcome = a.get('outcome') or 'done'
        row = conn.execute('SELECT status FROM notes WHERE id=?', (rid,)).fetchone()
        if not row or row['status'] != 'active' or outcome not in ('done', 'dropped'):
            return f'#{rid} 不在卡上，或 outcome 不是 done/dropped。'
        conn.execute('UPDATE notes SET status=?, closed_at=? WHERE id=?', (outcome, now, rid))
        conn.commit()
        return f"#{rid} 已{'兑现' if outcome == 'done' else '作废'}，移出卡片，留档。"
    if action == 'list':
        act = conn.execute("SELECT * FROM notes WHERE status='active' ORDER BY kind, topic, id").fetchall()
        gone = conn.execute("SELECT * FROM notes WHERE status!='active' ORDER BY closed_at DESC LIMIT 20").fetchall()
        lines = ['卡上的：'] + ([_line(r) for r in act] or ['（空）'])
        if gone:
            lines.append('最近移出的：')
            lines += [f"{_line(r)} [{r['status']}{' → #%s' % r['replaced_by'] if r['replaced_by'] else ''}]"
                      for r in gone]
        return '\n'.join(lines)
    return 'action 只能是 add / close / list。'
