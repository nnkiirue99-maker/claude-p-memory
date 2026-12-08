#!/usr/bin/env python3
"""Anthropic-compatible /claude-p/v1/messages endpoint backed by `claude -p`.

Point any client that speaks the Messages API at it (base URL
http://127.0.0.1:8787/claude-p/v1, api key = data/claude_p/access.key) and it is
answered by your Claude subscription through the local Claude Code CLI.

Why this never hits Claude Code's auto-compaction
-------------------------------------------------
* Stateless per user turn. Every request starts a fresh `claude -p` process with
  `--no-session-persistence` (and DISABLE_AUTO_COMPACT=1). Nothing is resumed, so
  Claude Code never accumulates a session that it could compact. YOUR app is the
  source of truth for history: it sends the history it wants the model to see.
* The request's ``system`` replaces Claude Code's system prompt
  (``--system-prompt-file``); built-in tools are stripped (``--tools ""``);
  settings / CLAUDE.md / skills / slash commands are not loaded.
* Prior messages are flattened into the content blocks of ONE user message
  (<msg from="user"> / <msg from="assistant">), keeping the caller's newest
  ``cache_control`` mark so the prompt cache keeps hitting (1h TTL).
* Tools: the caller's tools are exposed through a tiny stdio MCP server
  (bridge_mcp.py). When the model calls one, the HTTP response ends with a
  normal ``tool_use`` while the claude process waits; the caller runs the tool
  and sends the ``tool_result`` in the next request, which is handed to the
  waiting process. If that process is gone, the follow-up request is treated as
  a new turn with the tool calls flattened to text.
"""
import asyncio
import json
import os
import re
import secrets
import shutil
import sys
import tempfile
import time
import uuid

from fastapi import Request
from fastapi.responses import JSONResponse, StreamingResponse

HERE = os.path.dirname(os.path.abspath(__file__))
HOME_DIR = os.environ.get('CLAUDE_P_HOME') or os.path.join(os.path.dirname(HERE), 'data', 'claude_p')
KEY_FILE = os.path.join(HOME_DIR, 'access.key')
TOKEN_FILE = os.path.join(HOME_DIR, 'oauth_token')       # output of `claude setup-token`
CONFIG_DIR = os.path.join(HOME_DIR, 'config')            # CLAUDE_CONFIG_DIR for the CLI
RUN_DIR = os.path.join(HOME_DIR, 'runs')                 # per-turn temp files
CWD_DIR = os.path.join(HOME_DIR, 'cwd')                  # empty cwd: no CLAUDE.md, no project
BRIDGE_SCRIPT = os.path.join(HERE, 'bridge_mcp.py')
BRIDGE_URL = os.environ.get('CLAUDE_P_BRIDGE_URL', 'http://127.0.0.1:8787/claude-p/_bridge/call')
DEFAULT_MODEL = os.environ.get('CLAUDE_P_DEFAULT_MODEL', 'opus')
MAX_PROCS = int(os.environ.get('CLAUDE_P_MAX_PROCS', '4'))
START_TIMEOUT = float(os.environ.get('CLAUDE_P_START_TIMEOUT', '120'))
IDLE_TURN_TTL = float(os.environ.get('CLAUDE_P_IDLE_TTL', str(40 * 60)))  # suspended turn waits this long
TOOL_WAIT_TIMEOUT = float(os.environ.get('CLAUDE_P_TOOL_TIMEOUT', str(35 * 60)))
STDIN_BUDGET = 9 * 1024 * 1024   # claude rejects single stdin lines over ~10MB
TOOL_PREFIX = 'mcp__app__'
SERVER_TOOL_MAP = {'web_search': 'WebSearch', 'web_fetch': 'WebFetch'}

HISTORY_NOTE = (
    "\n\n[对话格式说明] 本次请求之前的对话历史按时间顺序放在 <msg from=\"user\"> / "
    "<msg from=\"assistant\"> 标签里，assistant 就是你自己之前说过的话；"
    "历史之后、不带标签的内容是对方最新的消息。请直接以 assistant 的身份回复最新消息，"
    "不要输出 <msg> 标签，也不要提到这些标签或这段说明。"
)


LEAD_NOTE = (
    "\n\n[上下文说明] 对话开头 <system_context> 标签里的内容由系统提供（例如早期对话摘要、设定资料），"
    "是你的背景记忆，不是对方发来的消息。不要输出这个标签，也不要提到这段说明。"
)


def _bin():
    cand = os.environ.get('CLAUDE_P_BIN') or shutil.which('claude')
    if cand:
        return cand
    for p in ('/root/.local/bin/claude', '/usr/local/bin/claude', '/usr/bin/claude',
              '/opt/homebrew/bin/claude', os.path.expanduser('~/.local/bin/claude')):
        if os.path.exists(p):
            return p
    return 'claude'


def _ensure_dirs():
    for d in (HOME_DIR, CONFIG_DIR, RUN_DIR, CWD_DIR):
        os.makedirs(d, mode=0o700, exist_ok=True)


def access_key():
    _ensure_dirs()
    if not os.path.exists(KEY_FILE):
        with open(KEY_FILE, 'w') as f:
            f.write('cp-' + secrets.token_urlsafe(24))
        os.chmod(KEY_FILE, 0o600)
    with open(KEY_FILE) as f:
        return f.read().strip()


def _oauth_token():
    tok = os.environ.get('CLAUDE_CODE_OAUTH_TOKEN', '').strip()
    if tok:
        return tok
    try:
        with open(TOKEN_FILE) as f:
            return f.read().strip()
    except OSError:
        return ''


