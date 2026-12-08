"""Unit tests for the memory side. No network, no claude binary.   pytest -q"""
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault('COMPANION_EMBED_MODEL', '')   # keyword-only in tests

from companion import config, db, chunks, heat, history, search, recall, fact_card, prompt, summarizer, summary_fit  # noqa


@pytest.fixture
def conn(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'EMBED_MODEL', '')
    c = db.connect(str(tmp_path / 't.db'))
    yield c
    c.close()


def fill(conn, n, day='2026-11-20', session=1, start_hour=8):
    for i in range(n):
        role = 'user' if i % 2 == 0 else 'assistant'
        h, m = divmod(i, 60)
        db.add_message(conn, session, role, f'第{i}条 普通聊天', f'{day} {start_hour + h:02d}:{m:02d}:00')


def test_history_is_anchored_and_stamped(conn):
    fill(conn, 10)
    msgs = history.get_history(conn, 1)
    assert msgs[0]['content'].startswith('[11-20 08:00] 第0条')
    conn.execute('UPDATE sessions SET compressed_up_to=4 WHERE id=1')
    msgs2 = history.get_history(conn, 1)
    assert msgs2[0]['content'].startswith('[11-20 08:04] 第4条')     # starts right after the anchor
    db.add_message(conn, 1, 'assistant', 'a')
    db.add_message(conn, 1, 'user', 'b', '2026-11-20 09:00:00')
    assert history.get_history(conn, 1)[0] == msgs2[0]                # prefix unchanged by new turns


def test_chunks_cover_by_interval_and_fill_holes(conn):
    fill(conn, 25)
    assert chunks.build_chunks(conn, size=10, embed=None) == 2       # tail of 5 waits
    assert len(chunks.uncovered_ids(conn)) == 5
    conn.execute('DELETE FROM chunks WHERE id=1')                    # a hole in the middle
    assert chunks.build_chunks(conn, size=10, embed=None) == 1
    assert chunks.build_chunks(conn, size=10, flush=True, embed=None) == 1
    assert chunks.uncovered_ids(conn) == []


def seed_memories(conn):
    db.add_message(conn, 1, 'user', '我在楼下那家叫「小满」的面馆吃了牛肉面', '2026-11-01 12:00:00')
    db.add_message(conn, 1, 'assistant', '小满的牛肉面好吃吗', '2026-11-01 12:01:00')
    for i in range(8):
        db.add_message(conn, 1, 'user' if i % 2 == 0 else 'assistant', f'闲聊{i} 天气不错', '2026-11-01 12:%02d:00' % (i + 2))
    db.add_message(conn, 1, 'user', '今天去医院拿了药，医生说每天一片', '2026-11-05 10:00:00')
    for i in range(9):
        db.add_message(conn, 1, 'user' if i % 2 else 'assistant', f'嗯嗯{i}', '2026-11-05 10:%02d:00' % (i + 1))
    chunks.build_chunks(conn, size=10, embed=None)


def test_keyword_search_finds_exact_names(conn):
    seed_memories(conn)
    hits = search.search(conn, '小满 面馆', embed=None, warm=False, track=False)
    assert hits and '小满' in hits[0]['text']


def test_heat_warms_once_per_day_and_decays(conn):
    seed_memories(conn)
    search.search(conn, '小满', embed=None, warm=True)
    search.search(conn, '小满', embed=None, warm=True)               # same day: no double warm
    h = conn.execute('SELECT heat FROM chunks WHERE id=1').fetchone()[0]
    assert abs(h - (1.0 + heat.WARM_STEP)) < 1e-9
    heat.decay_all(conn)
    assert conn.execute('SELECT heat FROM chunks WHERE id=1').fetchone()[0] < h
    conn.execute('UPDATE chunks SET heat=0.01 WHERE id=2')
    heat.decay_all(conn)
    assert conn.execute('SELECT heat FROM chunks WHERE id=2').fetchone()[0] == heat.HEAT_FLOOR


def test_catalog_tracks_but_does_not_warm(conn):
    seed_memories(conn)
    text = search.catalog(conn, [{'role': 'user', 'content': '还记得 小满 那家面馆吗'}])
    assert '【记忆目录】' in text and '2026-11-01' in text
    assert conn.execute('SELECT heat FROM chunks WHERE id=1').fetchone()[0] == 1.0
    assert conn.execute('SELECT SUM(cnt) FROM daily_hits').fetchone()[0] >= 1


def test_hot_memory_ranks_higher_on_a_tie(conn):
    seed_memories(conn)
    # same text score, different heat
    conn.execute("UPDATE chunks SET chunk_text='共同词 A' WHERE id=1")
    conn.execute("UPDATE chunks SET chunk_text='共同词 B' WHERE id=2")
    conn.execute('UPDATE chunks SET heat=3.0 WHERE id=2')
    hits = search.search(conn, '共同词', embed=None, warm=False, track=False)
    assert [h['id'] for h in hits][:2] == [2, 1]


def test_verbatim_recall_multi_keyword_idf_and_context(conn):
    seed_memories(conn)
    out = recall.verbatim(conn, '医院 药')
    assert out and '医生说每天一片 ◀' in out[0] and '〔原话 · 2026-11-05 10:00〕' in out[0]


