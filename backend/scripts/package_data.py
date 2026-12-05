"""Package the language and Bible databases into one bundle for hosting (docs/DEPLOY.md).

Usage: python3 backend/scripts/package_data.py [output_dir]
Prints the SHA-256 to set as SIAMSIL_DATA_BUNDLE_SHA256.

The bundle unpacks into the API's data volume (/data) as:
  siamsil_language.sqlite   dictionary, corpus and search indexes (build_language_db.py)
  bible_versions.sqlite     the Bible versions cleared for display (import_usx_bibles.py)
  json/                     the reviewed phrase lists, when present in backend/data, and rights.json (the rights
                            register the API's rights checker reads: backend/services/rights.py)
By default the parallel corpus (parallel_sentences and its full-text index) is REMOVED from the language database
before packaging: its sources are machine-translated and still `needs_review` for display and commercial use
(data/rights.json: parallel_corpus_english_tatoeba, parallel_corpus_zomi_gemini). The release manifest then declares
derivation.parallel_corpus as withheld (backend/scripts/release_manifest.py --withhold-parallel-corpus). Pass
--include-parallel-corpus only for a private development bundle that is never uploaded to a deployment.
Other `needs_review` sources (e.g. the translation master dictionary) are NOT removed by this step; see the release
notes. The bundle still holds text Siamsil may show but not redistribute: keep the uploaded file private.
"""
from __future__ import annotations

import hashlib
import sqlite3
import sys
import tarfile
import tempfile
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
LANGUAGE_DB = PROJECT_ROOT / "data" / "processed" / "language" / "siamsil_language.sqlite"
BIBLE_DB = PROJECT_ROOT / "data" / "processed" / "bible" / "bible_versions.sqlite"
JSON_DIR = PROJECT_ROOT / "backend" / "data"
RIGHTS_FILE = PROJECT_ROOT / "data" / "rights.json"
# bible_verses.json, the workbook's "ISO Improved Text" (data/rights.json: bible_iso_improved), is left out:
# its authorship is unknown and it is not cleared for display. The Bible comes from bible_versions.sqlite.
JSON_FILES = ["daily_use_pairs.json", "dictionary.json", "metadata.json", "translation_pairs.json"]


# The parallel corpus: the table and its FTS5 index. Dropping a FTS5 virtual table also drops its shadow tables.
PARALLEL_TABLES = ("parallel_fts", "parallel_sentences")


def snapshot(source: Path, target: Path) -> None:
    """A standalone copy: the backup API folds any pending WAL pages in."""
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    dst = sqlite3.connect(target)
    src.backup(dst)
    dst.execute("PRAGMA journal_mode=DELETE")
    dst.close()
    src.close()


def withhold_parallel_corpus(database: Path) -> list[str]:
    """Drop the parallel corpus from a standalone copy. Returns the tables removed (empty if none were present)."""
    con = sqlite3.connect(database)
    try:
        present = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')")}
        removed = [name for name in PARALLEL_TABLES if name in present]
        for name in removed:
            con.execute(f'DROP TABLE "{name}"')
        con.commit()
        if removed:
            con.execute("VACUUM")  # the dropped rows must not survive in free pages inside the bundle
    finally:
        con.close()
    return removed


def package(out_dir: Path, language_db: Path = LANGUAGE_DB, bible_db: Path = BIBLE_DB,
            json_dir: Path = JSON_DIR, rights_file: Path | None = RIGHTS_FILE, *,
            include_parallel_corpus: bool = False) -> tuple[Path, str]:
    missing = [path for path in (language_db, bible_db) if not path.exists()]
    if missing:
        raise FileNotFoundError(
            "build these first: " + ", ".join(str(path) for path in missing)
            + " (ml_pipeline/scripts/build_language_db.py, ml_pipeline/scripts/import_usx_bibles.py)")
    out_dir.mkdir(parents=True, exist_ok=True)
    bundle = out_dir / "siamsil-data.tar.gz"
    with tempfile.TemporaryDirectory() as tmp:
        with tarfile.open(bundle, "w:gz", compresslevel=6) as tar:
            for source in (language_db, bible_db):
                copy = Path(tmp) / source.name
                snapshot(source, copy)
                if source == language_db and not include_parallel_corpus:
                    withhold_parallel_corpus(copy)
                tar.add(copy, arcname=source.name)
            for name in JSON_FILES:
                if (json_dir / name).exists():
                    tar.add(json_dir / name, arcname=f"json/{name}")
            # Without it the API's rights checker denies every gated use (default deny).
            if rights_file is not None and rights_file.exists():
                tar.add(rights_file, arcname="json/rights.json")

    digest = hashlib.sha256()
    with bundle.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return bundle, digest.hexdigest()


def main() -> None:
    args = [arg for arg in sys.argv[1:] if not arg.startswith("--")]
    include = "--include-parallel-corpus" in sys.argv[1:]
    out_dir = Path(args[0]) if args else PROJECT_ROOT / "dist"
    try:
        bundle, sha256 = package(out_dir, include_parallel_corpus=include)
    except FileNotFoundError as error:
        sys.exit(f"Nothing was packaged: {error}")
    print(f"bundle: {bundle} ({bundle.stat().st_size / 1_000_000:.0f} MB)")
    print("Upload it to the private bucket as siamsil-data.tar.gz, then set on the API:")
    print(f"SIAMSIL_DATA_BUNDLE_SHA256={sha256}")


if __name__ == "__main__":
    main()