def _child_env(extra=None):
    """Whitelisted env. Never inherit ANTHROPIC_API_KEY (it would silently bill the API)."""
    env = {
        'PATH': os.environ.get('PATH', '/usr/local/bin:/usr/bin:/bin') + ':/root/.local/bin:/usr/local/bin',
        'HOME': os.environ.get('HOME', '/root'),
        'LANG': os.environ.get('LANG', 'C.UTF-8'),
        'CLAUDE_CONFIG_DIR': CONFIG_DIR,
        'CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC': '1',
        'CLAUDE_CODE_DISABLE_AUTO_MEMORY': '1',
        'DISABLE_AUTO_COMPACT': '1',
        # 1h cache on every breakpoint (subscription already does this; also keeps
        # the caller's own 1h mark valid: a 1h mark may not follow a 5m one).
        'ENABLE_PROMPT_CACHING_1H': '1',
        'MCP_TOOL_TIMEOUT': str(int(TOOL_WAIT_TIMEOUT * 1000) + 60000),
        'MCP_TIMEOUT': '30000',
    }
    tok = _oauth_token()
    if tok:
        env['CLAUDE_CODE_OAUTH_TOKEN'] = tok
    # Test hook / advanced overrides, e.g. {"ANTHROPIC_BASE_URL": "...", "ANTHROPIC_API_KEY": "..."}
    raw = os.environ.get('CLAUDE_P_EXTRA_ENV', '')
    if raw:
        try:
            env.update({k: str(v) for k, v in json.loads(raw).items()})
        except Exception:
            pass
    if extra:
        env.update(extra)
    return env


# ---------------------------------------------------------------------------
# request -> claude input
# ---------------------------------------------------------------------------

def _text_of(content):
    if isinstance(content, str):
        return content
    parts = []
    for b in content or []:
        if isinstance(b, dict) and b.get('type') == 'text':
            parts.append(b.get('text', ''))
    return '\n'.join(parts)


def system_text(system):
    if not system:
        return ''
    if isinstance(system, str):
        return system
    return '\n\n'.join(b.get('text', '') for b in system if isinstance(b, dict) and b.get('type') == 'text')


def split_system(system):
    """-> (static text, lead blocks).

    The app sends persona/style as system block 1 and the session summary (plus fact card
    etc.) as later blocks. claude takes the system prompt as ONE text, so joining them would
    make every summary advance rewrite the persona too. Only block 1 goes into the system
    prompt (claude puts a breakpoint right after it); the rest leads the user content, so a
    summary advance leaves tools + persona cached."""
    if not isinstance(system, list):
        return system_text(system), []
    texts = [b for b in system if isinstance(b, dict) and b.get('type') == 'text' and b.get('text')]
    if len(texts) < 2:
        return system_text(system), []
    lead = []
    for b in texts[1:]:
        lead.append({'type': 'text', 'text': '<system_context>\n%s\n</system_context>' % b['text'].strip(),
                     'cache_control': {'type': 'ephemeral', 'ttl': '1h'}} if b.get('cache_control') else
                    {'type': 'text', 'text': '<system_context>\n%s\n</system_context>' % b['text'].strip()})
    return texts[0]['text'], lead


def _tool_result_text(block, limit=6000):
    c = block.get('content')
    if isinstance(c, list):
        txt = '\n'.join(x.get('text', '') if x.get('type') == 'text' else '[图片]' for x in c if isinstance(x, dict))
    else:
        txt = str(c or '')
    if len(txt) > limit:
        txt = txt[:limit] + '…(截断)'
    return txt


def _blocks_for(content, flatten_tools=True):
    """Anthropic content -> list of blocks usable inside a claude stdin user message.
    Text stays text, images pass through, tool calls/results become text, thinking is dropped."""
    if isinstance(content, str):
        return [{'type': 'text', 'text': content}] if content else []
    out = []
    for b in content or []:
        if not isinstance(b, dict):
            continue
        t = b.get('type')
        if t == 'text':
            if b.get('text'):
                out.append({'type': 'text', 'text': b['text']})
        elif t in ('image', 'document'):
            nb = {k: v for k, v in b.items() if k != 'cache_control'}
            out.append(nb)
        elif t == 'tool_use' and flatten_tools:
            out.append({'type': 'text', 'text': '[调用工具 %s %s]' % (
                b.get('name', ''), json.dumps(b.get('input') or {}, ensure_ascii=False)[:2000])})
        elif t == 'tool_result' and flatten_tools:
            out.append({'type': 'text', 'text': '[工具结果%s] %s' % (
                '(出错)' if b.get('is_error') else '', _tool_result_text(b))})
            if isinstance(b.get('content'), list):
                for x in b['content']:
                    if isinstance(x, dict) and x.get('type') == 'image':
                        out.append({k: v for k, v in x.items() if k != 'cache_control'})
        # thinking / redacted_thinking / server tool blocks: dropped
    return out


def _had_cache_mark(content):
    if isinstance(content, list) and content:
        last = content[-1]
        return isinstance(last, dict) and bool(last.get('cache_control'))
    return False


def build_user_content(messages, lead=None):
    """Flatten the Messages-API history into the blocks of ONE claude user message.
    ``lead`` (session summary etc., see split_system) comes first."""
    msgs = [m for m in (messages or []) if isinstance(m, dict)]
    if not msgs:
        return [{'type': 'text', 'text': '(空消息)'}]
    # The newest trailing user message(s) are "the message"; everything before is history.
    split = len(msgs)
    while split > 0 and msgs[split - 1].get('role') == 'user':
        split -= 1
    if split == len(msgs):          # ends with an assistant message (prefill-like)
        history, latest = msgs, []
    else:
        history, latest = msgs[:split], msgs[split:]

    out = []
    for m in history:
        role = 'assistant' if m.get('role') == 'assistant' else 'user'
        inner = _blocks_for(m.get('content'))
        if not inner:
            continue
        # wrap: open tag merged into first text block, close tag into last text block
        if inner[0]['type'] == 'text':
            inner[0] = {'type': 'text', 'text': '<msg from="%s">\n%s' % (role, inner[0]['text'])}
        else:
            inner.insert(0, {'type': 'text', 'text': '<msg from="%s">' % role})
        if inner[-1]['type'] == 'text':
            inner[-1] = {'type': 'text', 'text': inner[-1]['text'] + '\n</msg>'}
        else:
            inner.append({'type': 'text', 'text': '</msg>'})
        if _had_cache_mark(m.get('content')):
            inner[-1]['cache_control'] = {'type': 'ephemeral', 'ttl': '1h'}
        out.extend(inner)

    if latest:
        for m in latest:
            out.extend(_blocks_for(m.get('content')))
    else:
        out.append({'type': 'text', 'text': '(请接着你上一条消息继续说下去)'})
    if not out:
        out = [{'type': 'text', 'text': '(空消息)'}]

    out = [dict(b) for b in lead or []] + out
    # Keep ONE cache mark, the newest. claude itself spends 3 of the API's 4 breakpoints
    # (tools+identity, system prompt, last block); a second mark of ours would be a 400.
    marked = [i for i, b in enumerate(out) if b.get('cache_control')]
    for i in marked[:-1]:
        out[i].pop('cache_control', None)
    return _fit_budget(out)


