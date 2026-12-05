#!/usr/bin/env python3
"""Time the Owner Review Center read queries on a synthetic dictionary of full size (design section 19.3).

Writes only synthetic rows (source id `bench_rc2`, ids ZE-8xxxxxx / ZS-8xxxxxx, text `bench ...`) and removes them
afterwards. It refuses to run unless SIAMSIL_ENVIRONMENT is test or development and the database name ends in _test or
_bench, so it can never touch a real dictionary. It prints measured timings only; no target is assumed.

  python scripts/benchmark_owner_review.py --entries 150000 --senses-per-entry 3
"""

from __future__ import annotations

import argparse
import statistics
import sys
import time
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))

from sqlalchemy import text  # noqa: E402

from database import get_database_engine  # noqa: E402
from owner_review.queries import OwnerQueries  # noqa: E402
from settings import get_settings  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

SOURCE = "bench_rc2"


def timed(label: str, function, repeats: int = 5) -> None:
    samples = []
    for _ in range(repeats):
        started = time.perf_counter()
        function()
        samples.append((time.perf_counter() - started) * 1000)
    print(f"{label:<44} median {statistics.median(samples):9.1f} ms   max {max(samples):9.1f} ms   (n={repeats})")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--entries", type=int, default=150_000)
    parser.add_argument("--senses-per-entry", type=int, default=3)
    parser.add_argument("--keep", action="store_true", help="leave the synthetic rows in place")
    args = parser.parse_args()

    settings = get_settings()
    engine = get_database_engine()
    name = (engine.url.database or "") if engine is not None else ""
    if engine is None or settings.environment not in ("test", "development") or not name.endswith(("_test", "_bench")):
        print("refused: needs SIAMSIL_ENVIRONMENT=test or development and a database whose name ends in _test or _bench")
        return 2
    with engine.begin() as connection:
        if connection.scalar(text("SELECT count(*) FROM dictionary_sources WHERE id = :s"), {"s": SOURCE}):
            print("refused: synthetic rows from an earlier run are still present")
            return 2
        if connection.scalar(text("SELECT count(*) FROM dictionary_entries")):
            print("refused: the dictionary already holds rows; use an empty database")
            return 2

    entries, per = args.entries, args.senses_per_entry
    started = time.perf_counter()
    with engine.begin() as c:
        c.execute(text("INSERT INTO dictionary_sources (id, title, file_name, sha256, rights_key, rights, records) "
                       "VALUES (:s, 'synthetic', 'bench', :h, 'bench', '{}'::jsonb, :n)"),
                  {"s": SOURCE, "h": "0" * 64, "n": entries * per})
        c.execute(text("INSERT INTO dictionary_entries (id, headword, match_key, part_of_speech, pos_key, entry_type) "
                       "SELECT 'ZE-' || (8000000 + g), 'bench head ' || g, 'bench head ' || g, 'n.', 'n.', 'word' "
                       "FROM generate_series(1, :n) g"), {"n": entries})
        c.execute(text("INSERT INTO dictionary_senses (id, entry_id, source_id, source_record_id, sense_number, definition_en, "
                       "explanation_ctd, usage_tier, raw) "
                       "SELECT 'ZS-' || (8000000 + (e - 1) * :per + s), 'ZE-' || (8000000 + e), :src, 'r' || e || '-' || s, s, "
                       "'bench definition ' || e || ' sense ' || s, 'bench zomi ' || e, 'B', '{}'::jsonb "
                       "FROM generate_series(1, :n) e, generate_series(1, :per) s"),
                  {"n": entries, "per": per, "src": SOURCE})
        c.execute(text("INSERT INTO dictionary_equivalents (sense_id, language, kind, position, text) "
                       "SELECT id, 'ctd', 'equivalent', 1, 'bench zomi equivalent ' || id FROM dictionary_senses"))
    with engine.begin() as c:
        c.execute(text("ANALYZE dictionary_entries, dictionary_senses, dictionary_equivalents"))
    print(f"seeded {entries} entries and {entries * per} senses in {time.perf_counter() - started:.1f} s\n")

    try:
        with Session(engine) as session:
            queries = OwnerQueries(session)
            timed("summary (counts)", queries.summary, 3)
            timed("list, first page of 50", lambda: queries.page({}, None, None, 50))
            timed("list, page 50 000 deep (keyset)", lambda: queries.page({}, None, f"ZS-{8000000 + 150_000}", 50))
            timed("list, filter status=draft", lambda: queries.page({"status": "draft"}, None, None, 50))
            timed("search, rare substring (1 hit)", lambda: queries.page({}, f"head {entries // 2}", None, 50))
            timed("search, common substring 'bench'", lambda: queries.page({}, "bench", None, 50))
            timed("search, Zomi equivalent substring", lambda: queries.page({}, "zomi equivalent ZS-80001", None, 50))
            timed("search, no match", lambda: queries.page({}, "no such text anywhere", None, 50))
            timed("sense detail", lambda: queries.sense("ZS-8000001"))
            timed("sense history", lambda: queries.history("ZS-8000001"))
    finally:
        if not args.keep:
            with engine.begin() as c:
                c.execute(text("DELETE FROM dictionary_equivalents WHERE sense_id IN "
                               "(SELECT id FROM dictionary_senses WHERE source_id = :s)"), {"s": SOURCE})
                c.execute(text("DELETE FROM dictionary_senses WHERE source_id = :s"), {"s": SOURCE})
                c.execute(text("DELETE FROM dictionary_entries WHERE id LIKE 'ZE-8%'"))
                c.execute(text("DELETE FROM dictionary_sources WHERE id = :s"), {"s": SOURCE})
            print("\nsynthetic rows removed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
