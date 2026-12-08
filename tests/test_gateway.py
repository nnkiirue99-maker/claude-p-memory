"""Gateway tests.

Unit part: how a Messages API request becomes ONE claude -p user message.
End-to-end part (skipped when `claude` is not installed): a real `claude -p` process,
pointed at a scripted fake Anthropic API (mock_anthropic.py) instead of your account,
driven by companion.chat.reply() with a recall round trip through the MCP bridge.
No subscription quota is used.
"""
import json
import os
import shutil
import socket
import subprocess
import sys
import time

import pytest
import requests

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, 'gateway'))
sys.path.insert(0, ROOT)

import claude_p  # noqa: E402

ONE_HOUR = {'type': 'ephemeral', 'ttl': '1h'}


def test_split_system_keeps_persona_alone():
    sys_txt, lead = claude_p.split_system([
        {'type': 'text', 'text': '人设', 'cache_control': ONE_HOUR},
        {'type': 'text', 'text': '摘要', 'cache_control': ONE_HOUR}])
    assert sys_txt == '人设'
    assert lead[0]['text'] == '<system_context>\n摘要\n</system_context>'


def test_history_is_flattened_with_one_cache_mark():
    msgs = [{'role': 'user', 'content': '早'},
            {'role': 'assistant', 'content': [{'type': 'thinking', 'thinking': 'x', 'signature': 's'},
                                              {'type': 'text', 'text': '早呀'}]},
            {'role': 'user', 'content': [{'type': 'text', 'text': '吃了面', 'cache_control': ONE_HOUR}]},
            {'role': 'assistant', 'content': '好吃吗'},
            {'role': 'user', 'content': '好吃'}]
    _, lead = claude_p.split_system([{'type': 'text', 'text': 'p'},
                                     {'type': 'text', 'text': 's', 'cache_control': ONE_HOUR}])
    out = claude_p.build_user_content(msgs, lead)
    texts = [b.get('text') for b in out]
    assert texts[1] == '<msg from="user">\n早\n</msg>'
    assert texts[2] == '<msg from="assistant">\n早呀\n</msg>'          # thinking dropped
    assert texts[-1] == '好吃'                                          # newest message, untagged
    marked = [b for b in out if b.get('cache_control')]
    assert len(marked) == 1 and marked[0]['text'].endswith('吃了面\n</msg>')


def test_spec_uses_no_session_and_no_compaction():
    env = claude_p._child_env()
    assert env['DISABLE_AUTO_COMPACT'] == '1' and 'ANTHROPIC_API_KEY' not in env


# --------------------------------------------------------------------------- e2e

def _free_port():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    p = s.getsockname()[1]
    s.close()
    return p


@pytest.mark.skipif(not shutil.which('claude'), reason='claude CLI not installed')
def test_end_to_end_recall_through_real_claude_p(tmp_path, monkeypatch):
    gw_port, mock_port = _free_port(), _free_port()
    home, log = tmp_path / 'home', tmp_path / 'mock.jsonl'
    env = dict(os.environ, CLAUDE_P_HOME=str(home), MOCK_LOG=str(log), CLAUDE_P_KEEPALIVE='0',
               CLAUDE_P_PORT=str(gw_port),
               CLAUDE_P_BRIDGE_URL=f'http://127.0.0.1:{gw_port}/claude-p/_bridge/call',
               CLAUDE_P_EXTRA_ENV=json.dumps({'ANTHROPIC_BASE_URL': f'http://127.0.0.1:{mock_port}',
                                              'ANTHROPIC_API_KEY': 'sk-mock'}))
    mock = subprocess.Popen([sys.executable, os.path.join(HERE, 'mock_anthropic.py'), str(mock_port)], env=env)
    gw = subprocess.Popen([sys.executable, os.path.join(ROOT, 'gateway', 'server.py')], env=env,
                          stdout=open(tmp_path / 'gw.log', 'w'), stderr=subprocess.STDOUT)
    try:
        for _ in range(100):
            try:
                requests.get(f'http://127.0.0.1:{gw_port}/claude-p/status', timeout=1)
                break
            except Exception:
                time.sleep(0.2)
        from companion import config, db, chunks, chat
        monkeypatch.setattr(config, 'EMBED_MODEL', '')
        monkeypatch.setattr(config, 'GATEWAY_URL', f'http://127.0.0.1:{gw_port}/claude-p/v1/messages')
        monkeypatch.setattr(config, 'GATEWAY_KEY_FILE', str(home / 'access.key'))
        monkeypatch.setattr(config, 'SUMMARY_API_KEY', '')
        conn = db.connect(str(tmp_path / 'c.db'))
        # an old memory, already folded into the summary (outside the raw window)
        db.add_message(conn, 1, 'user', '楼下那家面馆叫小满，牛肉面十八块', '2026-11-01 12:00:00')
        for i in range(9):
            db.add_message(conn, 1, 'assistant' if i % 2 == 0 else 'user', f'嗯{i}', '2026-11-01 12:0%d:00' % (i + 1))
        chunks.build_chunks(conn, size=10, embed=None)
        conn.execute("UPDATE sessions SET summary='【最早期】11-01 聊过楼下的面馆。', compressed_up_to=10 WHERE id=1")
        conn.commit()

        calls = []
        out = chat.reply(1, 'CALLTOOL 小满 那家店还记得吗', conn=conn, persona='你是测试AI。',
                         on_tool=lambda n, a, r: calls.append((n, a, r)))
        assert calls and calls[0][0] == 'recall' and calls[0][1] == {'query': '小满'}
        assert '牛肉面十八块' in calls[0][2]                     # original words came back from chunks
        assert out.startswith('我去翻翻。') and '牛肉面十八块' in out   # ...and reached the model

        # what claude actually sent upstream
        bodies = [json.loads(l)['body'] for l in open(log)]
        first = next(b for b in bodies if b.get('messages') and 'CALLTOOL' in json.dumps(b, ensure_ascii=False))
        sys_txt = json.dumps(first.get('system'), ensure_ascii=False)
        user_txt = json.dumps(first['messages'], ensure_ascii=False)
        assert '你是测试AI' in sys_txt
        assert '【最早期】11-01 聊过楼下的面馆' in user_txt and '<system_context>' in user_txt
        assert '【记忆目录】' in user_txt
        assert sorted(t['name'] for t in first.get('tools') or []) == ['mcp__app__memo', 'mcp__app__recall']
        n_marks = (sum(1 for m in first['messages'] if isinstance(m['content'], list)
                       for b in m['content'] if b.get('cache_control'))
                   + sum(1 for b in first.get('system') or [] if isinstance(b, dict) and b.get('cache_control'))
                   + sum(1 for t in first.get('tools') or [] if t.get('cache_control')))
        assert n_marks <= 4
        # stored reply, and no Claude Code session file was written anywhere
        assert conn.execute("SELECT content FROM messages WHERE role='assistant' ORDER BY id DESC").fetchone()[0] == out
        assert not list((home / 'config').rglob('*.jsonl'))
        conn.close()
    finally:
        gw.terminate()
        mock.terminate()