def _fit_budget(blocks):
    """Drop the oldest images if the stdin line would get too large."""
    size = len(json.dumps(blocks, ensure_ascii=False).encode('utf-8'))
    i = 0
    while size > STDIN_BUDGET and i < len(blocks):
        if blocks[i].get('type') in ('image', 'document'):
            blocks[i] = {'type': 'text', 'text': '[图片已省略]'}
            size = len(json.dumps(blocks, ensure_ascii=False).encode('utf-8'))
        i += 1
    return blocks


def split_tools(tools, tool_choice=None):
    """-> (bridged custom tools, built-in claude tools)"""
    if (tool_choice or {}).get('type') == 'none':
        return [], []
    bridged, builtin = [], []
    for t in tools or []:
        if not isinstance(t, dict) or not t.get('name'):
            continue
        ttype = t.get('type')
        if ttype and ttype != 'custom':
            mapped = SERVER_TOOL_MAP.get(t['name'])
            if mapped and mapped not in builtin:
                builtin.append(mapped)
            continue
        bridged.append({'name': t['name'], 'description': t.get('description', ''),
                        'input_schema': t.get('input_schema') or {'type': 'object', 'properties': {}}})
    return bridged, builtin


def parse_model(model):
    m = (model or '').strip() or DEFAULT_MODEL
    effort = ''
    if '@' in m:
        m, effort = m.rsplit('@', 1)
    return (m.strip() or DEFAULT_MODEL), effort.strip()


# ---------------------------------------------------------------------------
# turns
# ---------------------------------------------------------------------------

TURNS = {}        # turn id -> Turn
TOOL_INDEX = {}   # tool_use id -> Turn
_SEM = None
_REAPER = None


def _sem():
    global _SEM
    if _SEM is None:
        _SEM = asyncio.Semaphore(MAX_PROCS)
    return _SEM


class Turn:
    def __init__(self, model):
        self.id = uuid.uuid4().hex[:16]
        self.token = secrets.token_urlsafe(24)
        self.model = model
        self.dir = tempfile.mkdtemp(prefix='turn-', dir=RUN_DIR)
        self.proc = None
        self.queue = asyncio.Queue()
        self.cond = asyncio.Condition()
        self.tool_uses = {}           # id -> dict(name, input, future, claimed)
        self.done = False
        self.touched = time.monotonic()
        self.waiting_results = False  # suspended on tool_use, waiting for the next request
        self.stderr_tail = ''
        self.holds_slot = False
        # stream translation state
        self.msg_open = False
        self.idx_map = {}
        self.next_index = 0
        self.call_bridged = False
        self.out_tokens = 0
        self.cur_tool = None
        self.ping = False
        self.ctx_tokens = 0           # prompt size of the latest API call in this turn

    def touch(self):
        self.touched = time.monotonic()

    def emit(self, ev):
        self.queue.put_nowait(ev)

    async def kill(self, reason=''):
        if self.proc and self.proc.returncode is None:
            try:
                self.proc.kill()
            except ProcessLookupError:
                pass
        self.finish()
        if reason:
            print(f'[claude-p] turn {self.id} killed: {reason}', flush=True)

    def finish(self):
        if self.done:
            return
        self.done = True
        for tid, tu in self.tool_uses.items():
            TOOL_INDEX.pop(tid, None)
            fut = tu.get('future')
            if fut and not fut.done():
                fut.set_result({'content': [{'type': 'text', 'text': 'turn ended'}], 'isError': True})
        TURNS.pop(self.id, None)
        if self.holds_slot:
            self.holds_slot = False
            _sem().release()
        shutil.rmtree(self.dir, ignore_errors=True)


def _err_event(message, etype='api_error'):
    return {'type': 'error', 'error': {'type': etype, 'message': message}}


def _spec_from_body(body):
    """Everything that decides the claude invocation + the prompt prefix (= what the cache keys on)."""
    model, effort = parse_model(body.get('model'))
    bridged, builtin = split_tools(body.get('tools'), body.get('tool_choice'))
    sys_txt, lead = split_system(body.get('system'))
    content = build_user_content(body.get('messages'), lead)
    if lead:
        sys_txt += LEAD_NOTE
    if any(b.get('text', '').startswith('<msg from=') for b in content if b.get('type') == 'text'):
        sys_txt = (sys_txt + HISTORY_NOTE) if sys_txt else HISTORY_NOTE.strip()
    try:
        max_tokens = int(body.get('max_tokens') or 0)
    except (TypeError, ValueError):
        max_tokens = 0
    return {'model': model, 'effort': effort, 'bridged': bridged, 'builtin': builtin,
            'content': content, 'sys_txt': sys_txt, 'max_tokens': max_tokens}


async def _start_turn(body):
    spec = _spec_from_body(body)
    _remember_for_keepalive(spec)
    return await _launch(spec)


