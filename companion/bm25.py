"""Keyword search (BM25) over chunk text, with an inverted index.

Why keywords next to vectors: embeddings find "about the same thing", but they miss
exact names, numbers, nicknames and rare words ("那家店叫什么来着"). BM25 catches those.

Tokenizer: ASCII words + CJK bigrams, plus jieba words of 3+ chars when jieba is installed.
Plain jieba alone misses names glued to their neighbours ("叫小满" is one token, so a search
for "小满" finds nothing); bigrams never miss, jieba's long words add precision.
"""
import json
import math
import os
import re
from array import array

from . import config

try:
    import jieba  # type: ignore
    jieba.setLogLevel(60)
except Exception:  # pragma: no cover - optional
    jieba = None

_WORD = re.compile(r'[A-Za-z0-9_]+|[一-鿿]+')


def tokenize(text):
    text = (text or '').lower()
    out = []
    for m in _WORD.finditer(text):
        w = m.group()
        if w.isascii():
            out.append(w)
        elif len(w) == 1:
            out.append(w)
        else:
            out.extend(w[i:i + 2] for i in range(len(w) - 1))
            if jieba is not None and len(w) > 2:
                out.extend(t for t in jieba.cut(w) if len(t) > 2)
    return out


# Function words: matching these says nothing about which memory is meant.
STOP = set('的了是在我你她他它们吗呢吧啊呀哦嗯和与也就都很还又被把给让着过么这那有没不')


def query_tokens(query):
    return [t for t in tokenize(query) if t not in STOP]


_SYN = None


def expand_synonyms(tokens):
    """Query-side synonyms: data/synonyms.json = [["老公","宝宝"], ["猫","猫猫","咪"]] ..."""
    global _SYN
    if _SYN is None:
        try:
            with open(config.SYNONYMS_FILE, encoding='utf-8') as f:
                _SYN = json.load(f)
        except Exception:
            _SYN = []
    out, seen = list(tokens), set(tokens)
    for group in _SYN:
        if seen & set(group):
            out += [w for w in group if w not in seen]
    return out


class BM25:
    """Postings are built once (token -> doc indexes + term freqs); a query only touches
    the docs that contain its tokens. ~16k chunks score in milliseconds."""

    def __init__(self, docs, k1=1.5, b=0.75):
        self.k1, self.b = k1, b
        toks = [tokenize(d) for d in docs]
        self.N = len(docs)
        self.doc_len = [len(t) for t in toks]
        self.avgdl = sum(self.doc_len) / max(self.N, 1)
        df, postings = {}, {}
        for i, tokens in enumerate(toks):
            tf = {}
            for t in tokens:
                tf[t] = tf.get(t, 0) + 1
            for t, n in tf.items():
                df[t] = df.get(t, 0) + 1
                pl = postings.get(t)
                if pl is None:
                    pl = postings[t] = (array('i'), array('i'))
                pl[0].append(i)
                pl[1].append(n)
        self.idf = {t: math.log((self.N - f + 0.5) / (f + 0.5) + 1) for t, f in df.items()}
        self.postings = postings

    def score(self, query):
        scores = [0.0] * self.N
        k1, b, avgdl = self.k1, self.b, self.avgdl or 1
        for qt in expand_synonyms(query_tokens(query)):
            pl = self.postings.get(qt)
            if not pl:
                continue
            idf = self.idf[qt]
            for i, tf in zip(*pl):
                dl = self.doc_len[i]
                scores[i] += idf * (tf * (k1 + 1)) / (tf + k1 * (1 - b + b * dl / avgdl))
        return scores


_CACHE = {'key': None, 'index': None}


def index_for(rows):
    """Cached per row set. Rebuilding (tokenizing every chunk) on each query was 99% of
    search time; hashing the texts to check the cache is cheap (~10 ms for 16k chunks)."""
    key = hash(tuple((r['id'], r['chunk_text']) for r in rows))
    if _CACHE['key'] != key:
        _CACHE['index'] = BM25([r['chunk_text'] for r in rows])
        _CACHE['key'] = key
    return _CACHE['index']
