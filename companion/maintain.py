"""Background upkeep, run from cron:

    */10 * * * *  cd /path/to/repo && python -m companion.maintain chunks
    10 4 * * *    cd /path/to/repo && python -m companion.maintain daily

chunks : turn new messages into chunks (+ embeddings if a model is installed,
         + one-line titles if SUMMARY_API_KEY is set and --titles is given)
daily  : settle yesterday's catalog hits into heat, then decay every memory a little
"""
import argparse

from . import chunks
from . import db as _db
from . import heat
from . import summarizer


def title(text):
    return summarizer.call_llm('用一句话（不超过40字）概括下面这段对话的具体内容，写出人名、事物和数字，'
                               '不要"聊了""讨论了"这种空话，直接输出这句话：\n\n' + text, max_tokens=200, timeout=30)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('job', choices=['chunks', 'daily'])
    ap.add_argument('--titles', action='store_true', help='write a one-line title per chunk with the summarizer')
    ap.add_argument('--flush', action='store_true', help='also chunk an unfinished tail')
    a = ap.parse_args()
    conn = _db.connect()
    try:
        if a.job == 'chunks':
            n = chunks.build_chunks(conn, flush=a.flush, summarize=title if a.titles else None)
            print(f'chunks written: {n}')
        else:
            s = heat.settle_daily_hits(conn)
            d = heat.decay_all(conn)
            print(f'settled {s} memories, decayed {d}')
    finally:
        conn.close()


if __name__ == '__main__':
    main()