async def _launch(spec, ping=False):
    model, effort = spec['model'], spec['effort']
    bridged, builtin, content, sys_txt = spec['bridged'], spec['builtin'], spec['content'], spec['sys_txt']
    try:
        await asyncio.wait_for(_sem().acquire(), timeout=5 if ping else 90)
    except asyncio.TimeoutError:
        return None, _err_event('claude -p 同时运行的进程太多,稍后再试', 'overloaded_error')

    turn = Turn(model)
    turn.ping = ping
    turn.holds_slot = True
    TURNS[turn.id] = turn
    sys_file = os.path.join(turn.dir, 'system.md')
    with open(sys_file, 'w', encoding='utf-8') as f:
        f.write(sys_txt or 'You are a helpful assistant.')

    args = [_bin(), '--print',
            '--input-format', 'stream-json', '--output-format', 'stream-json',
            '--verbose', '--include-partial-messages',
            '--model', model,
            '--system-prompt-file', sys_file,
            '--setting-sources', '',
            '--strict-mcp-config',
            '--disable-slash-commands',
            '--no-session-persistence',
            '--permission-mode', 'dontAsk',
            '--thinking-display', os.environ.get('CLAUDE_P_THINKING_DISPLAY', 'summarized'),
            '--tools', ','.join(builtin)]
    allowed = list(builtin)
    if bridged:
        tools_file = os.path.join(turn.dir, 'tools.json')
        with open(tools_file, 'w', encoding='utf-8') as f:
            json.dump(bridged, f, ensure_ascii=False)
        mcp_file = os.path.join(turn.dir, 'mcp.json')
        with open(mcp_file, 'w', encoding='utf-8') as f:
            json.dump({'mcpServers': {'app': {
                'type': 'stdio', 'command': sys.executable, 'args': [BRIDGE_SCRIPT],
                'env': {'CLAUDE_P_TOOLS_FILE': tools_file, 'CLAUDE_P_BRIDGE_URL': BRIDGE_URL,
                        'CLAUDE_P_TURN': turn.id, 'CLAUDE_P_TURN_TOKEN': turn.token},
            }}}, f)
        args += ['--mcp-config', mcp_file]
        allowed.append('mcp__app')
    if allowed:
        args += ['--allowedTools', ','.join(allowed)]
    if effort:
        args += ['--effort', effort]

    extra = {}
    if spec['max_tokens'] > 32000:
        extra['CLAUDE_CODE_MAX_OUTPUT_TOKENS'] = str(min(spec['max_tokens'], 128000))

    try:
        turn.proc = await asyncio.create_subprocess_exec(
            *args, cwd=CWD_DIR, env=_child_env(extra),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, limit=64 * 1024 * 1024)
    except Exception as exc:
        turn.finish()
        return None, _err_event(f'无法启动 claude: {exc}')

    line = json.dumps({'type': 'user', 'message': {'role': 'user', 'content': content}}, ensure_ascii=False)
    turn.proc.stdin.write((line + '\n').encode('utf-8'))
    await turn.proc.stdin.drain()
    asyncio.ensure_future(_read_stdout(turn))
    asyncio.ensure_future(_read_stderr(turn))
    asyncio.ensure_future(_start_watchdog(turn))
    _ensure_reaper()
    return turn, None


async def _start_watchdog(turn):
    await asyncio.sleep(START_TIMEOUT)
    if not turn.done and not turn.msg_open and turn.next_index == 0 and not turn.tool_uses:
        turn.emit(_err_event(f'claude -p {int(START_TIMEOUT)} 秒内没有开始回复 {turn.stderr_tail[-300:]}'))
        turn.emit({'_ctl': 'end'})
        await turn.kill('start timeout')


async def _read_stderr(turn):
    try:
        while True:
            chunk = await turn.proc.stderr.read(4096)
            if not chunk:
                break
            turn.stderr_tail = (turn.stderr_tail + chunk.decode('utf-8', 'replace'))[-4000:]
    except Exception:
        pass


async def _read_stdout(turn):
    got_result = False
    try:
        while True:
            raw = await turn.proc.stdout.readline()
            if not raw:
                break
            try:
                ev = json.loads(raw)
            except Exception:
                continue
            turn.touch()
            if await _translate(turn, ev):
                got_result = True
                break
    except Exception as exc:
        print(f'[claude-p] reader error: {exc}', flush=True)
    if not got_result and not turn.done:
        msg = 'claude -p 进程意外退出'
        if turn.stderr_tail.strip():
            msg += ': ' + turn.stderr_tail.strip()[-300:]
        turn.emit(_err_event(msg))
        turn.emit({'_ctl': 'end'})
    try:
        if turn.proc.stdin and not turn.proc.stdin.is_closing():
            turn.proc.stdin.close()
    except Exception:
        pass
    try:
        await asyncio.wait_for(turn.proc.wait(), timeout=8)
    except asyncio.TimeoutError:
        pass
    await turn.kill()


def _open_message(turn, usage=None):
    if turn.msg_open:
        return
    turn.msg_open = True
    turn.next_index = 0
    turn.out_tokens = 0
    u = usage or {}
    turn.emit({'type': 'message_start', 'message': {
        'id': 'msg_cp_' + uuid.uuid4().hex[:20], 'type': 'message', 'role': 'assistant',
        'content': [], 'model': turn.model, 'stop_reason': None, 'stop_sequence': None,
        'usage': {
            'input_tokens': u.get('input_tokens', 0),
            'cache_read_input_tokens': u.get('cache_read_input_tokens', 0),
            'cache_creation_input_tokens': u.get('cache_creation_input_tokens', 0),
            'output_tokens': 0,
        }}})


def _close_message(turn, stop_reason):
    turn.emit({'type': 'message_delta', 'delta': {'stop_reason': stop_reason, 'stop_sequence': None},
               'usage': {'output_tokens': turn.out_tokens}})
    turn.emit({'type': 'message_stop'})
    turn.msg_open = False


