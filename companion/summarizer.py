"""Rolling, layered session summary, written by a cheap model in the background.

When SUMMARY_EVERY new messages have piled up after the anchor, everything older than the
newest KEEP_RECENT messages is folded into the summary and the anchor moves forward:

    [ summary (layers) ][ anchor ][ raw window: newest messages, verbatim ]

Layers, by real date, from detailed to minimal:
    【今天】 500 chars/msg in   →  500-700 chars out, quotes kept
    【昨天】 350               →  500-700
    【中期】 next 50 msgs, 200 →  200-300
    【早期】 next 50 msgs, 100 →  80-120
    【最早期】 the rest, 50    →  40-60
The previous summary goes in too (with absolute dates), so days that no longer fit in the
raw input are carried over instead of lost. Days that the raw input fully covers again are
dropped from the carried copy, so a mistake in an old summary is not copied forever.
Every line the summarizer sees is stamped [MM-DD HH:MM]: with clock times only, yesterday
evening and today evening look the same and get filed under the wrong day.

Output is then fitted to the size budget layer by layer (summary_fit.py), never by cutting
the tail (which always threw away the newest part).

This is the ONLY place where anything is "compressed", and it is a summary the model reads
as background. The original words stay in `messages` and `chunks`, reachable by recall.
"""
import datetime
import threading

import requests

from . import config
from . import db as _db
from . import summary_fit

_LOCK = threading.Lock()
REFUSAL_HEADS = ('我无法', '我不能', '抱歉', '很抱歉', '对不起', "I can't", 'I cannot', "I'm sorry")


def call_llm(prompt, max_tokens=5500, timeout=90):
    """Any OpenAI-compatible chat/completions endpoint. Returns text or ''."""
    if not config.SUMMARY_API_KEY:
        return ''
    body = {'model': config.SUMMARY_MODEL, 'max_tokens': max_tokens, 'temperature': 0.1,
            'messages': [{'role': 'user', 'content': prompt}]}
    try:
        r = requests.post(config.SUMMARY_API_URL, json=body, timeout=(10, timeout),
                          headers={'Authorization': 'Bearer ' + config.SUMMARY_API_KEY})
        if r.status_code != 200:
            return ''
        ch = r.json()['choices'][0]
        text = (ch['message'].get('content') or '').strip()
        if ch.get('finish_reason') not in (None, 'stop') or text.startswith(REFUSAL_HEADS):
            return ''
        return text
    except Exception:
        return ''


def _layer(rows, title, width):
    lines = []
    for m in reversed(rows):            # rows come newest-first
        who = config.USER_NAME if m['role'] == 'user' else config.AI_NAME
        ts = (m['created_at'] or '')[5:16] or '--'
        lines.append(f"[{ts}] {who}: {m['content'][:width]}")
    return title, '\n'.join(lines)


