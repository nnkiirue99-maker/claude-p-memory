"""One chat turn, end to end. Also a tiny terminal chat:

    python -m companion.chat              # session 1
    python -m companion.chat --session 2

Flow of reply():
  1. store the user's message (the DB, not Claude Code, is the memory)
  2. kick the rolling summary in the background (never blocks the reply)
  3. build the request (persona / card+summary / anchored window / dynamic block)
  4. POST to the claude -p gateway; run recall / memo when the model asks; repeat
  5. store the reply
"""
import argparse
import os

import requests

from . import config
from . import db as _db
from . import fact_card
from . import prompt
from . import recall
from . import summarizer

TOOLS = [recall.RECALL_TOOL_DEF, fact_card.MEMO_TOOL_DEF]
MAX_TOOL_ROUNDS = 8


def gateway_key():
    key = os.environ.get('COMPANION_GATEWAY_KEY', '')
    if key:
        return key
    with open(config.GATEWAY_KEY_FILE) as f:
        return f.read().strip()


def call_model(payload, timeout=600):
    r = requests.post(config.GATEWAY_URL, json=payload, timeout=timeout,
                      headers={'x-api-key': gateway_key(), 'anthropic-version': '2023-06-01'})
    data = r.json()
    if r.status_code != 200 or data.get('type') == 'error':
        raise RuntimeError((data.get('error') or {}).get('message') or str(data)[:300])
    return data


def run_tool(conn, name, args, session_id):
    if name == 'recall':
        return recall.run_recall(conn, args, session_id=session_id)
    if name == 'memo':
        return fact_card.run_memo(conn, args)
    return f'unknown tool {name}'


def reply(session_id, user_text, conn=None, persona=None, on_tool=None):
    own = conn is None
    conn = conn or _db.connect()
    try:
        _db.add_message(conn, session_id, 'user', user_text)
        summarizer.compress_in_background(session_id, conn.execute('PRAGMA database_list').fetchone()[2])
        payload = prompt.build_request(conn, session_id, TOOLS, persona=persona)
        texts = []
        for _ in range(MAX_TOOL_ROUNDS):
            data = call_model(payload)
            content = data.get('content') or []
            texts += [b['text'] for b in content if b.get('type') == 'text' and b.get('text')]
            uses = [b for b in content if b.get('type') == 'tool_use']
            if data.get('stop_reason') != 'tool_use' or not uses:
                break
            results = []
            for tu in uses:
                out = run_tool(conn, tu['name'], tu.get('input') or {}, session_id)
                if on_tool:
                    on_tool(tu['name'], tu.get('input'), out)
                results.append({'type': 'tool_result', 'tool_use_id': tu['id'], 'content': out})
            # Same request + the tool round. The gateway recognises the tool_use ids and
            # hands the results to the claude process that is still waiting for them.
            payload['messages'] = payload['messages'] + [
                {'role': 'assistant', 'content': [b for b in content if b.get('type') in ('text', 'tool_use')]},
                {'role': 'user', 'content': results}]
        text = '\n'.join(texts).strip()
        if text:
            _db.add_message(conn, session_id, 'assistant', text)
        return text
    finally:
        if own:
            conn.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--session', type=int, default=1)
    args = ap.parse_args()
    show = lambda name, a, out: print(f'  · [{name}] {a} → {out[:80]!r}')
    print(f'session {args.session}. Ctrl-C to quit.')
    while True:
        try:
            text = input('> ').strip()
        except (EOFError, KeyboardInterrupt):
            break
        if text:
            print(reply(args.session, text, on_tool=show) or '(empty)')


if __name__ == '__main__':
    main()