def test_recall_skips_what_is_already_in_the_prompt(conn):
    seed_memories(conn)
    # everything is still inside the raw window -> nothing to "recall"
    assert recall.verbatim(conn, '小满', session_id=1) == []
    conn.execute('UPDATE sessions SET compressed_up_to=15 WHERE id=1')
    assert recall.verbatim(conn, '小满', session_id=1)


def test_recall_not_found_says_it_may_have_been_said(conn):
    seed_memories(conn)
    txt = recall.run_recall(conn, {'query': '完全不存在的词'})
    assert '不代表对方没说过' in txt


def test_fact_card_replace_and_close(conn):
    assert '记下了 #1' in fact_card.run_memo(conn, {'action': 'add', 'kind': 'fact', 'topic': '用药', 'content': '每天一片'})
    fact_card.run_memo(conn, {'action': 'add', 'kind': 'fact', 'topic': '用药', 'content': '改成每天两片', 'replaces': 1})
    fact_card.run_memo(conn, {'action': 'add', 'kind': 'promise', 'topic': '作息', 'content': '一点前睡'})
    card = fact_card.render_card(conn)
    assert '改成每天两片' in card and '每天一片 #1' not in card and '一点前睡' in card
    fact_card.run_memo(conn, {'action': 'close', 'id': 3, 'outcome': 'done'})
    assert '一点前睡' not in fact_card.render_card(conn)
    assert fact_card.render_card(conn) == fact_card.render_card(conn)  # deterministic


def test_request_layout(conn):
    seed_memories(conn)
    conn.execute("UPDATE sessions SET summary='【昨天·2026-11-04】去了医院。', compressed_up_to=15 WHERE id=1")
    fact_card.run_memo(conn, {'action': 'add', 'kind': 'fact', 'topic': '用药', 'content': '每天一片'})
    db.add_message(conn, 1, 'user', '还记得小满吗')
    p = prompt.build_request(conn, 1, [recall.RECALL_TOOL_DEF], persona='你是测试AI。')
    assert p['system'][0]['text'] == '你是测试AI。'
    assert '【记事卡】' in p['system'][1]['text'] and '【本窗口早期对话摘要】' in p['system'][1]['text']
    last = p['messages'][-1]['content']
    assert last[0]['text'].startswith('[以下为系统自动注入的实时上下文') and '【记忆目录】' in last[0]['text']
    marks = [b for m in p['messages'] if isinstance(m['content'], list) for b in m['content'] if b.get('cache_control')]
    assert len(marks) == 1 and marks[0] is p['messages'][-2]['content'][-1]


def test_summarizer_layers_dates_and_anchor(conn, monkeypatch):
    import datetime
    now = datetime.datetime(2026, 11, 21, 20, 0)
    monkeypatch.setattr(db, 'now', lambda: now)
    fill(conn, 30, day='2026-11-20')
    fill(conn, 40, day='2026-11-21')
    seen = {}

    def fake_llm(p, *a):
        seen['prompt'] = p
        return '【今天】今天的事。\n【昨天】昨天的事。'
    res = summarizer.compress(1, threshold=40, keep_recent=30, llm=fake_llm, conn=conn)
    assert res.startswith('ok')
    assert '[11-21 08:09]' in seen['prompt'] and '【昨天对话·2026-11-20' in seen['prompt']
    row = conn.execute('SELECT summary, compressed_up_to FROM sessions WHERE id=1').fetchone()
    assert row['summary'].startswith('【今天·2026-11-21】') and row['compressed_up_to'] == 40
    assert summarizer.compress(1, llm=fake_llm, conn=conn) == 'not yet'


def test_summary_fit_trims_oldest_first_and_keeps_today_tail():
    text = '【今天】' + '早。' * 600 + '最新的事。' + '\n【昨天】' + '昨。' * 600 + '\n【最早期】' + '古。' * 300
    out = summary_fit.trim(text, cap=1500)
    assert len(out) <= 1500 and '最新的事。' in out and out.startswith('【今天】')


def test_carry_over_and_drop_days():
    old = '【今天·2026-11-20】A。\n【昨天·2026-11-19】B。\n【中期】C。'
    c = summary_fit.carry_over(old, '2026-11-20 23:00')
    assert '〔2026-11-20 当天〕' in c and '〔2026-11-19 当天〕' in c
    assert 'A。' not in summary_fit.drop_days(c, ['2026-11-20'])


def test_vector_channel_finds_meaning_without_shared_words(conn):
    """Fake embedder: 'food' dimension. The query shares no keyword with the chunk."""
    import numpy as np

    def emb(texts, is_query=False):
        out = []
        for t in texts:
            v = np.array([1.0 if any(w in t for w in ('面', '饭', '饿')) else 0.0, 0.1], dtype=np.float32)
            out.append((v / np.linalg.norm(v)).tobytes())
        return out
    seed_memories(conn)
    conn.execute('DELETE FROM chunks')
    chunks.build_chunks(conn, size=10, embed=emb)
    hits = search.search(conn, '肚子饿了', embed=emb, warm=False, track=False)
    assert hits and '小满' in hits[0]['text'] and hits[0]['vec'] > 0.9 and hits[0]['kw'] == 0