async def _translate(turn, ev):
    """Translate one claude stream-json event. Returns True when the turn is over."""
    et = ev.get('type')
    if et == 'stream_event' and not ev.get('parent_tool_use_id'):
        e = ev.get('event') or {}
        st = e.get('type')
        if st == 'message_start':
            u = (e.get('message') or {}).get('usage') or {}
            turn.ctx_tokens = sum(int(u.get(k) or 0) for k in
                                  ('input_tokens', 'cache_read_input_tokens', 'cache_creation_input_tokens'))
            _open_message(turn, u)
            turn.idx_map = {}
            turn.call_bridged = False
        elif st == 'content_block_start':
            cb = dict(e.get('content_block') or {})
            ctype = cb.get('type')
            ours = None
            if ctype == 'thinking':
                ours = {'type': 'thinking', 'thinking': '', 'signature': ''}
            elif ctype == 'text':
                ours = {'type': 'text', 'text': ''}
            elif ctype == 'tool_use' and str(cb.get('name', '')).startswith(TOOL_PREFIX):
                name = cb['name'][len(TOOL_PREFIX):]
                ours = {'type': 'tool_use', 'id': cb.get('id'), 'name': name, 'input': {}}
                turn.call_bridged = True
                turn.cur_tool = {'id': cb.get('id'), 'name': name, 'json': ''}
            if ours is not None:
                if not turn.msg_open:
                    _open_message(turn)
                idx = turn.next_index
                turn.next_index += 1
                turn.idx_map[e.get('index')] = (idx, ctype)
                turn.emit({'type': 'content_block_start', 'index': idx, 'content_block': ours})
        elif st == 'content_block_delta':
            m = turn.idx_map.get(e.get('index'))
            if m:
                d = e.get('delta') or {}
                if d.get('type') == 'input_json_delta' and turn.cur_tool:
                    turn.cur_tool['json'] += d.get('partial_json', '')
                turn.emit({'type': 'content_block_delta', 'index': m[0], 'delta': d})
        elif st == 'content_block_stop':
            m = turn.idx_map.get(e.get('index'))
            if m:
                if m[1] == 'tool_use' and turn.cur_tool:
                    await _register_tool(turn, turn.cur_tool)
                    turn.cur_tool = None
                turn.emit({'type': 'content_block_stop', 'index': m[0]})
        elif st == 'message_delta':
            out = (e.get('usage') or {}).get('output_tokens')
            if out:
                turn.out_tokens += out
        elif st == 'message_stop':
            if turn.call_bridged and turn.msg_open:
                _close_message(turn, 'tool_use')
                turn.waiting_results = True
                turn.emit({'_ctl': 'suspend'})
        return False

    if et == 'result':
        if ev.get('is_error') or ev.get('subtype') not in (None, 'success'):
            msg = ev.get('result') or ev.get('subtype') or 'claude -p error'
            if isinstance(ev.get('errors'), list) and ev['errors']:
                msg = '%s %s' % (msg, ev['errors'][:2])
            if turn.msg_open:
                _close_message(turn, 'end_turn')
            turn.emit(_err_event('claude -p: %s' % msg))
        else:
            if not turn.msg_open:
                _open_message(turn, ev.get('usage'))
                if ev.get('result'):
                    turn.emit({'type': 'content_block_start', 'index': 0, 'content_block': {'type': 'text', 'text': ''}})
                    turn.emit({'type': 'content_block_delta', 'index': 0, 'delta': {'type': 'text_delta', 'text': ev['result']}})
                    turn.emit({'type': 'content_block_stop', 'index': 0})
            _close_message(turn, 'end_turn')
        turn.emit({'_ctl': 'end'})
        return True

    if et == 'system' and ev.get('subtype') == 'api_retry':
        print(f"[claude-p] api_retry: {str(ev.get('error'))[:200]}", flush=True)
    if et == 'rate_limit_event':
        save_rate_limits(ev.get('rate_limit_info'))
    return False


# ---------------------------------------------------------------------------
# subscription usage (5h / 7d windows), taken from claude's rate_limit_event
# ---------------------------------------------------------------------------

RATE_FILE = os.path.join(HOME_DIR, 'rate_limits.json')
_last_probe = 0.0


def save_rate_limits(info):
    if not isinstance(info, dict):
        return
    try:
        tmp = RATE_FILE + '.tmp'
        with open(tmp, 'w') as f:
            json.dump({'info': info, 'updated_at': int(time.time())}, f)
        os.replace(tmp, RATE_FILE)
    except OSError:
        pass


