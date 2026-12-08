"""All knobs in one place. Everything can be overridden with environment variables."""
import os

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DB_PATH = os.environ.get('COMPANION_DB', os.path.join(ROOT, 'data', 'companion.db'))
USER_NAME = os.environ.get('COMPANION_USER', '她')          # how prompts refer to the human
AI_NAME = os.environ.get('COMPANION_AI', 'AI')              # how prompts refer to the model
TZ_HOURS = int(os.environ.get('COMPANION_TZ_HOURS', '8'))   # local time = UTC + this
PERSONA_FILE = os.environ.get('COMPANION_PERSONA', os.path.join(ROOT, 'persona.example.md'))

# The claude -p gateway (gateway/server.py)
GATEWAY_URL = os.environ.get('COMPANION_GATEWAY', 'http://127.0.0.1:8787/claude-p/v1/messages')
GATEWAY_KEY_FILE = os.environ.get('COMPANION_GATEWAY_KEY_FILE',
                                  os.path.join(ROOT, 'data', 'claude_p', 'access.key'))
MODEL = os.environ.get('COMPANION_MODEL', 'opus@high')   # opus / sonnet / full id, optional @effort

# History window: messages after the summary anchor, at most this many
WINDOW_MAX = int(os.environ.get('COMPANION_WINDOW_MAX', '120'))
# Summarize when this many new messages piled up after the anchor; keep the newest KEEP_RECENT raw
SUMMARY_EVERY = int(os.environ.get('COMPANION_SUMMARY_EVERY', '40'))
KEEP_RECENT = int(os.environ.get('COMPANION_KEEP_RECENT', '30'))

# Summarizer: any OpenAI-compatible chat/completions endpoint (cheap model is fine)
SUMMARY_API_URL = os.environ.get('SUMMARY_API_URL', 'https://api.deepseek.com/chat/completions')
SUMMARY_API_KEY = os.environ.get('SUMMARY_API_KEY', '')
SUMMARY_MODEL = os.environ.get('SUMMARY_MODEL', 'deepseek-chat')

# Chunks + search
CHUNK_SIZE = int(os.environ.get('COMPANION_CHUNK_SIZE', '10'))     # messages per chunk
# Optional embedding model (pip install sentence-transformers). Empty = keyword (BM25) only.
EMBED_MODEL = os.environ.get('COMPANION_EMBED_MODEL', 'BAAI/bge-small-zh-v1.5')
EMBED_QUERY_PREFIX = os.environ.get('COMPANION_EMBED_QUERY_PREFIX', '为这个句子生成表示以用于检索相关段落：')
SYNONYMS_FILE = os.environ.get('COMPANION_SYNONYMS', os.path.join(ROOT, 'data', 'synonyms.json'))
