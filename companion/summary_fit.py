"""Fit a layered session summary into its size budget without losing whole layers.

Summarizer models ignore length limits most of the time (~97% of runs in practice). Cutting the tail (the old behaviour)
always threw away yesterday, the older layers and the newest part of today.
Order here: ask for a shorter rewrite once, then trim layer by layer, oldest first;
today keeps its newest part."""
import re

CAP = 2500
# layer -> (hard cap, which end survives)
LAYERS = [('最早期', 120, 'head'), ('早期', 200, 'head'), ('中期', 400, 'head'), ('昨天', 750, 'tail'), ('今天', 0, 'tail')]
ORDER = ['今天', '昨天', '中期', '早期', '最早期']
_HEAD = re.compile(r'^\s*【(今天|昨天|中期|早期|最早期)[^】]*】', re.M)

# layer -> (rewrite when longer than, max events, target chars)
SHORTEN = {'今天': (1000, 20, 900), '昨天': (750, 14, 650)}
SHORTEN_PROMPT = """把下面这段【{name}】的流水账改写成最多 {events} 条事件，总共不超过 {target} 字。
原文太细，你要合并和取舍，不要逐句照抄：连续的同一件事合成一条，每条 30 到 45 字，写清时间和具体内容。
从最早到最晚均匀覆盖，第一条和最后一条分别对应原文最早和最晚的事。
优先保留：日程和约定、承诺和待办、吃饭/睡眠/身体状况、人生大事、数字、人名、最关键的原话（每条最多一句）。
优先删除：重复的调情、动作描写、情绪铺垫。
直接输出正文，一条接一条用句号隔开写成一段。不要编号、不要标题、不要 markdown、不要开场白和结尾。

{text}"""


def split_layers(text):
    """-> [(name, body)] in document order, or [] when the layout is not recognised."""
    marks = list(_HEAD.finditer(text or ''))
    if not marks or text[:marks[0].start()].strip():
        return []
    out = []
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        out.append((m.group(1), text[m.end():end].strip()))
    return out


def join_layers(layers):
    return '\n'.join('【%s】%s' % (n, b) for n, b in layers if b)


def clip(body, limit, keep):
    """Cut at a sentence end, keeping the head or the tail."""
    if len(body) <= limit:
        return body
    if limit <= 0:
        return ''
    ends = '。！？\n'
    if keep == 'head':
        cut = body[:limit]
        pos = max(cut.rfind(c) for c in ends)
        return cut[:pos + 1].rstrip() if pos >= limit // 2 else cut
    cut = body[-limit:]
    hits = [p for p in (cut.find(c) for c in ends) if 0 <= p < limit // 2]
    return cut[min(hits) + 1:].lstrip() if hits else cut


def trim(text, cap=CAP):
    if len(text) <= cap:
        return text
    layers = split_layers(text)
    if not layers:
        return clip(text, cap, 'head')
    bodies = dict(layers)
    if len(bodies) != len(layers):
        merged = {}
        for n, b in layers:
            merged[n] = (merged[n] + '\n' + b) if n in merged else b
        bodies = merged
    build = lambda: join_layers([(n, bodies.get(n, '')) for n in ORDER])
    for name, limit, keep in LAYERS:
        if len(build()) <= cap:
            break
        if name not in bodies:
            continue
        over = len(build()) - cap
        if name == '今天':
            limit = len(bodies[name]) - over
        else:
            limit = max(limit, len(bodies[name]) - over)
        bodies[name] = clip(bodies[name], limit, keep)
    return build()


def fit(text, shorten=None, cap=CAP):
    """-> (summary, note). ``shorten(prompt, layer)`` returns a rewritten layer or a falsy value."""
    text = (text or '').strip()
    if len(text) <= cap:
        return text, 'ok'
    layers, done = split_layers(text), []
    if shorten and layers:
        for i, (name, body) in enumerate(layers):
            limit, events, target = SHORTEN.get(name, (None, 0, 0))
            if not limit or len(body) <= limit:
                continue
            try:
                short = (shorten(SHORTEN_PROMPT.format(name=name, events=events, target=target, text=body), name) or '').strip()
            except Exception:
                short = ''
            short = _HEAD.sub('', short).strip()
            # A rewrite that grew or collapsed is worse than trimming.
            if 200 <= len(short) < len(body):
                layers[i] = (name, short)
                done.append(name)
        if done:
            text = join_layers(layers)
    if len(text) <= cap:
        return text, 'shortened'
    return trim(text, cap), 'shortened+trimmed' if done else 'trimmed'


def stamp(text, today, yesterday):
    """Put real dates in the stored headings, so they stay true after midnight."""
    text = re.sub(r'^[ \t]*【今天[^】]*】', '【今天·%s】' % today, text, flags=re.M)
    return re.sub(r'^[ \t]*【昨天[^】]*】', '【昨天·%s】' % yesterday, text, flags=re.M).strip()


def carry_over(text, written_on):
    """A stored summary with its relative headings replaced by absolute dates."""
    import datetime as _dt

    def day(m, back):
        d = re.search(r'\d{4}-\d\d-\d\d', m.group())
        if d:
            return '〔%s 当天〕' % d.group()
        try:
            return '〔%s 当天〕' % (_dt.date.fromisoformat(written_on[:10]) - _dt.timedelta(days=back)).isoformat()
        except ValueError:
            return '〔更早〕'
    text = re.sub(r'【今天[^】]*】', lambda m: day(m, 0), text)
    text = re.sub(r'【昨天[^】]*】', lambda m: day(m, 1), text)
    return re.sub(r'【(中期|早期|最早期)】', r'〔\1〕', text)


def drop_days(text, dates):
    """Remove the 〔YYYY-MM-DD 当天〕 sections of a carried-over summary for the given dates."""
    if not dates:
        return text
    parts = re.split(r'(?m)^(?=[ \t]*〔)', text)
    keep = [p for p in parts
            if not any(p.lstrip().startswith('〔%s 当天〕' % d) for d in dates)]
    return ''.join(keep).strip()