def load_rate_limits():
    try:
        with open(RATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


async def probe_rate_limits():
    """Tiny haiku call whose only purpose is to receive a fresh rate_limit_event."""
    global _last_probe
    if time.time() - _last_probe < 60:
        return load_rate_limits()
    _last_probe = time.time()
    _ensure_dirs()
    try:
        p = await asyncio.create_subprocess_exec(
            _bin(), '--print', '--model', 'haiku', '--tools', '', '--setting-sources', '',
            '--strict-mcp-config', '--disable-slash-commands', '--no-session-persistence',
            '--system-prompt', 'Reply with one character.', '--output-format', 'stream-json', '--verbose', '.',
            cwd=CWD_DIR, env=_child_env(), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, limit=16 * 1024 * 1024)
        out, _ = await asyncio.wait_for(p.communicate(), timeout=90)
        for line in out.decode('utf-8', 'replace').splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get('type') == 'rate_limit_event':
                save_rate_limits(ev.get('rate_limit_info'))
    except Exception as exc:
        print(f'[claude-p] probe failed: {exc}', flush=True)
    return load_rate_limits()


async def probe_endpoint(request: Request):
    if not _authorized(request):
        return JSONResponse({'error': 'unauthorized'}, status_code=401)
    return JSONResponse(await probe_rate_limits() or {})


async def _register_tool(turn, tool):
    try:
        args = json.loads(tool['json']) if tool['json'] else {}
    except Exception:
        args = {}
    loop = asyncio.get_event_loop()
    async with turn.cond:
        turn.tool_uses[tool['id']] = {'name': tool['name'], 'input': args,
                                      'future': loop.create_future(), 'claimed': False}
        TOOL_INDEX[tool['id']] = turn
        turn.cond.notify_all()


def _canon(x):
    return json.dumps(x, sort_keys=True, ensure_ascii=False)


async def bridge_call(request: Request):
    if request.headers.get('x-forwarded-for') or request.headers.get('x-real-ip'):
        return JSONResponse({'error': 'loopback only'}, status_code=403)
    d = await request.json()
    turn = TURNS.get(d.get('turn', ''))
    if not turn or not secrets.compare_digest(str(d.get('token', '')), turn.token):
        return JSONResponse({'content': [{'type': 'text', 'text': 'unknown turn'}], 'isError': True}, status_code=403)
    name, args = d.get('name', ''), d.get('arguments') or {}
    deadline = time.monotonic() + 60
    tu = None
    async with turn.cond:
        while tu is None:
            same = [t for t in turn.tool_uses.values() if t['name'] == name and not t['claimed']]
            exact = [t for t in same if _canon(t['input']) == _canon(args)]
            tu = (exact or same or [None])[0]
            if tu:
                tu['claimed'] = True
                break
            left = deadline - time.monotonic()
            if left <= 0 or turn.done:
                return JSONResponse({'content': [{'type': 'text', 'text': 'tool call not announced'}], 'isError': True})
            try:
                await asyncio.wait_for(turn.cond.wait(), timeout=left)
            except asyncio.TimeoutError:
                pass
    try:
        result = await asyncio.wait_for(asyncio.shield(tu['future']), timeout=TOOL_WAIT_TIMEOUT)
    except asyncio.TimeoutError:
        result = {'content': [{'type': 'text', 'text': 'tool timed out'}], 'isError': True}
    return JSONResponse(result)


def _to_mcp_result(block):
    c = block.get('content')
    items = []
    if isinstance(c, list):
        for x in c:
            if not isinstance(x, dict):
                continue
            if x.get('type') == 'text':
                items.append({'type': 'text', 'text': x.get('text', '')})
            elif x.get('type') == 'image':
                src = x.get('source') or {}
                if src.get('type') == 'base64':
                    items.append({'type': 'image', 'data': src.get('data', ''),
                                  'mimeType': src.get('media_type', 'image/png')})
                elif src.get('url'):
                    items.append({'type': 'text', 'text': '[image] ' + src['url']})
    elif c is not None:
        items.append({'type': 'text', 'text': c if isinstance(c, str) else json.dumps(c, ensure_ascii=False)})
    if not items:
        items = [{'type': 'text', 'text': '(empty result)'}]
    return {'content': items, 'isError': bool(block.get('is_error'))}


# ---------------------------------------------------------------------------
# keep-alive + quota fallback settings (env)
# ---------------------------------------------------------------------------
KEEPALIVE_FILE = os.path.join(HOME_DIR, 'keepalive.json')
KEEP_ON = os.environ.get('CLAUDE_P_KEEPALIVE', '1') == '1'
KEEP_IDLE = float(os.environ.get('CLAUDE_P_KEEP_IDLE', str(50 * 60)))   # 1h cache: refresh at 50 min idle
KEEP_MAX = int(os.environ.get('CLAUDE_P_KEEP_MAX', '8'))                 # ~7.5h, then let it go
# When the subscription window is used up, forward the same request to a normal API.
FALLBACK_URL = os.environ.get('CLAUDE_P_FALLBACK_URL', '')     # e.g. https://api.anthropic.com/v1/messages
FALLBACK_KEY = os.environ.get('CLAUDE_P_FALLBACK_KEY', '')
FALLBACK_MODEL = os.environ.get('CLAUDE_P_FALLBACK_MODEL', '')  # empty = keep the request's model
PING_TEXT = ('<system-reminder>缓存保温（系统自动发出，对方看不到，你的回复也不会显示）：'
             '只回复一个「.」，不要思考，不要调用任何工具。</system-reminder>')
_KEEP = {'spec': None, 'last_real': 0.0, 'last_ping': 0.0, 'count': 0, 'last_usage': None}
_LIMIT_RE = re.compile(r'usage limit|rate.?limit|limit reached|hit your limit|429|quota|out of (extra )?usage', re.I)
_CTX_RE = re.compile(r'prompt is too long|context (window|length)|too many tokens|maximum context|input is too long', re.I)


def load_settings():
    return {'keepalive': KEEP_ON, 'fallback': bool(FALLBACK_URL)}


def _save_keep_status():
    try:
        tmp = KEEPALIVE_FILE + '.tmp'
        with open(tmp, 'w') as f:
            json.dump({'armed': bool(_KEEP['spec']), 'last_real': _KEEP['last_real'],
                       'last_ping': _KEEP['last_ping'], 'count': _KEEP['count'],
                       'max': KEEP_MAX, 'idle_minutes': int(KEEP_IDLE // 60),
                       'last_usage': _KEEP['last_usage']}, f)
        os.replace(tmp, KEEPALIVE_FILE)
    except OSError:
        pass


def _remember_for_keepalive(spec):
    """Keep the main chat's prompt prefix (the request that carries tools) up to its last cache mark."""
    if not spec['bridged']:
        return
    content = spec['content']
    marks = [i for i, b in enumerate(content) if b.get('cache_control')]
    if not marks:
        return
    _KEEP.update(spec=dict(spec, content=content[:marks[-1] + 1]), last_real=time.time(), count=0)
    _save_keep_status()


async def _keepalive_tick():
    spec = _KEEP['spec']
    if not spec or not load_settings()['keepalive'] or _KEEP['count'] >= KEEP_MAX:
        return
    if time.time() - max(_KEEP['last_real'], _KEEP['last_ping']) < KEEP_IDLE:
        return
    if TURNS or _limited_now():
        return
    ping_spec = dict(spec, content=list(spec['content']) + [{'type': 'text', 'text': PING_TEXT}], max_tokens=0)
    turn, err = await _launch(ping_spec, ping=True)
    _KEEP['last_ping'] = time.time()
    _KEEP['count'] += 1
    if err:
        print(f'[claude-p] keepalive skipped: {err["error"]["message"]}', flush=True)
        _save_keep_status()
        return
    usage = {}
    try:
        while True:
            ev = await asyncio.wait_for(turn.queue.get(), timeout=180)
            if ev.get('type') == 'message_start':
                usage = ev['message'].get('usage') or {}
            if ev.get('_ctl'):
                break
    except asyncio.TimeoutError:
        pass
    await turn.kill()
    _KEEP['last_usage'] = {'cache_read': usage.get('cache_read_input_tokens', 0),
                           'cache_write': usage.get('cache_creation_input_tokens', 0)}
    print(f'[claude-p] keepalive #{_KEEP["count"]}: cache_read={_KEEP["last_usage"]["cache_read"]} '
          f'cache_write={_KEEP["last_usage"]["cache_write"]}', flush=True)
    _save_keep_status()


# ---------------------------------------------------------------------------
# context guard / quota fallback / prompt-too-long retry
# ---------------------------------------------------------------------------

def _ctx_limit(model):
    m = (model or '').lower()
    big = '[1m]' in m or m in ('opus', 'sonnet') or 'opus-5-5' in m or 'sonnet-5-5' in m
    return int((1_000_000 if big else 200_000) * 0.85)


def _limited_now():
    raw = load_rate_limits() or {}
    info = raw.get('info') or {}
    if info.get('status') == 'rejected':
        resets = info.get('resetsAt') or 0
        return not resets or resets > time.time()
    return False


def _fallback_row():
    if not FALLBACK_URL:
        return None
    url = FALLBACK_URL.rstrip('/')
    if not url.endswith('/messages'):
        url += '/messages' if url.endswith('/v1') else '/v1/messages'
    return url, FALLBACK_KEY, FALLBACK_MODEL, 'fallback'


def _fallback_body(body, row):
    send = {k: v for k, v in body.items() if not k.startswith('_')}
    if row[2]:
        send['model'] = row[2]
    return send


def _fallback_headers(row):
    return {'Content-Type': 'application/json', 'x-api-key': row[1], 'anthropic-version': '2023-06-01'}


async def _fallback_stream(body, row):
    import httpx
    print('[claude-p] subscription limit -> fallback API', flush=True)
    send = dict(_fallback_body(body, row), stream=True)
    async with httpx.AsyncClient(timeout=httpx.Timeout(600, connect=20)) as c:
        async with c.stream('POST', row[0], json=send, headers=_fallback_headers(row)) as resp:
            if resp.status_code != 200:
                raw = (await resp.aread()).decode('utf-8', 'replace')[:300]
                yield _sse_line(_err_event(f'订阅额度用完,备用 API 也失败了 ({resp.status_code}): {raw}'))
                return
            async for line in resp.aiter_lines():
                yield line + '\n'


async def _fallback_json(body, row):
    import httpx
    print('[claude-p] subscription limit -> fallback API', flush=True)
    async with httpx.AsyncClient(timeout=httpx.Timeout(600, connect=20)) as c:
        resp = await c.post(row[0], json=dict(_fallback_body(body, row), stream=False), headers=_fallback_headers(row))
    try:
        return JSONResponse(resp.json(), status_code=resp.status_code)
    except ValueError:
        return JSONResponse(_err_event(f'备用 API 返回 {resp.status_code}'), status_code=502)


def _trim_history(body):
    """Drop the oldest half of the history (keeps the newest exchange). None if nothing left to drop."""
    msgs = list(body.get('messages') or [])
    split = len(msgs)
    while split > 0 and msgs[split - 1].get('role') == 'user':
        split -= 1
    history, latest = msgs[:split], msgs[split:]
    if len(history) < 4:
        return None
    keep = history[len(history) // 2:]
    while keep and keep[0].get('role') != 'user':
        keep = keep[1:]
    note = {'role': 'user', 'content': '(更早的对话因为上下文太长,这次没有带上)'}
    ack = {'role': 'assistant', 'content': '嗯。'}
    return dict(body, messages=[note, ack] + keep + latest)


async def _recover(body, msg, retried, stream):
    """After a failed start: retry with less history, or hand over to the fallback API."""
    if _CTX_RE.search(msg) and not retried:
        trimmed = _trim_history(body)
        if trimmed:
            t, err = await _start_turn(trimmed)
            if t:
                print(f'[claude-p] context too long -> retry with {len(trimmed["messages"])} msgs', flush=True)
                return _stream(t, trimmed, True) if stream else await _collect(t, trimmed, True)
    if _LIMIT_RE.search(msg) or _limited_now():
        row = _fallback_row()
        if row:
            return _fallback_stream(body, row) if stream else await _fallback_json(body, row)
    return None


def _find_continuation(body):
    msgs = body.get('messages') or []
    if not msgs or msgs[-1].get('role') != 'user' or not isinstance(msgs[-1].get('content'), list):
        return None, []
    results = [b for b in msgs[-1]['content'] if isinstance(b, dict) and b.get('type') == 'tool_result']
    for b in results:
        t = TOOL_INDEX.get(b.get('tool_use_id'))
        if t and not t.done and t.waiting_results:
            if t.ctx_tokens > _ctx_limit(t.model):
                # A long tool loop filled claude's own context: hand over to the app's (compacted)
                # message list instead; the cold start below rebuilds the prompt from it.
                print(f'[claude-p] turn {t.id} context {t.ctx_tokens} too large -> restart from app history',
                      flush=True)
                asyncio.ensure_future(t.kill('context guard'))
                return None, results
            return t, results
    return None, results


def _deliver(turn, results):
    turn.waiting_results = False
    turn.touch()
    for b in results:
        tu = turn.tool_uses.get(b.get('tool_use_id'))
        if tu and not tu['future'].done():
            tu['future'].set_result(_to_mcp_result(b))
    for tid, tu in turn.tool_uses.items():   # anything the caller did not answer
        if not tu['future'].done():
            tu['future'].set_result({'content': [{'type': 'text', 'text': '(no result)'}], 'isError': True})


PING_SSE = 'event: ping\ndata: {"type": "ping"}\n\n'


def _sse_line(ev):
    return 'event: %s\ndata: %s\n\n' % (ev['type'], json.dumps(ev, ensure_ascii=False))


async def _turn_events(turn):
    """Anthropic event dicts until the turn suspends/ends; None = keep-alive tick. Kills the turn if abandoned."""
    finished = False
    try:
        while True:
            try:
                ev = await asyncio.wait_for(turn.queue.get(), timeout=15)
            except asyncio.TimeoutError:
                if turn.done and turn.queue.empty():
                    finished = True
                    return
                yield None
                continue
            if ev.get('_ctl'):
                finished = True
                return
            yield ev
    finally:
        if not finished:   # client went away mid-stream
            await turn.kill('client disconnected')


async def _stream(turn, body, retried=False):
    started = False
    async for ev in _turn_events(turn):
        if ev is None:
            yield PING_SSE
            continue
        if ev['type'] == 'error' and not started:
            alt = await _recover(body, ev['error'].get('message', ''), retried, True)
            if alt is not None:
                async for chunk in alt:
                    yield chunk
                return
        if ev['type'] == 'message_start':
            started = True
        yield _sse_line(ev)


async def _collect(turn, body=None, retried=False):
    """Non-streaming: assemble one Messages API response."""
    msg, blocks, stop, err = None, {}, 'end_turn', None
    async for ev in _turn_events(turn):
        if ev is None:
            continue
        t = ev['type']
        if t == 'message_start':
            msg = ev['message']
        elif t == 'content_block_start':
            blocks[ev['index']] = dict(ev['content_block'], _json='')
        elif t == 'content_block_delta':
            b, d = blocks.get(ev['index']), ev['delta']
            if b is None:
                continue
            if d.get('type') == 'text_delta':
                b['text'] = b.get('text', '') + d.get('text', '')
            elif d.get('type') == 'thinking_delta':
                b['thinking'] = b.get('thinking', '') + d.get('thinking', '')
            elif d.get('type') == 'signature_delta':
                b['signature'] = b.get('signature', '') + d.get('signature', '')
            elif d.get('type') == 'input_json_delta':
                b['_json'] += d.get('partial_json', '')
        elif t == 'message_delta':
            stop = ev['delta'].get('stop_reason') or stop
            if msg:
                msg['usage']['output_tokens'] = ev.get('usage', {}).get('output_tokens', 0)
        elif t == 'error':
            err = ev
    if err and not blocks:
        if body is not None:
            alt = await _recover(body, err['error'].get('message', ''), retried, False)
            if alt is not None:
                return alt
        return JSONResponse(err, status_code=500)
    content = []
    for i in sorted(blocks):
        b = blocks[i]
        js = b.pop('_json', '')
        if b['type'] == 'tool_use':
            try:
                b['input'] = json.loads(js) if js else {}
            except Exception:
                b['input'] = {}
        content.append(b)
    msg = msg or {'id': 'msg_cp_' + uuid.uuid4().hex[:20], 'type': 'message', 'role': 'assistant',
                  'model': turn.model, 'usage': {'input_tokens': 0, 'output_tokens': 0}}
    msg['content'] = content
    msg['stop_reason'] = stop
    return JSONResponse(msg)


def _authorized(request: Request):
    if request.headers.get('x-forwarded-for') or request.headers.get('x-real-ip'):
        return False  # came in through nginx: this endpoint is loopback-only
    host = request.client.host if request.client else ''
    if host not in ('127.0.0.1', '::1', 'localhost'):
        return False
    key = request.headers.get('x-api-key') or ''
    auth = request.headers.get('authorization') or ''
    if auth.lower().startswith('bearer '):
        key = key or auth[7:]
    return secrets.compare_digest(key.strip(), access_key())


async def messages_endpoint(request: Request):
    if not _authorized(request):
        return JSONResponse(_err_event('unauthorized', 'authentication_error'), status_code=401)
    body = await request.json()
    stream = bool(body.get('stream'))
    sse_headers = {'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'}

    # Subscription window already exhausted: don't even start claude, go straight to the fallback API.
    if _limited_now():
        row = _fallback_row()
        if row:
            if stream:
                return StreamingResponse(_fallback_stream(body, row), media_type='text/event-stream',
                                         headers=sse_headers)
            return await _fallback_json(body, row)

    turn, results = _find_continuation(body)
    if turn:
        _deliver(turn, results)
        print(f'[claude-p] turn {turn.id} continue with {len(results)} tool result(s)', flush=True)
    else:
        turn, err = await _start_turn(body)
        if err:
            if stream:
                async def _one():
                    yield _sse_line(err)
                return StreamingResponse(_one(), media_type='text/event-stream')
            return JSONResponse(err, status_code=529 if err['error']['type'] == 'overloaded_error' else 500)
        print(f'[claude-p] turn {turn.id} start model={turn.model} msgs={len(body.get("messages") or [])}'
              f' tools={len(body.get("tools") or [])}', flush=True)

    if stream:
        return StreamingResponse(_stream(turn, body), media_type='text/event-stream', headers=sse_headers)
    return await _collect(turn, body)


def _ensure_reaper():
    global _REAPER
    if _REAPER is None or _REAPER.done():
        _REAPER = asyncio.ensure_future(_reap_loop())


async def _reap_loop():
    n = 0
    while True:
        await asyncio.sleep(60)
        n += 1
        now = time.monotonic()
        for t in list(TURNS.values()):
            if now - t.touched > IDLE_TURN_TTL:
                await t.kill('idle')
        if n % 5 == 0:
            try:
                await _keepalive_tick()
            except Exception as exc:
                print(f'[claude-p] keepalive error: {exc}', flush=True)


async def status_endpoint(request: Request):
    if not _authorized(request):
        return JSONResponse({'error': 'unauthorized'}, status_code=401)
    ver = ''
    try:
        p = await asyncio.create_subprocess_exec(_bin(), '--version', env=_child_env(),
                                                 stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, _ = await asyncio.wait_for(p.communicate(), timeout=20)
        ver = out.decode().strip()
    except Exception as exc:
        ver = f'error: {exc}'
    return JSONResponse({'bin': _bin(), 'version': ver, 'token': bool(_oauth_token()),
                         'settings': load_settings(), 'limited': _limited_now(),
                         'keepalive': {k: v for k, v in _KEEP.items() if k != 'spec'} | {'armed': bool(_KEEP['spec'])},
                         'turns': [{'id': t.id, 'model': t.model, 'waiting_tools': t.waiting_results,
                                    'idle_s': int(time.monotonic() - t.touched)} for t in TURNS.values()]})


def register(app):
    """Add the claude -p routes to the gateway FastAPI app."""
    _ensure_dirs()
    access_key()
    app.add_api_route('/claude-p/v1/messages', messages_endpoint, methods=['POST'])
    app.add_api_route('/claude-p/_bridge/call', bridge_call, methods=['POST'])
    app.add_api_route('/claude-p/status', status_endpoint, methods=['GET'])
    app.add_api_route('/claude-p/probe', probe_endpoint, methods=['POST'])
    print(f'[claude-p] routes ready, bin={_bin()} token={"yes" if _oauth_token() else "no"}', flush=True)
