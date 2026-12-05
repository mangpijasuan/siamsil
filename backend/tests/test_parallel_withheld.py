"""The production bundle leaves out the parallel corpus (its sources are still needs_review).

Covers: packaging strips it, the release contract declares and checks it, and the API still starts and reports
counts when the corpus is absent. Fixtures are synthetic; no real corpus text is used or printed.
"""
from __future__ import annotations

import sqlite3
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))
sys.path.insert(0, str(BACKEND_ROOT / "scripts"))

import package_data  # type: ignore  # noqa: E402
import release_contract as contract  # type: ignore  # noqa: E402
from services.language_engine import LanguageEngine, has_parallel_corpus  # noqa: E402

SENTINEL = "SENTINEL-PARALLEL-TEXT-7f3a"


def make_language_db(path: Path, *, with_corpus: bool) -> None:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE dictionary_entries (id INTEGER PRIMARY KEY, source_word TEXT, "
                "verification_status TEXT)")
    con.execute("INSERT INTO dictionary_entries VALUES (1, 'word', 'unreviewed')")
    if with_corpus:
        con.execute("CREATE TABLE parallel_sentences (id INTEGER PRIMARY KEY, normalized_source_text TEXT, "
                    "normalized_target_text TEXT)")
        con.execute("CREATE VIRTUAL TABLE parallel_fts USING fts5(normalized_source_text, normalized_target_text)")
        con.execute("INSERT INTO parallel_sentences VALUES (1, ?, 'x')", (SENTINEL,))
        con.execute("INSERT INTO parallel_fts (rowid, normalized_source_text, normalized_target_text) VALUES (1, ?, 'x')",
                    (SENTINEL,))
    con.commit()
    con.close()


def tables(path: Path) -> set[str]:
    con = sqlite3.connect(path)
    try:
        return {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    finally:
        con.close()


class PackagingTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.language = self.root / "siamsil_language.sqlite"
        make_language_db(self.language, with_corpus=True)
        bible = self.root / "bible_versions.sqlite"
        sqlite3.connect(bible).execute("CREATE TABLE t (x TEXT)").connection.close()
        self.json_dir = self.root / "json"
        self.json_dir.mkdir()

    def bundle_db(self, bundle: Path) -> Path:
        out = self.root / "extracted"
        out.mkdir(exist_ok=True)
        with tarfile.open(bundle) as archive:
            archive.extract("siamsil_language.sqlite", out, filter="data")
        return out / "siamsil_language.sqlite"

    def test_default_bundle_has_no_parallel_corpus_and_no_text(self) -> None:
        bundle, _ = package_data.package(self.root / "dist", self.language, self.root / "bible_versions.sqlite",
                                         self.json_dir, None)
        db = self.bundle_db(bundle)
        self.assertEqual(tables(db) & {"parallel_sentences", "parallel_fts"}, set())
        self.assertIn("dictionary_entries", tables(db))
        self.assertNotIn(SENTINEL.encode(), db.read_bytes(), "dropped rows must not survive in free pages")

    def test_include_flag_keeps_the_corpus_for_private_builds(self) -> None:
        bundle, _ = package_data.package(self.root / "dev", self.language, self.root / "bible_versions.sqlite",
                                         self.json_dir, None, include_parallel_corpus=True)
        self.assertIn("parallel_sentences", tables(self.bundle_db(bundle)))

    def test_withholding_a_database_without_the_corpus_is_a_no_op(self) -> None:
        plain = self.root / "plain.sqlite"
        make_language_db(plain, with_corpus=False)
        self.assertEqual(package_data.withhold_parallel_corpus(plain), [])

    def test_the_source_database_is_never_modified(self) -> None:
        before = self.language.read_bytes()
        package_data.package(self.root / "dist", self.language, self.root / "bible_versions.sqlite",
                             self.json_dir, None)
        self.assertEqual(self.language.read_bytes(), before)


class ContractTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.absent_removals = self.root / "absent.jsonl"

    def test_withheld_bundle_passes_when_the_database_has_no_corpus(self) -> None:
        db = self.root / "stripped.sqlite"
        make_language_db(db, with_corpus=False)
        manifest = {"derivation": {"parallel_corpus": {"withheld": True, "reason": "needs_review sources"}}}
        self.assertEqual(contract.check_derivation(manifest, self.absent_removals, db), [])

    def test_withheld_claim_is_refused_when_the_corpus_is_present(self) -> None:
        db = self.root / "full.sqlite"
        make_language_db(db, with_corpus=True)
        manifest = {"derivation": {"parallel_corpus": {"withheld": True, "reason": "needs_review sources"}}}
        problems = contract.check_derivation(manifest, self.absent_removals, db)
        self.assertTrue(any("still holds" in problem for problem in problems), problems)

    def test_withheld_claim_needs_a_reason(self) -> None:
        manifest = {"schema_version": 2, "derivation": {"parallel_corpus": {"withheld": True, "reason": "  "}}}
        problems = contract.check_structure(manifest, strict=False)
        self.assertTrue(any("needs a reason" in problem for problem in problems), problems)


class EngineTests(unittest.TestCase):
    def test_counts_and_detection_work_without_the_corpus(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = Path(tmp.name) / "stripped.sqlite"
        make_language_db(db, with_corpus=False)
        engine = LanguageEngine(db)
        self.assertEqual(engine.counts()["parallel_sentences"], 0)
        self.assertEqual(engine.counts()["dictionary_entries"], 1)
        with engine.connect() as con:
            self.assertFalse(has_parallel_corpus(con))


if __name__ == "__main__":
    unittest.main()