def build_prompt(rows, existing_summary, prev_at, now):
    today = now.strftime('%Y-%m-%d')
    yesterday = (now - datetime.timedelta(days=1)).strftime('%Y-%m-%d')
    t_msgs = [m for m in rows if (m['created_at'] or '') >= today]
    y_msgs = [m for m in rows if yesterday <= (m['created_at'] or '') < today]
    older = [m for m in rows if (m['created_at'] or '') < yesterday]
    layers = []
    if t_msgs:
        layers.append(_layer(t_msgs, f'【今天对话·{today}·详细保留】保留：情感细节、关键原话、具体事物、决定、承诺、身体状态、日程', 500))
    if y_msgs:
        layers.append(_layer(y_msgs, f'【昨天对话·{yesterday}·保留细节】保留：关键原话、具体事物、决定、承诺、日程；可精简情绪铺垫', 350))
    if older:
        layers.append(_layer(older[:50], '【中期对话·保留关键】保留：话题转折、重要决定、情绪变化节点', 200))
    if len(older) > 50:
        layers.append(_layer(older[50:100], '【早期对话·只留核心】只保留核心事件和重要转折', 100))
    if len(older) > 100:
        layers.append(_layer(older[100:], '【最早期·极简存档】压缩到最关键的几句话', 50))
    if existing_summary:
        carried = summary_fit.carry_over(existing_summary, prev_at)
        carried = summary_fit.drop_days(carried, ([today] if (y_msgs or older) else [])
                                        + ([yesterday] if older else []))
        layers.append((f'【上一版摘要·写于{prev_at or "之前"}】旧摘要，已标明具体日期。上面原文没覆盖到的内容'
                       '（尤其是更早的日子、人生大事、未完成的承诺）从这里继承；与原文冲突时以原文为准。', carried))
    if not t_msgs:
        layers.insert(0, (f'【注意】今天（{today}）还没有需要压缩的对话', f'不要输出【今天】这一段。{yesterday} 的内容写进【昨天】。'))
    body = '\n\n'.join(f'{t}\n{c}' for t, c in layers)
    u, a = config.USER_NAME, config.AI_NAME
    return f"""请将以下分层对话历史压缩成摘要。对话双方：{u}（用户）和 {a}（AI）。

【时间锚点】当前时间：{now:%Y-%m-%d %H:%M}。"今天" = {today}，"昨天" = {yesterday}。每条消息前的 [MM-DD HH:MM] 是发送时间。判断一条消息属于今天还是昨天，严格看方括号里的日期，不要按钟点或消息内容去猜。

【硬性字数约束】全文控制在 2200 字以内。字数优先级：今天 > 昨天 > 中期 > 早期 > 最早期。

{body}

输出要求：第三人称；第一个字符必须是"【"；不要开场白、不要 markdown、不要结尾总结。按以下格式，每层独立：
【今天】（500-700字）情感变化、关键原话、具体事物、承诺、身体状态、日程、所有数字和细节。
【昨天】（500-700字，上限800）比今天精炼，但至少保留 2-3 处原话引用和具体事物、承诺、日程。
【中期】（200-300字）主要话题、转折点、重要决定、情绪变化节点。
【早期】（80-120字）核心事件、未完成的承诺、未解决的状态。
【最早期】（40-60字）最关键的几句话。
某层没有内容就跳过。

【反空洞概括】禁止"聊了日常/讨论了xx/提到了xx/有亲密时刻/气氛很好"这类句子，必须写出具体内容、原话、人名、地点、时间。
关键规则：
1. 原样保留所有日程、日期、截止时间、约定（如"周五三点看牙医"），不要抽象成"讨论了日程"。
2. 保留具体的数字、人名、地点、食物、项目名。
3. 保留所有承诺和待办（如"答应明天补评论"）。
4. 保留 {u} 的身体和作息报备：吃了什么、睡了多久、哪里不舒服。
5. 【最高优先级】保留人生节点：考试结束、开学、搬家、生病康复、换工作、出行等，哪怕只出现过一次。
6. 关键句尽量带原话引用。"""


def compress(session_id, threshold=None, keep_recent=None, force=False, llm=None, conn=None):
    """Advance the summary when enough new messages piled up. Returns a status string."""
    threshold = threshold or config.SUMMARY_EVERY
    keep_recent = keep_recent or config.KEEP_RECENT
    llm = llm or call_llm
    own = conn is None
    conn = conn or _db.connect()
    try:
        sess = conn.execute('SELECT summary, compressed_up_to FROM sessions WHERE id=?', (session_id,)).fetchone()
        if not sess:
            return 'no session'
        existing, anchor = sess['summary'] or '', sess['compressed_up_to'] or 0
        boundary = conn.execute('SELECT id FROM messages WHERE session_id=? ORDER BY id DESC LIMIT 1 OFFSET ?',
                                (session_id, keep_recent - 1)).fetchone()
        if not boundary:
            return 'too few messages'
        rows = conn.execute('SELECT * FROM messages WHERE session_id=? AND id < ? ORDER BY id DESC LIMIT 2400',
                            (session_id, boundary['id'])).fetchall()
        new_count = sum(1 for m in rows if m['id'] > anchor)
        if not rows or (new_count < threshold and not force):
            return 'not yet'
        prev = conn.execute('SELECT created_at FROM messages WHERE id=?', (anchor,)).fetchone()
        prev_at = (prev['created_at'] or '')[:16] if prev else ''
        now = _db.now()
        text = llm(build_prompt(rows, existing, prev_at, now))
        if not text:
            return 'summarizer failed (will retry next turn)'
        text, note = summary_fit.fit(text, lambda p, _layer: llm(p, 2500, 60))
        text = summary_fit.stamp(text, now.strftime('%Y-%m-%d'),
                                 (now - datetime.timedelta(days=1)).strftime('%Y-%m-%d'))
        conn.execute('UPDATE sessions SET summary=?, compressed_up_to=? WHERE id=?',
                     (text.strip(), rows[0]['id'], session_id))
        conn.commit()
        return f'ok ({note}, {len(text)} chars, anchor -> {rows[0]["id"]})'
    finally:
        if own:
            conn.close()


def compress_in_background(session_id, db_path=None):
    """Fire-and-forget, one at a time. The reply never waits for the summary."""
    def run():
        if _LOCK.acquire(blocking=False):
            try:
                c = _db.connect(db_path)
                try:
                    compress(session_id, conn=c)
                finally:
                    c.close()
            except Exception as exc:
                print(f'[summary] {exc}', flush=True)
            finally:
                _LOCK.release()
    threading.Thread(target=run, daemon=True).start()
