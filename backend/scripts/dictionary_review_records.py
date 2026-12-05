#!/usr/bin/env python3
"""Move dictionary review decisions between the JSON-lines files and PostgreSQL (docs/SZSD_OWNER_REVIEW_CENTER_V1.md).

  import --stream reviews   FILE   dictionary-reviews.jsonl   (reviews, approvals, deferrals)
  import --stream revisions FILE   dictionary-revisions.jsonl (revisions, declined corrections)
  export --stream S --out FILE     write the stored records of one history back, in the same format

The two files are two histories; import and export each handle one. PostgreSQL is the one decision store once the
owner has cut over (decision D2): the files are exports of it, so do not write the files and the table separately.
Import adds only records past what is stored and refuses a file whose history differs. The files hold dictionary
text and belong in the private siamsil-data repository, never in this one.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import stat
import sys
import tempfile
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT))
sys.path.insert(0, str(BACKEND_ROOT.parent / "ml_pipeline" / "scripts"))

import corpus_reviews  # type: ignore  # noqa: E402
import dictionary_reviews as dr  # type: ignore  # noqa: E402
from database import get_session_factory  # noqa: E402
from dictionary.review_repository import DictionaryReviewRepository, RecordImportConflict, ReviewBusy  # noqa: E402
from models.dictionary_review import STREAMS  # noqa: E402
from reviews.repository import canonical  # noqa: E402


def cmd_import(args: argparse.Namespace) -> int:
    records = dr.load(args.file)  # validates every record; a malformed line stops here
    factory = get_session_factory()
    if factory is None:
        sys.exit("SIAMSIL_DATABASE_URL is not set")
    with factory() as session:
        try:
            result = DictionaryReviewRepository(session, args.owner_code).import_records(
                records, stream=args.stream, source_name=args.file.name,
                source_sha256=hashlib.sha256(args.file.read_bytes()).hexdigest())
        except (RecordImportConflict, ReviewBusy) as error:
            session.rollback()
            sys.exit(f"Nothing imported: {error}")
        session.commit()
    print(f"{result.records_in_file} records in the file, {result.already_stored} already stored, {result.added} added.")
    return 0


def write_export(stored: list[dict], out: Path) -> None:
    """Write `stored` to `out`, or raise ValueError and leave `out` as it was.

    The caller holds the folder lock (corpus_reviews.locked), so two exports cannot swap in out of order; the file is
    written through a private temporary file (mode 0600 unless it already exists) and an atomic replace."""
    if out.exists():
        existing = dr.load(out)
        if [canonical(r) for r in existing] != [canonical(r) for r in stored[: len(existing)]]:
            raise ValueError(f"{out.name} holds decisions that are not stored in the database. "
                             "Import it first, then export again.")
        mode = stat.S_IMODE(out.stat().st_mode)
    else:
        mode = 0o600
    expected = "".join(dr.dumps(record) for record in stored)
    descriptor, temporary = tempfile.mkstemp(prefix=".dictionary-records-", suffix=".jsonl", dir=out.parent)
    temporary_path = Path(temporary)
    try:
        with os.fdopen(descriptor, "w+", encoding="utf-8", newline="") as handle:
            os.fchmod(handle.fileno(), mode)
            handle.write(expected)
            handle.flush()
            handle.seek(0)
            if handle.read() != expected:
                raise ValueError("the exported file did not read back identically")
        os.replace(temporary_path, out)
    finally:
        temporary_path.unlink(missing_ok=True)


def cmd_export(args: argparse.Namespace) -> int:
    factory = get_session_factory()
    if factory is None:
        sys.exit("SIAMSIL_DATABASE_URL is not set")
    args.out.parent.mkdir(parents=True, exist_ok=True)
    try:
        # Read the records and write them under one lock, so an older read cannot replace a newer export.
        with corpus_reviews.locked(args.out.parent):
            with factory() as session:
                stored = DictionaryReviewRepository(session, args.owner_code).records(args.stream)
            write_export(stored, args.out)
    except ValueError as error:
        sys.exit(f"Nothing written: {error}")
    deferred = len(dr.deferred_senses(stored)) if args.stream == "reviews" else 0
    print(f"Wrote {len(stored)} records to {args.out}" + (f" ({deferred} senses deferred)." if args.stream == "reviews" else "."))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--owner-code", default="O01", help="the roster code of the owner")
    commands = parser.add_subparsers(dest="command", required=True)
    one = commands.add_parser("import")
    one.add_argument("--stream", choices=STREAMS, required=True)
    one.add_argument("file", type=Path)
    one.set_defaults(run=cmd_import)
    two = commands.add_parser("export")
    two.add_argument("--stream", choices=STREAMS, required=True)
    two.add_argument("--out", type=Path, required=True)
    two.set_defaults(run=cmd_export)
    args = parser.parse_args()
    return args.run(args)


if __name__ == "__main__":
    raise SystemExit(main())
