#!/usr/bin/env python3
"""Build the Siamsil language database from the originals in siamsil-data.

Reads, directly from the private siamsil-data repository (beside this one, or $SIAMSIL_DATA_REPO),
each file checked against data/source_files.json:
  dictionary/sources/translation-master-v1.0.1/50K-...-Review-v1.0.xlsx  (the live dictionary;
      --dictionary standard builds from dictionary/Zomi_Standard_Dictionary_AI_Cleaned.xlsx instead)
  parallel/zomi_english_sentences.part-*.csv.gz (joined; the original CSV's checksum is confirmed)

With --raw FOLDER it reads the older layout instead, unpinned:
  FOLDER/dictionary/Zomi_Standard_Dictionary_AI_Cleaned.xlsx
  FOLDER/parallel/zomi_english_sentences.csv

Optionally reads human evaluation sets (--eval) so matching pairs are held out.

Writes (never touches raw files):
  data/processed/language/siamsil_language.sqlite
  data/processed/language/quality_report.json
  data/processed/language/manifest.json
  data/evaluation/translation/sample.jsonl
  data/evaluation/dictionary/sample.jsonl
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import hashlib
import json
import math
import re
import sqlite3
import sys
import unicodedata
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

import corpus_reviews
import corpus_revisions
import corpus_rules
from data_repo import DataRepo, ParallelParts, SourceError, default_data_repo
from data_repo import fingerprint as repo_fingerprint

SCRIPT_VERSION = "1.4.0"
DATASET_VERSION = "v2"

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUT_DB = ROOT / "data" / "processed" / "language" / "siamsil_language.sqlite"
DEFAULT_REPORT = ROOT / "data" / "processed" / "language" / "quality_report.json"
DEFAULT_MANIFEST = ROOT / "data" / "processed" / "language" / "manifest.json"
REMOVALS_NAME = "parallel-removals.jsonl"  # written beside the database; backend/scripts/release_contract.py
DEFAULT_VERSIONS = ROOT / "data" / "versions"
DEFAULT_REVIEWS = ROOT / "data" / "reviews" / "corpus-reviews.jsonl"
DEFAULT_REVISIONS = ROOT / "data" / "reviews" / "corpus-revisions.jsonl"
EVAL_TRANSLATION = ROOT / "data" / "evaluation" / "translation" / "sample.jsonl"
EVAL_DICTIONARY = ROOT / "data" / "evaluation" / "dictionary" / "sample.jsonl"

HTML_RE = re.compile(r"<(script|style|iframe|object|embed|link|meta)\b|</?[a-z][^>]{0,80}>", re.I)
REPEAT_RE = re.compile(r"(.)\1{8,}")
CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
NON_WORD_RE = re.compile(r"[^\w\s'-]+", re.UNICODE)
WS_RE = re.compile(r"\s+")
WORD_RE = re.compile(r"[^\W_]+", re.UNICODE)
DIGITS_RE = re.compile(r"\d+")

RATIO_MIN_CHARS = 20
RATIO_OUTLIER_FRACTION = 0.005  # flag this share of pairs at each end of the length-ratio range
TARGET_REUSE_MIN_FAMILIES = 3
EVAL_HOLDOUT_SPLIT = "eval_holdout"

ENGLISH_FUNCTION_WORDS = {
    "the", "a", "an", "is", "are", "was", "were", "be", "to", "of", "and", "in",
    "that", "it", "for", "on", "with", "as", "this", "by", "from", "or", "at",
}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def normalize_text(value: str | None) -> str:
    if not value:
        return ""
    text = unicodedata.normalize("NFC", str(value))
    text = text.replace("\ufeff", "")
    text = WS_RE.sub(" ", text).strip()
    return text


def normalize_word(value: str | None) -> str:
    text = normalize_text(value).lower()
    text = NON_WORD_RE.sub(" ", text)
    return WS_RE.sub(" ", text).strip()


def pair_key(english: str, zomi: str) -> str:
    return hashlib.sha1(f"{normalize_word(english)}\t{normalize_word(zomi)}".encode("utf-8")).hexdigest()


def english_family_key(english: str) -> str:
    return hashlib.sha1(normalize_word(english).encode("utf-8")).hexdigest()


def dataset_split_for(english: str) -> str:
    """Hash split on normalized English to reduce sentence-family leakage."""
    return split_for_key(hashlib.sha1(normalize_word(english).encode("utf-8")).hexdigest())


def split_for_key(digest: str) -> str:
    bucket = int(digest[:8], 16) % 100
    if bucket < 90:
        return "train"
    if bucket < 95:
        return "validation"
    return "test"


def quality_flags(source: str, target: str) -> list[str]:
    flags: list[str] = []
    if not source or not target:
        flags.append("empty")
        return flags
    if source == target:
        flags.append("identical")
    if CONTROL_RE.search(source) or CONTROL_RE.search(target):
        flags.append("invalid_unicode")
    if HTML_RE.search(source) or HTML_RE.search(target):
        flags.append("html_or_script")
    if REPEAT_RE.search(source) or REPEAT_RE.search(target):
        flags.append("suspicious_repeat")
    src_words = source.split()
    tgt_words = target.split()
    if len(src_words) <= 1 and len(tgt_words) <= 1:
        flags.append("extremely_short")
    if len(source) > 600 or len(target) > 600 or len(src_words) > 80 or len(tgt_words) > 80:
        flags.append("extremely_long")
    tgt_tokens = [t.lower() for t in NON_WORD_RE.sub(" ", target).split() if t]
    if tgt_tokens:
        function_ratio = sum(1 for t in tgt_tokens if t in ENGLISH_FUNCTION_WORDS) / len(tgt_tokens)
        if function_ratio >= 0.45 and target.isascii():
            flags.append("possible_language_mismatch")
    return flags


def name_tokens(english_sentences, min_count: int = 5, min_share: float = 0.9) -> set[str]:
    """Learn proper names from the English side itself.

    A word counts as a name when, away from the start of a sentence, it is
    capitalized at least min_count times and in at least min_share of its uses.
    Returns lowercase forms.
    """
    capitalized: Counter[str] = Counter()
    lowercase: Counter[str] = Counter()
    for sentence in english_sentences:
        for token in WORD_RE.findall(sentence)[1:]:
            if len(token) < 2 or not token.isalpha():
                continue
            if token[0].isupper():
                capitalized[token.lower()] += 1
            elif token.islower():
                lowercase[token] += 1
    return {
        word
        for word, count in capitalized.items()
        if count >= min_count and count >= min_share * (count + lowercase[word])
    }


def template_key(english: str, names: set[str]) -> str:
    """Hash of the English with names and numbers masked.

    "Tom is 30." and "Mary is 25." share a key, so template variants land in
    the same split instead of leaking across train and test.
    """
    tokens = []
    for token in WORD_RE.findall(normalize_text(english)):
        lower = token.lower()
        if lower in names:
            tokens.append("<name>")
        elif DIGITS_RE.fullmatch(token):
            tokens.append("<num>")
        else:
            tokens.append(lower)
    return hashlib.sha1(" ".join(tokens).encode("utf-8")).hexdigest()


def eval_match_keys(eval_items: list[dict], names: set[str]) -> tuple[set[str], set[str]]:
    """Keys that identify evaluation items: English template keys and normalized Zomi."""
    from eval_set import item_texts

    english_keys: set[str] = set()
    zomi_keys: set[str] = set()
    for item in eval_items:
        english, zomi = item_texts(item)
        english_keys.update(template_key(text, names) for text in english if normalize_word(text))
        zomi_keys.update(key for key in (normalize_word(text) for text in zomi) if key)
    return english_keys, zomi_keys


def number_mismatch(source: str, target: str) -> bool:
    return sorted(DIGITS_RE.findall(source)) != sorted(DIGITS_RE.findall(target))


def length_log_ratio(source: str, target: str) -> float | None:
    """log(target chars / source chars), or None when either side is too short to judge."""
    if len(source) < RATIO_MIN_CHARS or len(target) < RATIO_MIN_CHARS:
        return None
    return math.log(len(target) / len(source))


def percentile(sorted_values: list[float], fraction: float) -> float:
    index = min(len(sorted_values) - 1, max(0, round(fraction * (len(sorted_values) - 1))))
    return sorted_values[index]


def quality_score(flags: list[str]) -> float:
    penalties = {
        "empty": 1.0,
        "identical": 0.7,
        "invalid_unicode": 0.6,
        "html_or_script": 0.6,
        "suspicious_repeat": 0.5,
        "possible_language_mismatch": 0.35,
        "extremely_long": 0.2,
        "extremely_short": 0.15,
        "target_reused": 0.4,
        "number_mismatch": 0.3,
        "length_ratio_outlier": 0.25,
    }
    score = 1.0
    for flag in flags:
        score -= penalties.get(flag, 0.1)
    return round(max(0.0, score), 3)


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    con = sqlite3.connect(path)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=OFF")
    con.execute("PRAGMA temp_store=MEMORY")
    con.execute("PRAGMA cache_size=-200000")
    return con


def create_schema(con: sqlite3.Connection) -> None:
    con.executescript(
        """
        CREATE TABLE dataset_versions (
            id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            version TEXT NOT NULL,
            created_at TEXT NOT NULL,
            script_version TEXT NOT NULL,
            source_files TEXT NOT NULL
        );

        CREATE TABLE dictionary_entries (
            id INTEGER PRIMARY KEY,
            source_word TEXT NOT NULL,
            normalized_word TEXT NOT NULL,
            language TEXT NOT NULL DEFAULT 'en',
            dialect TEXT,
            part_of_speech TEXT,
            part_of_speech_full TEXT,
            definition TEXT,
            pronunciation TEXT,
            usage_notes TEXT,
            source TEXT,
            source_reference TEXT,
            confidence REAL,
            verification_status TEXT NOT NULL,
            flagged INTEGER NOT NULL DEFAULT 0,
            suggested_correction TEXT,
            letter TEXT,
            version TEXT NOT NULL,
            created_at TEXT NOT NULL,
            zomi TEXT,
            definition_en TEXT,
            burmese TEXT,
            domain TEXT,
            usage_tier TEXT
        );

        CREATE INDEX idx_dict_normalized ON dictionary_entries(normalized_word);
        CREATE INDEX idx_dict_letter ON dictionary_entries(letter);
        CREATE INDEX idx_dict_status ON dictionary_entries(verification_status);

        CREATE VIRTUAL TABLE dictionary_fts USING fts5(
            source_word,
            definition,
            part_of_speech,
            tokenize = 'unicode61 remove_diacritics 2'
        );

        CREATE TABLE parallel_sentences (
            id INTEGER PRIMARY KEY,
            raw_source_text TEXT NOT NULL,
            raw_target_text TEXT NOT NULL,
            normalized_source_text TEXT NOT NULL,
            normalized_target_text TEXT NOT NULL,
            source_language TEXT NOT NULL DEFAULT 'en',
            target_language TEXT NOT NULL DEFAULT 'ctd',
            source TEXT,
            source_reference TEXT,
            model TEXT,
            quality_flags TEXT,
            quality_score REAL,
            verified INTEGER NOT NULL DEFAULT 0,
            dataset_split TEXT NOT NULL,
            pair_hash TEXT NOT NULL,
            family_hash TEXT NOT NULL,
            template_hash TEXT,
            version TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE INDEX idx_parallel_split ON parallel_sentences(dataset_split);
        CREATE INDEX idx_parallel_hash ON parallel_sentences(pair_hash);
        CREATE INDEX idx_parallel_family ON parallel_sentences(family_hash);
        CREATE INDEX idx_parallel_template ON parallel_sentences(template_hash);
        CREATE INDEX idx_parallel_score ON parallel_sentences(quality_score);

        CREATE VIRTUAL TABLE parallel_fts USING fts5(
            normalized_source_text,
            normalized_target_text,
            tokenize = 'unicode61 remove_diacritics 2'
        );
        """
    )


def ingest_master_dictionary(con: sqlite3.Connection, path: Path, created_at: str) -> dict:
    try:
        import openpyxl
    except ImportError:
        sys.exit("openpyxl is required. Run: python3 -m pip install -r ml_pipeline/requirements.txt")

    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    if "Master Data" not in wb.sheetnames:
        sys.exit(f"Expected sheet 'Master Data' in {path}")
    ws = wb["Master Data"]

    stats: Counter[str] = Counter()
    rows_out: list[tuple] = []
    fts_out: list[tuple] = []
    next_id = 1

    for i, row in enumerate(ws.iter_rows(values_only=True)):
        if i == 0:
            continue
        stats["source_rows"] += 1
        source_id, letter, headword, pos, pos_full, definition, flagged, suggestion = (list(row) + [None] * 8)[:8]
        word = normalize_text(headword)
        if not word:
            stats["empty_headword"] += 1
            continue
        flagged_yes = str(flagged or "").strip().lower() in {"yes", "y", "true", "1"}
        definition_text = normalize_text(definition)
        status = "needs_review" if flagged_yes else "unreviewed"
        if flagged_yes:
            stats["flagged"] += 1
        if not definition_text:
            stats["empty_definition"] += 1
        rows_out.append(
            (
                next_id,
                word,
                normalize_word(word),
                "en",
                None,
                normalize_text(pos),
                normalize_text(pos_full),
                definition_text,
                None,
                None,
                "Zomi Standard Dictionary",
                f"master_id:{source_id}",
                0.4 if flagged_yes else 0.7,
                status,
                1 if flagged_yes else 0,
                normalize_text(suggestion),
                (str(letter).strip().upper()[:1] if letter else word[:1].upper()),
                DATASET_VERSION,
                created_at,
            )
        )
        fts_out.append((word, definition_text or "", normalize_text(pos) or ""))
        next_id += 1

    wb.close()
    con.executemany(
        """
        INSERT INTO dictionary_entries (
            id, source_word, normalized_word, language, dialect, part_of_speech,
            part_of_speech_full, definition, pronunciation, usage_notes, source,
            source_reference, confidence, verification_status, flagged,
            suggested_correction, letter, version, created_at
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        rows_out,
    )
    con.executemany(
        "INSERT INTO dictionary_fts (source_word, definition, part_of_speech) VALUES (?,?,?)",
        fts_out,
    )
    stats["ingested"] = len(rows_out)
    stats["next_id"] = next_id
    con.commit()
    return dict(stats)


TRANSLATION_MASTER = "English–Zomi–Burmese Translation Master"


def ingest_translation_master(con: sqlite3.Connection, path: Path, created_at: str,
                              revisions: dict[str, dict] | None = None) -> dict:
    """The 50K Translation Master as the live dictionary: one row per sense, text as written.

    `definition` holds the Zomi equivalents (the searchable Zomi side, as for the Zomi Standard
    Dictionary), `zomi` the same text for display, `definition_en` the simple English definition.
    Burmese is kept but marked reference-only in the source. Every row is unreviewed, except a sense
    with an approved correction (dictionary_reviews.py, revisions): a reviewer wrote it and a lead
    editor approved it, so it shows the corrected Zomi as verified. A correction applies only while
    the source still holds the text that was corrected.
    """
    import dictionary_reviews

    revisions = revisions or {}
    from dictionary_sources import read_master_workbook

    read = read_master_workbook(path)
    stats: Counter[str] = Counter({"source_rows": len(read.records) + sum(read.skipped.values())})
    rows_out: list[tuple] = []
    fts_out: list[tuple] = []
    for next_id, record in enumerate(read.records, start=1):
        zomi = " ; ".join(text for language, _, text in record.equivalents if language == "ctd") or None
        burmese = " ; ".join(text for language, _, text in record.equivalents if language == "my") or None
        status = "unreviewed"
        revision = revisions.get(record.record_id)
        if revision:
            before = revision["before"].partition(" | ")[0]
            after = revision["after"].partition(" | ")[0].strip()
            if zomi and dictionary_reviews.same_text(zomi, before):
                zomi, status = after, "verified"
                stats["revisions_applied"] += 1
            else:
                stats["revisions_skipped_changed_source"] += 1
        if not zomi:
            stats["empty_definition"] += 1
        stats["with_open_issues"] += bool(record.issues)
        word = normalize_text(record.headword)
        rows_out.append((
            next_id, word, normalize_word(word), "en", None, record.part_of_speech, None, zomi, None, None,
            TRANSLATION_MASTER, record.record_id, 0.6, status, 0, None, word[:1].upper(), DATASET_VERSION,
            created_at, zomi, record.definition_en, burmese, record.domain, record.usage_tier,
        ))
        fts_out.append((word, zomi or "", record.part_of_speech or ""))
    stats["empty_headword"] = read.skipped.get("no_id_or_headword", 0)
    con.executemany(
        """
        INSERT INTO dictionary_entries (
            id, source_word, normalized_word, language, dialect, part_of_speech,
            part_of_speech_full, definition, pronunciation, usage_notes, source,
            source_reference, confidence, verification_status, flagged,
            suggested_correction, letter, version, created_at,
            zomi, definition_en, burmese, domain, usage_tier
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        rows_out,
    )
    con.executemany("INSERT INTO dictionary_fts (source_word, definition, part_of_speech) VALUES (?,?,?)", fts_out)
    con.commit()
    stats["ingested"] = len(rows_out)
    return dict(stats)


SZSD_V4_SOURCE = "Siamsil Zomi Standard Dictionary (SZSD v4)"


def ingest_szsd_v4(
    con: sqlite3.Connection,
    path: Path,
    created_at: str,
    *,
    rights_sources: dict[str, dict],
    approvals_path: Path | None = None,
) -> dict:
    """Ingest only the senses from SZSD 75K v4 that pass BOTH display rights and owner_sole approval.

    Unapproved senses and senses whose underlying Source File layer is not cleared for `display` in
    `data/rights.json` are excluded before anything is written to `dictionary_entries` or `dictionary_fts`.
    """
    import szsd_release

    report = szsd_release.evaluate_workbook(path, rights_sources=rights_sources, approvals_path=approvals_path)
    if report.approval_errors:
        raise ValueError("SZSD owner approval errors:\n  - " + "\n  - ".join(report.approval_errors))

    rows_out: list[tuple] = []
    fts_out: list[tuple] = []
    for next_id, record in enumerate(report.eligible_records, start=1):
        zomi = szsd_release.zomi_of(record) or None
        burmese = " ; ".join(text for language, _, text in record.equivalents if language == "my") or None
        word = normalize_text(record.headword)
        rows_out.append((
            next_id, word, normalize_word(word), "en", None, record.part_of_speech, None, zomi, None, None,
            SZSD_V4_SOURCE, record.record_id, 1.0, "verified", 0, None, word[:1].upper(), DATASET_VERSION,
            created_at, zomi, record.definition_en, burmese, None, None,
        ))
        fts_out.append((word, zomi or "", record.part_of_speech or ""))

    if rows_out:
        con.executemany(
            """
            INSERT INTO dictionary_entries (
                id, source_word, normalized_word, language, dialect, part_of_speech,
                part_of_speech_full, definition, pronunciation, usage_notes, source,
                source_reference, confidence, verification_status, flagged,
                suggested_correction, letter, version, created_at,
                zomi, definition_en, burmese, domain, usage_tier
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            rows_out,
        )
        con.executemany("INSERT INTO dictionary_fts (source_word, definition, part_of_speech) VALUES (?,?,?)", fts_out)
    con.commit()
    return {
        "source_rows": report.total_senses,
        "source_headwords": report.total_headwords,
        "ingested": len(rows_out),
        "eligible_headwords": report.eligible_headwords,
        "excluded_counts": report.excluded_counts,
        "workbook_sha256": report.workbook_sha256,
    }


OWNER_HEADWORDS = "Siamsil owner's Zomi headwords"
REFERENCE_MASTER_ID = "translation_master_50k"


def apply_applied_dictionary(con: sqlite3.Connection, applied_db: Path, created_at: str) -> dict:
    """The owner's applied decisions (changesets.py build, docs/CHANGESETS.md) on the live 50K dictionary.

    The applied copy is built from the Translation Master's JSON, the live dictionary from its review workbook,
    and their ids differ, so a change is matched by content: the headword, and the exact text the change expects
    to find. It applies only where exactly one live row matches; anything else is counted, never guessed.

      standardize_zomi  the sense's Zomi, rewritten by the owner's adopted Standard Form
      set_definition    the sense's English definition, the owner's own words
      mark_inflected    a usage note: an inflected form of its base word
      merge_entries     nothing to do: the live dictionary already lists senses one per row
      annotate_sense    not shown: a model's suggestion accepted as it stands stays out of the dictionary
    New Zomi headwords the owner accepted with a meaning they wrote are added as rows of their own, marked
    verified (the owner's decision is final, docs/GOVERNANCE.md), unless they came from an outside provider.
    """
    import dictionary_reviews

    src = sqlite3.connect(f"file:{applied_db}?mode=ro", uri=True)
    counts: Counter[str] = Counter()

    def alternatives(text: str | None) -> list[str]:
        # The live dictionary joins alternatives as "a ; b", the reference copy keeps them as written ("a; b").
        return [" ".join(part.split()) for part in (text or "").split(";") if part.strip()]

    def headword_of(sense_or_entry: str) -> str | None:
        row = src.execute(
            "SELECT e.headword FROM entries e LEFT JOIN senses s ON s.entry_id = e.id "
            "WHERE (s.id = ? OR e.id = ?) AND e.source_id = ? LIMIT 1",
            (sense_or_entry, sense_or_entry, REFERENCE_MASTER_ID)).fetchone()
        return row[0] if row else None

    def live_rows(headword: str) -> list[tuple]:
        return con.execute(
            "SELECT id, zomi, definition_en, usage_notes FROM dictionary_entries WHERE normalized_word = ? AND source = ?",
            (normalize_word(normalize_text(headword)), TRANSLATION_MASTER)).fetchall()

    try:
        changes = src.execute("SELECT op, target, before, after FROM applied_changes ORDER BY rowid").fetchall()
        for op, target, before, after in changes:
            if op in ("merge_entries", "annotate_sense", "add_zomi_headword"):
                counts[{"merge_entries": "merged_already_one_row_per_sense", "annotate_sense": "annotations_not_shown",
                        "add_zomi_headword": "zomi_headwords_seen"}[op]] += 1
                continue
            first = target.split(",")[0]
            headword = headword_of(first)
            if headword is None:
                counts["not_in_the_live_dictionary"] += 1  # for example an Essential 3000 sense
                continue
            rows = live_rows(headword)
            if op == "standardize_zomi":
                matches = [r for r in rows if r[1] and alternatives(r[1]) == alternatives(before)]
                if len(matches) != 1:
                    counts["skipped_no_single_match"] += 1
                    continue
                written = " ; ".join(alternatives(after))
                con.execute("UPDATE dictionary_entries SET zomi = ?, definition = ? WHERE id = ?",
                            (written, written, matches[0][0]))
                counts["zomi_standardized"] += 1
            elif op == "set_definition":
                matches = [r for r in rows if dictionary_reviews.same_text(r[2] or "", before or "")]
                if len(matches) != 1:
                    counts["skipped_no_single_match"] += 1
                    continue
                con.execute("UPDATE dictionary_entries SET definition_en = ? WHERE id = ?", (after, matches[0][0]))
                counts["definitions_set"] += 1
            elif op == "mark_inflected":
                note = (after or "").replace("inflected form", "Inflected form", 1)
                touched = 0
                for row_id, _, _, notes in rows:
                    if note and note not in (notes or ""):
                        con.execute("UPDATE dictionary_entries SET usage_notes = ? WHERE id = ?",
                                    ("; ".join(filter(None, [notes, note])), row_id))
                        touched += 1
                counts["inflected_forms_noted"] += touched
                if not touched:
                    counts["skipped_no_single_match"] += 1
        next_id = (con.execute("SELECT COALESCE(MAX(id), 0) FROM dictionary_entries").fetchone()[0] or 0) + 1
        headwords = src.execute(
            "SELECT zomi, meaning_en, provider_derived FROM zomi_headwords ORDER BY rowid").fetchall()
        for zomi, meaning, provider_derived in headwords:
            if provider_derived:
                counts["zomi_headwords_from_provider_not_shown"] += 1
                continue
            if not (meaning or "").strip():
                counts["zomi_headwords_waiting_for_a_meaning"] += 1
                continue
            word = normalize_text(meaning)
            con.execute(
                """
                INSERT INTO dictionary_entries (
                    id, source_word, normalized_word, language, source, source_reference, confidence,
                    verification_status, flagged, letter, version, created_at, zomi, definition, definition_en
                ) VALUES (?, ?, ?, 'en', ?, ?, 1.0, 'verified', 0, ?, ?, ?, ?, ?, ?)
                """,
                (next_id, word, normalize_word(word), OWNER_HEADWORDS, zomi, word[:1].upper(), DATASET_VERSION,
                 created_at, zomi, zomi, word))
            next_id += 1
            counts["zomi_headwords_added"] += 1
    finally:
        src.close()
    # Search follows the changed text.
    con.execute("DELETE FROM dictionary_fts")
    con.execute("INSERT INTO dictionary_fts (rowid, source_word, definition, part_of_speech) "
                "SELECT id, source_word, COALESCE(definition, ''), COALESCE(part_of_speech, '') FROM dictionary_entries")
    con.commit()
    return dict(counts)


def ingest_parallel(con: sqlite3.Connection, path: Path | ParallelParts, created_at: str) -> dict:
    """Ingest the corpus from a CSV file, or from siamsil-data's parts (ParallelParts)."""
    if isinstance(path, Path) and not path.exists():
        sys.exit(f"Parallel corpus not found: {path}")

    csv.field_size_limit(min(sys.maxsize, 8_000_000))
    stats: Counter[str] = Counter()
    seen_hashes: set[str] = set()
    batch_rows: list[tuple] = []
    batch_fts: list[tuple] = []
    next_id = 1
    split_counts: Counter[str] = Counter()
    flag_counts: Counter[str] = Counter()
    model_counts: Counter[str] = Counter()
    # One record per row left out, so the difference between source rows and kept pairs can be reproduced, not
    # just counted (docs/DATA_RELEASES.md). source_row is the 1-based data row in the stream read (header excluded).
    removals: list[dict] = []

    insert_sql = """
        INSERT INTO parallel_sentences (
            id, raw_source_text, raw_target_text, normalized_source_text,
            normalized_target_text, source_language, target_language, source,
            source_reference, model, quality_flags, quality_score, verified,
            dataset_split, pair_hash, family_hash, version, created_at
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
    """

    def flush() -> None:
        if not batch_rows:
            return
        con.executemany(insert_sql, batch_rows)
        con.executemany(
            "INSERT INTO parallel_fts (normalized_source_text, normalized_target_text) VALUES (?,?)",
            batch_fts,
        )
        batch_rows.clear()
        batch_fts.clear()

    source = (
        path.open(encoding="utf-8", errors="replace", newline="")
        if isinstance(path, Path)
        else contextlib.nullcontext(path.lines())
    )
    with source as handle:
        reader = csv.DictReader(handle)
        expected = {"en", "zomi"}
        if not reader.fieldnames or not expected.issubset(set(reader.fieldnames)):
            sys.exit(f"Unexpected CSV columns: {reader.fieldnames}")

        for row in reader:
            stats["source_rows"] += 1
            raw_en = str(row.get("en") or "")
            raw_zomi = str(row.get("zomi") or "")
            en = normalize_text(raw_en)
            zomi = normalize_text(raw_zomi)
            if not en or not zomi:
                stats["empty"] += 1
                removals.append({"source_row": stats["source_rows"], "reason": "empty_side"})
                continue
            digest = pair_key(en, zomi)
            if digest in seen_hashes:
                stats["duplicates"] += 1
                removals.append({"source_row": stats["source_rows"], "reason": "duplicate_pair", "pair_hash": digest})
                continue
            seen_hashes.add(digest)

            flags = quality_flags(en, zomi)
            score = quality_score(flags)
            for flag in flags:
                flag_counts[flag] += 1
            if flags:
                stats["flagged_rows"] += 1
            else:
                stats["clean_rows"] += 1

            split = dataset_split_for(en)
            split_counts[split] += 1
            model = normalize_text(row.get("model"))
            if model:
                model_counts[model] += 1
            worker = normalize_text(row.get("worker"))

            batch_rows.append(
                (
                    next_id,
                    raw_en,
                    raw_zomi,
                    en,
                    zomi,
                    "en",
                    "ctd",
                    "OPUS/Tatoeba + Gemini machine translation",
                    worker,
                    model,
                    json.dumps(flags, ensure_ascii=False),
                    score,
                    0,
                    split,
                    digest,
                    english_family_key(en),
                    DATASET_VERSION,
                    created_at,
                )
            )
            batch_fts.append((en, zomi))
            next_id += 1

            if len(batch_rows) >= 10_000:
                flush()
                con.commit()
                if stats["source_rows"] % 100_000 == 0:
                    print(f"  parallel rows scanned: {stats['source_rows']:,}", flush=True)

    flush()
    con.commit()
    stats["ingested"] = next_id - 1
    return {
        "counts": dict(stats),
        "splits": dict(split_counts),
        "flags": dict(flag_counts),
        "models": dict(model_counts),
        "removals": removals,
    }


def source_state(root: Path) -> dict | None:
    """The siamsil-data commit this build read and whether its working tree was clean, or None if it is not a git
    checkout. Stored in the database's dataset_versions row, so the commit travels with the bundle's data."""
    import subprocess

    def git(*args: str) -> str | None:
        done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=False)
        return done.stdout.strip() if done.returncode == 0 else None

    commit = git("rev-parse", "HEAD")
    status = git("status", "--porcelain")
    if not commit or status is None:
        return None
    return {"commit": commit, "working_tree_clean": status == ""}


def write_removals(removals: list[dict], path: Path) -> dict:
    """Write the per-row removal record (JSONL, in source order) and describe it for the manifests.

    Rows are identified by position and pair hash, never by text. The file belongs next to release.json in the
    private bucket (backend/scripts/release_contract.py checks it against the kept pairs).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        for record in removals:
            handle.write(json.dumps(record, sort_keys=True) + "\n")
    return {"file": path.name, "sha256": file_fingerprint(path)["sha256"], "records": len(removals)}


def apply_corpus_checks(con: sqlite3.Connection, eval_items: list[dict] | None = None, batch: int = 10_000) -> dict:
    """Second pass over ingested pairs: checks that need the whole corpus.

    - masks learned names and numbers to group template variants, and assigns
      the split by template family
    - flags numbers that differ between sides, length-ratio outliers relative
      to this corpus, and Zomi text reused for unrelated English sentences
    - moves pairs matching a human evaluation item to the eval_holdout split
    """
    def column(sql: str):
        return (row[0] for row in con.execute(sql))

    names = name_tokens(column("SELECT normalized_source_text FROM parallel_sentences"))

    ratios = sorted(
        ratio
        for ratio in (
            length_log_ratio(en, zomi)
            for en, zomi in con.execute(
                "SELECT normalized_source_text, normalized_target_text FROM parallel_sentences"
            )
        )
        if ratio is not None
    )
    bounds = (
        (percentile(ratios, RATIO_OUTLIER_FRACTION), percentile(ratios, 1 - RATIO_OUTLIER_FRACTION))
        if ratios
        else None
    )

    reused_targets = set(
        column(
            f"""
            SELECT normalized_target_text FROM parallel_sentences
            GROUP BY normalized_target_text
            HAVING COUNT(DISTINCT family_hash) >= {TARGET_REUSE_MIN_FAMILIES}
            """
        )
    )

    eval_english, eval_zomi = eval_match_keys(eval_items or [], names)

    splits: Counter[str] = Counter()
    flag_counts: Counter[str] = Counter()
    flagged = 0
    last_id = 0
    while True:
        rows = con.execute(
            """
            SELECT id, normalized_source_text, normalized_target_text, quality_flags
            FROM parallel_sentences WHERE id > ? ORDER BY id LIMIT ?
            """,
            (last_id, batch),
        ).fetchall()
        if not rows:
            break
        updates = []
        for row_id, en, zomi, flags_json in rows:
            flags = json.loads(flags_json or "[]")
            extra = []
            if zomi in reused_targets:
                extra.append("target_reused")
            if number_mismatch(en, zomi):
                extra.append("number_mismatch")
            ratio = length_log_ratio(en, zomi)
            if bounds and ratio is not None and not bounds[0] <= ratio <= bounds[1]:
                extra.append("length_ratio_outlier")
            flags += [flag for flag in extra if flag not in flags]

            key = template_key(en, names)
            if key in eval_english or normalize_word(zomi) in eval_zomi:
                split = EVAL_HOLDOUT_SPLIT
            else:
                split = split_for_key(key)

            splits[split] += 1
            flag_counts.update(flags)
            flagged += bool(flags)
            updates.append((json.dumps(flags, ensure_ascii=False), quality_score(flags), key, split, row_id))
        con.executemany(
            """
            UPDATE parallel_sentences
            SET quality_flags = ?, quality_score = ?, template_hash = ?, dataset_split = ?
            WHERE id = ?
            """,
            updates,
        )
        con.commit()
        last_id = rows[-1][0]

    total = sum(splits.values())
    return {
        "splits": dict(splits),
        "flags": dict(flag_counts),
        "clean": total - flagged,
        "flagged": flagged,
        "template_families": con.execute(
            "SELECT COUNT(DISTINCT template_hash) FROM parallel_sentences"
        ).fetchone()[0],
        "largest_template_family": con.execute(
            "SELECT COALESCE(MAX(n), 0) FROM (SELECT COUNT(*) AS n FROM parallel_sentences GROUP BY template_hash)"
        ).fetchone()[0],
        "names_learned": len(names),
        "length_log_ratio_bounds": [round(b, 4) for b in bounds] if bounds else None,
        "eval_items_checked": len(eval_items or []),
    }


def file_fingerprint(path: Path) -> dict:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return {"path": display_path(path), "bytes": path.stat().st_size, "sha256": digest.hexdigest()}


def display_path(path: Path) -> str:
    """Repository-relative path, or the file name when the file lives outside the repository."""
    try:
        return str(path.resolve().relative_to(ROOT))
    except ValueError:
        return path.name


def apply_reviews(con: sqlite3.Connection, decisions: dict) -> dict:
    """Apply saved human review decisions (corpus_reviews.decide) to the corpus.

    HUMAN_APPROVED (reviewed, then approved by a separate lead editor): verified = 1
    and quality score 1, because people's judgement outranks the automatic checks
    (their flags stay, for the record). REJECTED: flagged reviewer_rejected with
    quality score 0, so the app and the dataset export leave it out.
    READY_FOR_APPROVAL and NEEDS_CORRECTION: unchanged and unverified. Decisions
    whose pair is no longer in the corpus are counted, never applied elsewhere.
    """
    counts: Counter[str] = Counter()
    for pair_hash, decision in decisions.items():
        row = con.execute(
            "SELECT id, quality_flags FROM parallel_sentences WHERE pair_hash = ?", (pair_hash,)
        ).fetchone()
        if row is None:
            counts["not_in_corpus"] += 1
            continue
        row_id, flags_json = row
        if decision.status == corpus_reviews.HUMAN_APPROVED:
            con.execute("UPDATE parallel_sentences SET verified = 1, quality_score = 1 WHERE id = ?", (row_id,))
        elif decision.status == corpus_reviews.REJECTED:
            flags = json.loads(flags_json or "[]")
            if "reviewer_rejected" not in flags:
                flags.append("reviewer_rejected")
            con.execute(
                "UPDATE parallel_sentences SET verified = 0, quality_flags = ?, quality_score = 0 WHERE id = ?",
                (json.dumps(flags, ensure_ascii=False), row_id),
            )
        counts[decision.status] += 1
    con.commit()
    return {status: counts.get(status, 0) for status in (*corpus_reviews.STATUSES, "not_in_corpus")}


def apply_revisions(con: sqlite3.Connection, revisions: dict[str, dict]) -> dict[str, int]:
    """Apply approved corrections of corpus Zomi (corpus_revisions.py), after the review decisions.

    A correction is a lead editor's approval of a fix a reviewer wrote, so the pair becomes verified with
    quality score 1, like a human-approved pair; its quality flags are recomputed for the new text and
    `human_corrected` is added. It applies only while the pair still holds the Zomi that was corrected, and never
    to a pair a reviewer rejected. The pair keeps its hash (so the saved reviews still find it) and its original
    Zomi stays in `raw_target_text`. Search is updated with the new text.
    """
    counts: Counter[str] = Counter()
    for pair_hash, revision in revisions.items():
        row = con.execute(
            "SELECT id, normalized_source_text, normalized_target_text, quality_flags FROM parallel_sentences "
            "WHERE pair_hash = ?", (pair_hash,),
        ).fetchone()
        if row is None:
            counts["not_in_corpus"] += 1
            continue
        row_id, english, current, flags_json = row
        old_flags = json.loads(flags_json or "[]")
        after = normalize_text(revision["after"])
        if "reviewer_rejected" in old_flags:
            counts["skipped_rejected"] += 1
        elif corpus_revisions.same_text(current, after):
            counts["already_applied"] += 1
        elif not corpus_revisions.same_text(current, revision["before"]):
            counts["skipped_changed_text"] += 1
        else:
            flags = [*quality_flags(english, after), "human_corrected"]
            con.execute(
                "UPDATE parallel_sentences SET normalized_target_text = ?, quality_flags = ?, quality_score = 1, "
                "verified = 1 WHERE id = ?",
                (after, json.dumps(flags, ensure_ascii=False), row_id),
            )
            con.execute("UPDATE parallel_fts SET normalized_target_text = ? WHERE rowid = ?", (after, row_id))
            counts["applied"] += 1
    con.commit()
    return {name: counts.get(name, 0) for name in
            ("applied", "already_applied", "skipped_changed_text", "skipped_rejected", "not_in_corpus")}


def apply_rules(con: sqlite3.Connection, rules: dict[str, str]) -> dict[str, int]:
    """Apply the owner's approved word rules (corpus_rules.py), after the reviews and the hand corrections.

    A rule is not a review of the sentence: the pair stays unverified, keeps its quality score and gets the flag
    `owner_rule_applied`. Pairs a person corrected (verified) or a reviewer rejected are left alone. The original
    Zomi stays in `raw_target_text`. Search is updated with the new text.
    """
    compiled = corpus_rules.compile_rules(rules)
    counts: Counter[str] = Counter()
    rows = con.execute(
        "SELECT id, normalized_target_text, quality_flags FROM parallel_sentences WHERE verified = 0").fetchall()
    for row_id, current, flags_json in rows:
        after, hit = corpus_rules.apply_to_text(current or "", compiled)
        if not hit:
            continue
        flags = json.loads(flags_json or "[]")
        if "reviewer_rejected" in flags:
            counts["skipped_rejected"] += 1
            continue
        if corpus_rules.FLAG not in flags:
            flags.append(corpus_rules.FLAG)
        con.execute("UPDATE parallel_sentences SET normalized_target_text = ?, quality_flags = ? WHERE id = ?",
                    (after, json.dumps(flags, ensure_ascii=False), row_id))
        con.execute("UPDATE parallel_fts SET normalized_target_text = ? WHERE rowid = ?", (after, row_id))
        counts["pairs_changed"] += 1
    con.commit()
    return {"pairs_changed": counts["pairs_changed"], "skipped_rejected": counts["skipped_rejected"]}


def release_manifest(
    database: Path,
    source_files: dict[str, Path | dict],
    eval_files: list[Path],
    counts: dict,
    created_at: str,
    derivation: dict | None = None,
) -> dict:
    """Describe a language release precisely enough to verify or reproduce it.

    Evaluation sets are recorded by hash only; their content stays hidden.
    """
    manifest = {
        "name": "siamsil-language",
        "version": DATASET_VERSION,
        "created_at": created_at,
        "script_version": SCRIPT_VERSION,
        "database": file_fingerprint(database),
        "counts": counts,
        "source_files": {
            key: value if isinstance(value, dict) else file_fingerprint(value) for key, value in source_files.items()
        },
        "evaluation_sets": [
            {"file": path.name, "sha256": file_fingerprint(path)["sha256"]} for path in eval_files
        ],
    }
    if derivation is not None:
        manifest["derivation"] = derivation
    return manifest


def release_counts(dictionary_entries: int, parallel_sentences: int, review_records: list[dict]) -> dict:
    # The decisions file is append-only, so the review count names exactly which records the release
    # used: the first N, which the Review Center stores at positions 0..N-1 (import_reviews.py).
    # 0 is written too, so a release without reviews says so.
    return {
        "dictionary_entries": dictionary_entries,
        "parallel_sentences": parallel_sentences,
        "corpus_review_records": len(review_records),
    }


def write_release_manifest(manifest: dict, current: Path, versions_dir: Path) -> Path:
    """Write the current manifest and an immutable copy named by version and database hash."""
    text = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
    current.parent.mkdir(parents=True, exist_ok=True)
    current.write_text(text, encoding="utf-8")
    versions_dir.mkdir(parents=True, exist_ok=True)
    versioned = versions_dir / f"siamsil-language-{manifest['version']}-{manifest['database']['sha256'][:12]}.json"
    versioned.write_text(text, encoding="utf-8")
    return versioned


DEFAULT_EVAL_DIR = ROOT / "data" / "evaluation" / "human"


def default_eval_paths(folder: Path = DEFAULT_EVAL_DIR) -> list[Path]:
    """Every evaluation file kept in the private evaluation folder: finished and draft sets
    (*.jsonl) and English source lists not yet translated (*.sources.csv). Used whenever
    --eval is not given, so forgetting the flag cannot let test sentences into training."""
    if not folder.is_dir():
        return []
    return sorted([*folder.glob("*.jsonl"), *folder.glob("*.sources.csv")])


def load_eval_items(paths: list[Path]) -> list[dict]:
    from eval_set import load_items, read_sources

    items: list[dict] = []
    for path in paths:
        if not path.exists():
            sys.exit(f"Evaluation set not found: {path}")
        loaded, errors = read_sources(path) if path.suffix == ".csv" else load_items(path)
        if errors:
            sys.exit(f"Evaluation set {path} is not valid JSONL: {errors[0]}")
        items.extend(loaded)
    return items


def export_evaluation_samples(con: sqlite3.Connection) -> None:
    EVAL_TRANSLATION.parent.mkdir(parents=True, exist_ok=True)
    EVAL_DICTIONARY.parent.mkdir(parents=True, exist_ok=True)

    translation_rows = con.execute(
        """
        SELECT id, normalized_source_text, normalized_target_text, dataset_split,
               quality_score, quality_flags, model, source_reference
        FROM parallel_sentences
        WHERE dataset_split = 'test' AND quality_score >= 0.8
        ORDER BY id
        LIMIT 400
        """
    ).fetchall()
    with EVAL_TRANSLATION.open("w", encoding="utf-8") as handle:
        for row in translation_rows:
            handle.write(
                json.dumps(
                    {
                        "id": row[0],
                        "english": row[1],
                        "zomi": row[2],
                        "split": row[3],
                        "quality_score": row[4],
                        "quality_flags": json.loads(row[5] or "[]"),
                        "model": row[6],
                        "source_reference": row[7],
                        "verified": False,
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )

    dictionary_rows = con.execute(
        """
        SELECT id, source_word, part_of_speech, definition, verification_status, source, flagged
        FROM dictionary_entries
        WHERE definition IS NOT NULL AND definition != ''
        ORDER BY id
        LIMIT 200
        """
    ).fetchall()
    with EVAL_DICTIONARY.open("w", encoding="utf-8") as handle:
        for row in dictionary_rows:
            handle.write(
                json.dumps(
                    {
                        "id": row[0],
                        "headword": row[1],
                        "part_of_speech": row[2],
                        "definition": row[3],
                        "verification_status": row[4],
                        "source": row[5],
                        "flagged": bool(row[6]),
                    },
                    ensure_ascii=False,
                )
                + "\n"
            )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--data-repo",
        type=Path,
        default=None,
        help="siamsil-data clone to read originals from (default: $SIAMSIL_DATA_REPO, else ../siamsil-data)",
    )
    parser.add_argument(
        "--dictionary",
        choices=("50k", "standard", "szsd75k"),
        default="50k",
        help="which dictionary the app shows: 50K Translation Master (default), Zomi Standard Dictionary, "
        "or the rights- and approval-gated SZSD 75K v4 successor (szsd75k)",
    )
    parser.add_argument(
        "--szsd-workbook",
        type=Path,
        default=None,
        help="path to the private SZSD 75K v4 workbook (used with --dictionary szsd75k)",
    )
    parser.add_argument(
        "--szsd-approvals",
        type=Path,
        default=None,
        help="JSONL file of owner_sole approval records pinned to the SZSD workbook SHA-256",
    )
    parser.add_argument(
        "--rights",
        type=Path,
        default=ROOT / "data" / "rights.json",
        help="rights register (data/rights.json) enforced for --dictionary szsd75k",
    )
    parser.add_argument(
        "--raw",
        type=Path,
        default=None,
        help="read the older unpinned layout from this folder instead of siamsil-data (e.g. data/raw)",
    )
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT_DB)
    parser.add_argument("--limit-parallel", type=int, default=0, help="Optional cap for tests")
    parser.add_argument(
        "--eval",
        type=Path,
        action="append",
        default=[],
        help="Human evaluation set (JSONL) or English sources list (.sources.csv); matching corpus pairs go "
        "to the eval_holdout split. Repeatable. Default: every such file in data/evaluation/human/.",
    )
    parser.add_argument(
        "--reviews",
        type=Path,
        help=f"Saved corpus review decisions (review_sample.py record). Must exist when given; "
        f"without it, {display_path(DEFAULT_REVIEWS)} is applied if present",
    )
    parser.add_argument(
        "--revisions",
        type=Path,
        help=f"Approved corrections of corpus Zomi (review_sample.py revise). Must exist when given; "
        f"without it, {display_path(DEFAULT_REVISIONS)} is applied if present",
    )
    parser.add_argument(
        "--rules",
        type=Path,
        help="Owner-approved word rules (corpus_rules.py). Must exist when given; without it, "
        "reviews/corpus-rules.jsonl in siamsil-data is applied if present",
    )
    parser.add_argument(
        "--dictionary-revisions",
        type=Path,
        help="Approved dictionary corrections (dictionary_review.py revise). Must exist when given; without it, "
        "reviews/dictionary-revisions.jsonl in siamsil-data is applied if present",
    )
    parser.add_argument(
        "--applied-dictionary",
        type=Path,
        help="The applied copy from changesets.py build (docs/CHANGESETS.md): the owner's applied decisions are "
        "shown in the live 50K dictionary, matched by content. Only with --dictionary 50k",
    )
    parser.add_argument(
        "--min-reviewers",
        type=int,
        default=1,
        help="Reviewers who must rate a corpus pair acceptable before a lead editor can approve it",
    )
    args = parser.parse_args()
    if args.reviews is None:
        args.reviews = DEFAULT_REVIEWS
    elif not args.reviews.exists():
        # A mistyped path must not quietly build a database with every reviewer decision dropped.
        sys.exit(f"Reviews file not found: {args.reviews}")
    try:
        review_records = corpus_reviews.load(args.reviews) if args.reviews.exists() else []
    except ValueError as error:
        sys.exit(f"Saved reviews are not usable, nothing was built: {error}")
    if args.revisions is None:
        args.revisions = DEFAULT_REVISIONS
    elif not args.revisions.exists():
        sys.exit(f"Revisions file not found: {args.revisions}")
    try:
        revision_records = corpus_revisions.load(args.revisions)
    except ValueError as error:
        sys.exit(f"Saved corrections are not usable, nothing was built: {error}")

    if args.rules is not None and not args.rules.exists():
        sys.exit(f"Rules file not found: {args.rules}")
    rules_path = args.rules
    if rules_path is None:
        candidate = (args.data_repo or default_data_repo()) / "reviews" / "corpus-rules.jsonl"
        rules_path = candidate if args.raw is None and candidate.exists() else None
    try:
        rule_records = corpus_rules.load(rules_path) if rules_path else []
    except ValueError as error:
        sys.exit(f"Word rules are not usable, nothing was built: {error}")

    if not args.eval:
        args.eval = default_eval_paths()
    eval_items = load_eval_items(args.eval)
    print(f"Keeping {len(eval_items):,} evaluation items out of training ({len(args.eval)} files)")

    repo: DataRepo | None = None
    dictionary_key = "dictionary_master"
    if args.raw is not None:
        args.dictionary = "standard"
        dictionary_xlsx = args.raw / "dictionary" / "Zomi_Standard_Dictionary_AI_Cleaned.xlsx"
        parallel: Path | ParallelParts = args.raw / "parallel" / "zomi_english_sentences.csv"
        print(f"Reading the older layout in {args.raw} (unpinned)")
    else:
        try:
            repo = DataRepo(args.data_repo or default_data_repo())
            print(f"Checking originals in {repo.root}…")
            dictionary_key = "dictionary_50k" if args.dictionary == "50k" else "dictionary_master"
            if args.dictionary == "szsd75k":
                dictionary_xlsx = args.szsd_workbook or (
                    repo.root / "dictionary" / "szsd" / "master" / "Siamsil_SZSD_Master_Dictionary_75K_Zomi_Clean-v4.xlsx"
                )
            else:
                dictionary_xlsx = repo.verified(dictionary_key)
            parallel = repo.parallel()
        except SourceError as error:
            sys.exit(f"Nothing was built: {error}")

    if not dictionary_xlsx.exists():
        sys.exit(f"Dictionary workbook not found: {dictionary_xlsx}")

    created_at = utc_now()
    print("Building Siamsil language database…")
    con = connect(args.out)
    create_schema(con)

    if args.dictionary == "50k":
        revisions_path = args.dictionary_revisions
        if revisions_path is not None and not revisions_path.exists():
            sys.exit(f"Dictionary revisions file not found: {revisions_path}")
        if revisions_path is None and repo is not None:
            revisions_path = repo.root / "reviews" / "dictionary-revisions.jsonl"
        revisions: dict[str, dict] = {}
        if revisions_path is not None and revisions_path.exists():
            import dictionary_reviews

            try:
                revisions = dictionary_reviews.latest_revisions(dictionary_reviews.load(revisions_path))
            except ValueError as error:
                sys.exit(f"Dictionary revisions are not usable, nothing was built: {error}")
            print(f"Applying {len(revisions):,} approved dictionary corrections from {revisions_path}…")
        print("Ingesting the 50K Translation Master…")
        dict_stats = ingest_translation_master(con, dictionary_xlsx, created_at, revisions)
        if revisions:
            print(f"  corrections applied: {dict_stats.get('revisions_applied', 0):,}; skipped because the source "
                  f"changed: {dict_stats.get('revisions_skipped_changed_source', 0):,}")
    elif args.dictionary == "szsd75k":
        if args.szsd_approvals is not None and not args.szsd_approvals.exists():
            sys.exit(f"SZSD approvals file not found: {args.szsd_approvals}")
        rights_sources = json.loads(args.rights.read_text(encoding="utf-8"))["sources"]
        print("Ingesting rights- and approval-gated SZSD 75K v4 dictionary…")
        try:
            dict_stats = ingest_szsd_v4(
                con,
                dictionary_xlsx,
                created_at,
                rights_sources=rights_sources,
                approvals_path=args.szsd_approvals,
            )
        except ValueError as error:
            sys.exit(f"Nothing was built: {error}")
        print(f"  eligible senses: {dict_stats.get('ingested', 0):,} / {dict_stats.get('source_rows', 0):,} "
              f"({dict_stats.get('eligible_headwords', 0):,} headwords); excluded: {dict_stats.get('excluded_counts')}")
    else:
        print("Ingesting the Zomi Standard Dictionary…")
        dict_stats = ingest_master_dictionary(con, dictionary_xlsx, created_at)
    print(f"  master entries: {dict_stats.get('ingested', 0):,}")
    applied_stats: dict = {}
    if args.applied_dictionary is not None:
        if args.dictionary != "50k":
            sys.exit("--applied-dictionary applies to the 50K Translation Master only (--dictionary 50k)")
        if not args.applied_dictionary.exists():
            sys.exit(f"Applied dictionary not found: {args.applied_dictionary}")
        print(f"Applying the owner's applied dictionary changes from {display_path(args.applied_dictionary)}…")
        applied_stats = apply_applied_dictionary(con, args.applied_dictionary, created_at)
        print("  " + "  ".join(f"{name}: {count:,}" for name, count in sorted(applied_stats.items())))

    print("Ingesting parallel corpus (this can take a few minutes)…")
    parallel_stats = ingest_parallel(con, parallel, created_at)
    parallel_record: Path | dict = parallel
    if isinstance(parallel, ParallelParts):
        try:
            parallel_record = parallel.finish()
        except SourceError as error:
            sys.exit(f"Not released: {error}")
    print(f"  unique pairs kept: {parallel_stats['counts'].get('ingested', 0):,}")
    removals_record = write_removals(parallel_stats["removals"], args.out.with_name(REMOVALS_NAME))
    print(f"  rows removed: {removals_record['records']:,} (record: {removals_record['file']})")

    print("Running whole-corpus checks (template families, alignment, evaluation holdout)…")
    checks = apply_corpus_checks(con, eval_items)
    print(f"  template families: {checks['template_families']:,}")
    print(f"  evaluation holdout pairs: {checks['splits'].get(EVAL_HOLDOUT_SPLIT, 0):,}")

    review_counts = {status: 0 for status in (*corpus_reviews.STATUSES, "not_in_corpus")}
    if review_records:
        print(f"Applying {len(review_records):,} saved review ratings from {display_path(args.reviews)}…")
        review_counts = apply_reviews(con, corpus_reviews.decide(review_records, args.min_reviewers))
        print("  " + "  ".join(f"{status}: {count:,}" for status, count in review_counts.items()))
    if revision_records:
        print(f"Applying approved corrections from {display_path(args.revisions)}…")
        revision_counts = apply_revisions(con, corpus_revisions.latest_revisions(revision_records))
        print("  " + "  ".join(f"{name}: {count:,}" for name, count in revision_counts.items()))
    rules = corpus_rules.active_rules(rule_records)
    if rules:
        print(f"Applying {len(rules):,} owner word rules from {rules_path.name}…")
        rule_counts = apply_rules(con, rules)
        print("  " + "  ".join(f"{name}: {count:,}" for name, count in rule_counts.items()))
    verified_pairs = con.execute("SELECT COUNT(*) FROM parallel_sentences WHERE verified = 1").fetchone()[0]

    dictionary_record: Path | dict = (
        repo_fingerprint(repo.root, dictionary_xlsx, repo.sources[dictionary_key]["sha256"]) if repo else dictionary_xlsx
    )
    source_files = {
        "dictionary_master": dictionary_record["path"] if isinstance(dictionary_record, dict) else display_path(dictionary_record),
        "parallel_csv": parallel_record["path"] if isinstance(parallel_record, dict) else display_path(parallel_record),
    }
    if args.applied_dictionary is not None:
        source_files["applied_dictionary"] = display_path(args.applied_dictionary)
    state = source_state(repo.root) if repo is not None else None
    if state is not None:
        source_files["siamsil_data_source"] = state
    con.execute(
        """
        INSERT INTO dataset_versions (name, version, created_at, script_version, source_files)
        VALUES (?, ?, ?, ?, ?)
        """,
        ("siamsil-language", DATASET_VERSION, created_at, SCRIPT_VERSION, json.dumps(source_files)),
    )

    dict_total = con.execute("SELECT COUNT(*) FROM dictionary_entries").fetchone()[0]
    parallel_total = con.execute("SELECT COUNT(*) FROM parallel_sentences").fetchone()[0]
    flagged_dict = con.execute("SELECT COUNT(*) FROM dictionary_entries WHERE flagged = 1").fetchone()[0]
    verified_dict = con.execute(
        "SELECT COUNT(*) FROM dictionary_entries WHERE verification_status = 'verified'"
    ).fetchone()[0]

    report = {
        "generated_at": created_at,
        "script_version": SCRIPT_VERSION,
        "dataset_version": DATASET_VERSION,
        "dictionary": {
            "source_rows": dict_stats.get("source_rows"),
            "ingested": dict_total,
            "flagged_for_review": flagged_dict,
            "verified": verified_dict,
            "empty_headword": dict_stats.get("empty_headword", 0),
            "empty_definition": dict_stats.get("empty_definition", 0),
            "approved_corrections": dict_stats.get("revisions_applied", 0),
            "corrections_skipped_changed_source": dict_stats.get("revisions_skipped_changed_source", 0),
            "owner_applied_changes": applied_stats,
            "source": TRANSLATION_MASTER if args.dictionary == "50k" else "Zomi Standard Dictionary",
            "note": "Sole dictionary source shown in the app; every entry unreviewed except approved corrections "
            "(reviewed and approved, by two people or by the owner alone), which are verified, and the owner's own "
            "Zomi headwords (owner_applied_changes, docs/CHANGESETS.md).",
        },
        "parallel": {
            "source_rows": parallel_stats["counts"].get("source_rows"),
            "unique_pairs_kept": parallel_total,
            "duplicates_dropped": parallel_stats["counts"].get("duplicates", 0),
            "empty_dropped": parallel_stats["counts"].get("empty", 0),
            "removals": removals_record,
            "clean": checks["clean"],
            "needs_review": checks["flagged"],
            "verified": verified_pairs,
            "human_review": {**review_counts, "min_reviewers": args.min_reviewers, "ratings": len(review_records)},
            "splits": checks["splits"],
            "split_key": "template family (English with learned names and numbers masked)",
            "template_families": checks["template_families"],
            "largest_template_family": checks["largest_template_family"],
            "names_learned": checks["names_learned"],
            "length_log_ratio_bounds": checks["length_log_ratio_bounds"],
            "evaluation_items_checked": checks["eval_items_checked"],
            "quality_flags": checks["flags"],
            "models": parallel_stats["models"],
            "note": "Zomi side is machine-translated. Only pairs counted as verified were accepted by human reviewers.",
        },
    }

    DEFAULT_REPORT.parent.mkdir(parents=True, exist_ok=True)
    DEFAULT_REPORT.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("Exporting evaluation samples…")
    export_evaluation_samples(con)
    con.commit()
    try:
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.OperationalError:
        pass
    con.close()

    print("Hashing inputs and database for the release manifest…")
    manifest = release_manifest(
        database=args.out,
        source_files={
            "dictionary_master": dictionary_record,
            "parallel_csv": parallel_record,
            **({"corpus_reviews": args.reviews} if review_records else {}),
            **({"corpus_revisions": args.revisions} if revision_records else {}),
            **({"corpus_rules": rules_path} if rule_records else {}),
            **({"applied_dictionary": args.applied_dictionary} if args.applied_dictionary is not None else {}),
        },
        eval_files=args.eval,
        counts=release_counts(dict_total, parallel_total, review_records),
        created_at=created_at,
        derivation={"parallel_removals": removals_record},
    )
    version_file = write_release_manifest(manifest, DEFAULT_MANIFEST, DEFAULT_VERSIONS)

    print(f"Wrote {args.out}")
    print(f"Wrote {version_file}")
    print(f"Wrote {DEFAULT_REPORT}")
    print(
        "Dataset quality report\n"
        f"  Dictionary entries: {dict_total:,}\n"
        f"  Flagged dictionary rows: {flagged_dict:,}\n"
        f"  Parallel source rows: {report['parallel']['source_rows']:,}\n"
        f"  Unique pairs kept: {parallel_total:,}\n"
        f"  Duplicates dropped: {report['parallel']['duplicates_dropped']:,}\n"
        f"  Verified parallel pairs: {verified_pairs:,}\n"
    )


if __name__ == "__main__":
    main()
