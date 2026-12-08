#!/usr/bin/env python3
"""Run the claude -p gateway.

    python gateway/server.py            # listens on 127.0.0.1:8787

Then point any Anthropic Messages API client at
    base url = http://127.0.0.1:8787/claude-p/v1
    api key  = contents of data/claude_p/access.key   (created on first start)
"""
import os
import sys

import uvicorn
from fastapi import FastAPI

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import claude_p  # noqa: E402

app = FastAPI(title='claude-p gateway')
claude_p.register(app)

if __name__ == '__main__':
    port = int(os.environ.get('CLAUDE_P_PORT', '8787'))
    # Loopback only. Never expose this to the internet: it spends YOUR subscription.
    uvicorn.run(app, host='127.0.0.1', port=port, log_level='warning')
