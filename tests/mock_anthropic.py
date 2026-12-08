#!/usr/bin/env python3
"""Scripted fake Anthropic Messages API, used as ANTHROPIC_BASE_URL for `claude -p`.

Logs every request body to $MOCK_LOG (jsonl) so tests can inspect exactly what
claude sends upstream (system prompt, tools, cache_control placement).
Behaviour:
  * tools include mcp__app__recall, 'CALLTOOL' in the text, no tool_result yet -> thinking + text + tool_use(recall)
  * last user message carries tool_result                 -> text echoing the result
  * otherwise                                             -> thinking + text "收到:<last text>"
"""
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOG = os.environ.get('MOCK_LOG', 'mock_requests.jsonl')
_lock = threading.Lock()


def _last_user(body):
    for m in reversed(body.get('messages') or []):
        if m.get('role') == 'user':
            return m
    return {}


def _texts(content):
    if isinstance(content, str):
        return [content]
    return [b.get('text', '') for b in content or [] if isinstance(b, dict) and b.get('type') == 'text']


def plan(body):
    tools = [t.get('name') for t in body.get('tools') or []]
    last = _last_user(body)
    content = last.get('content') if isinstance(last.get('content'), list) else []
    results = [b for b in content if isinstance(b, dict) and b.get('type') == 'tool_result']
    if results:
        r = results[-1]
        rc = r.get('content')
        rtxt = ' '.join(_texts(rc)) if isinstance(rc, list) else str(rc)
        return [('text', '工具说: ' + rtxt[:400])], 'end_turn'
    alltext = ' '.join(_texts(last.get('content')))
    if 'mcp__app__recall' in tools and 'CALLTOOL' in alltext:
        return [('thinking', '需要查一下记忆'), ('text', '我去翻翻。'),
                ('tool_use', {'id': 'toolu_mock%06d' % (abs(hash(alltext)) % 999999), 'name': 'mcp__app__recall',
                              'input': {'query': alltext.split('CALLTOOL', 1)[1].strip().split()[0]}})], 'tool_use'
    texts = [t for t in _texts(last.get('content')) if t.strip()]
    tail = texts[-1].strip().splitlines()[-1] if texts else ''
    return [('thinking', '想一想'), ('text', '收到:' + tail[:80])], 'end_turn'


def sse(handler, body):
    blocks, stop = plan(body)
    usage = {'input_tokens': 11, 'cache_read_input_tokens': 22, 'cache_creation_input_tokens': 33, 'output_tokens': 1}

    def send(ev):
        handler.wfile.write(('event: %s\ndata: %s\n\n' % (ev['type'], json.dumps(ev, ensure_ascii=False))).encode())
        handler.wfile.flush()
    send({'type': 'message_start', 'message': {'id': 'msg_mock', 'type': 'message', 'role': 'assistant',
          'model': body.get('model'), 'content': [], 'stop_reason': None, 'usage': usage}})
    for i, (kind, val) in enumerate(blocks):
        if kind == 'thinking':
            send({'type': 'content_block_start', 'index': i, 'content_block': {'type': 'thinking', 'thinking': '', 'signature': ''}})
            send({'type': 'content_block_delta', 'index': i, 'delta': {'type': 'thinking_delta', 'thinking': val}})
            send({'type': 'content_block_delta', 'index': i, 'delta': {'type': 'signature_delta', 'signature': 'sig'}})
        elif kind == 'text':
            send({'type': 'content_block_start', 'index': i, 'content_block': {'type': 'text', 'text': ''}})
            for ch in (val[:3], val[3:]):
                if ch:
                    send({'type': 'content_block_delta', 'index': i, 'delta': {'type': 'text_delta', 'text': ch}})
        else:
            send({'type': 'content_block_start', 'index': i, 'content_block': {'type': 'tool_use', 'id': val['id'], 'name': val['name'], 'input': {}}})
            js = json.dumps(val['input'], ensure_ascii=False)
            send({'type': 'content_block_delta', 'index': i, 'delta': {'type': 'input_json_delta', 'partial_json': js[:5]}})
            send({'type': 'content_block_delta', 'index': i, 'delta': {'type': 'input_json_delta', 'partial_json': js[5:]}})
        send({'type': 'content_block_stop', 'index': i})
    send({'type': 'message_delta', 'delta': {'stop_reason': stop, 'stop_sequence': None}, 'usage': {'output_tokens': 7}})
    send({'type': 'message_stop'})


class H(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get('content-length') or 0)
        raw = self.rfile.read(n)
        try:
            body = json.loads(raw)
        except Exception:
            body = {}
        with _lock, open(LOG, 'a') as f:
            f.write(json.dumps({'path': self.path, 'body': body}, ensure_ascii=False) + '\n')
        if not self.path.startswith('/v1/messages') or 'count_tokens' in self.path:
            out = json.dumps({'input_tokens': 10}).encode()
            self.send_response(200)
            self.send_header('content-type', 'application/json')
            self.send_header('content-length', str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return
        dump = json.dumps(body, ensure_ascii=False)
        if 'TOOLONG' in dump and '更早的对话' not in dump:
            out = json.dumps({'type': 'error', 'error': {'type': 'invalid_request_error',
                              'message': 'prompt is too long: 250000 tokens > 200000 maximum'}}).encode()
            self.send_response(400)
            self.send_header('content-type', 'application/json')
            self.send_header('content-length', str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return
        if body.get('stream'):
            self.send_response(200)
            self.send_header('content-type', 'text/event-stream')
            self.send_header('connection', 'close')
            self.end_headers()
            sse(self, body)
            self.close_connection = True
        else:
            blocks, stop = plan(body)
            content = []
            for kind, val in blocks:
                if kind == 'text':
                    content.append({'type': 'text', 'text': val})
                elif kind == 'tool_use':
                    content.append(dict(val, type='tool_use'))
            out = json.dumps({'id': 'msg_mock', 'type': 'message', 'role': 'assistant', 'model': body.get('model'),
                              'content': content, 'stop_reason': stop,
                              'usage': {'input_tokens': 5, 'output_tokens': 5}}, ensure_ascii=False).encode()
            self.send_response(200)
            self.send_header('content-type', 'application/json')
            self.send_header('content-length', str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    def do_GET(self):
        self.send_response(404)
        self.send_header('content-length', '0')
        self.end_headers()


if __name__ == '__main__':
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 5099
    ThreadingHTTPServer(('127.0.0.1', port), H).serve_forever()
