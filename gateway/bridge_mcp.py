#!/usr/bin/env python3
"""stdio MCP server that exposes your app's tools to a `claude -p` process.

It never runs a tool itself. Each tools/call is forwarded to the gateway
(POST CLAUDE_P_BRIDGE_URL), which hands the call back to the caller (your chat loop) as a normal
Anthropic `tool_use` and returns the `tool_result` once the caller sends it.

Environment (set by claude_p.py):
  CLAUDE_P_TOOLS_FILE  JSON list of {name, description, input_schema}
  CLAUDE_P_BRIDGE_URL  e.g. http://127.0.0.1:8787/claude-p/_bridge/call
  CLAUDE_P_TURN        turn id
  CLAUDE_P_TURN_TOKEN  per-turn secret
Standard library only.
"""
import json
import os
import sys
import threading
import urllib.request

_out_lock = threading.Lock()


def _send(obj):
    data = json.dumps(obj, ensure_ascii=False)
    with _out_lock:
        sys.stdout.write(data + "\n")
        sys.stdout.flush()


def _log(msg):
    sys.stderr.write("[claude-p-bridge] " + msg + "\n")
    sys.stderr.flush()


def _load_tools():
    with open(os.environ["CLAUDE_P_TOOLS_FILE"], encoding="utf-8") as f:
        tools = json.load(f)
    out = []
    for t in tools:
        schema = t.get("input_schema") or {"type": "object", "properties": {}}
        if schema.get("type") != "object":
            schema = {"type": "object", "properties": {}}
        out.append({
            "name": t["name"],
            "description": t.get("description") or "",
            "inputSchema": schema,
        })
    return out


def _forward_call(name, arguments):
    body = json.dumps({
        "turn": os.environ.get("CLAUDE_P_TURN", ""),
        "token": os.environ.get("CLAUDE_P_TURN_TOKEN", ""),
        "name": name,
        "arguments": arguments or {},
    }).encode("utf-8")
    req = urllib.request.Request(
        os.environ["CLAUDE_P_BRIDGE_URL"], data=body,
        headers={"Content-Type": "application/json"}, method="POST")
    # Loopback call: never go through HTTP(S)_PROXY.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    # The caller may take a long time to run a tool.
    with opener.open(req, timeout=int(os.environ.get("CLAUDE_P_BRIDGE_TIMEOUT", "2400"))) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _handle_call(req_id, params):
    name = params.get("name", "")
    try:
        result = _forward_call(name, params.get("arguments"))
        if not isinstance(result, dict) or "content" not in result:
            result = {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]}
    except Exception as exc:  # report as a tool error, never crash the server
        _log(f"call {name} failed: {exc}")
        result = {"content": [{"type": "text", "text": f"tool bridge error: {exc}"}], "isError": True}
    _send({"jsonrpc": "2.0", "id": req_id, "result": result})


def main():
    tools = _load_tools()
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except Exception:
            continue
        method = msg.get("method")
        req_id = msg.get("id")
        if req_id is None:  # notification
            continue
        if method == "initialize":
            params = msg.get("params") or {}
            _send({"jsonrpc": "2.0", "id": req_id, "result": {
                "protocolVersion": params.get("protocolVersion") or "2025-06-18",
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "app-bridge", "version": "1.0"},
            }})
        elif method == "tools/list":
            _send({"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}})
        elif method == "tools/call":
            threading.Thread(target=_handle_call, args=(req_id, msg.get("params") or {}), daemon=True).start()
        elif method == "ping":
            _send({"jsonrpc": "2.0", "id": req_id, "result": {}})
        else:
            _send({"jsonrpc": "2.0", "id": req_id,
                   "error": {"code": -32601, "message": f"method not found: {method}"}})


if __name__ == "__main__":
    main()
