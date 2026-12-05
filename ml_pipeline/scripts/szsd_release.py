#!/usr/bin/env python3
"""Eligibility gate and scope auditor for the 75K SZSD Clean v4 dictionary workbook.

Enforces two independent gates before any sense may enter a deployment SQLite database or search index:
  1. Display rights (docs/RIGHTS_POLICY.md): the sense's underlying Source File layer must be `cleared` for
     `display` in `data/rights.json` and pass `rights_policy.decide_use`.
  2. Human linguistic approval (docs/GOVERNANCE.md): the sense must be covered by an auditable `owner_sole`
     approval record pinned to the workbook's SHA-256 and the exact sense/batch digest.

Neither gate substitutes for the other. Workbook labels such as "Phase 1 Verified Core" or "AI Draft (Pending
Review)" never grant rights clearance or linguistic approval on their own.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parents[1]
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
if str(PROJECT_ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT / "backend"))

from dictionary_sources import SourceRecord, read_szsd_workbook  # noqa: E402
from services import rights_policy  # noqa: E402

DEFAULT_RIGHTS = PROJECT_ROOT / "data" / "rights.json"
DEFAULT_OWNER_CODES = frozenset({"O01"})

# Every Source File layer in Master Dictionary mapped to its underlying data/rights.json key.
# Any unmapped layer fails closed (denied).
SOURCE_LAYER_RIGHTS: dict[str, str] = {
    "SZSF Final Reviewed (50K)": "translation_master_50k",
    "PDF Draft": "haokip_lind_2011",
    "AI Cleaned": "zomi_standard_dictionary",
    "AI Cleaned (Master Restored)": "zomi_standard_dictionary",
    "Curated Modern (Reviewed)": "szsd_curated_modern",
    "AI Draft (Curated Batch 2)": "szsd_ai_drafts",
    "AI Draft (Derived)": "szsd_ai_drafts",
}

AI_DRAFT_STATUS = "AI Draft (Pending Review)"


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def normalize_headword_key(text: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFC", text).casefold()).strip()


def zomi_of(record: SourceRecord) -> str:
    return " ; ".join(text for lang, _, text in record.equivalents if lang == "ctd")


def batch_digest(records: list[SourceRecord]) -> str:
    """Deterministic SHA-256 over (Entry ID, Headword, Standard Zomi) for a set of senses."""
    h = hashlib.sha256()
    for rec in sorted(records, key=lambda r: r.record_id):
        payload = json.dumps([rec.record_id, rec.headword, zomi_of(rec)], ensure_ascii=False, separators=(",", ":"))
        h.update(payload.encode("utf-8"))
        h.update(b"\n")
    return h.hexdigest()


def _select_scope(records: list[SourceRecord], *, source_file: str | None = None,
                  status: str | None = None, id_range: list[str] | None = None) -> list[SourceRecord]:
    out = []
    lo, hi = (id_range[0], id_range[1]) if id_range and len(id_range) == 2 else (None, None)
    for rec in records:
        if source_file is not None and str(rec.raw.get("Source File") or "") != source_file:
            continue
        if status is not None and str(rec.raw.get("Status") or "") != status:
            continue
        if lo is not None and (rec.record_id < lo or rec.record_id > hi):
            continue
        out.append(rec)
    return out


@dataclass
class ApprovalLoadResult:
    approved_ids: set[str] = field(default_factory=set)
    accepted_records: int = 0
    rejected_reasons: list[str] = field(default_factory=list)


def load_owner_approvals(
    path: Path | None,
    *,
    workbook_sha256: str,
    records: list[SourceRecord],
    owner_codes: frozenset[str] = DEFAULT_OWNER_CODES,
) -> ApprovalLoadResult:
    """Load auditable owner_sole approval records pinned to this exact workbook SHA-256 and content digest."""
    result = ApprovalLoadResult()
    if path is None:
        return result
    by_id = {r.record_id: r for r in records}
    for line_no, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError as exc:
            result.rejected_reasons.append(f"line {line_no}: invalid JSON ({exc})")
            continue
        if entry.get("approval") != "owner_sole":
            result.rejected_reasons.append(f"line {line_no}: approval must be 'owner_sole'")
            continue
        approver = str(entry.get("approver") or "")
        if approver not in owner_codes:
            result.rejected_reasons.append(f"line {line_no}: approver {approver!r} is not an authorized owner code")
            continue
        if not str(entry.get("approved_at_utc") or "").strip():
            result.rejected_reasons.append(f"line {line_no}: missing approved_at_utc")
            continue
        if entry.get("workbook_sha256") != workbook_sha256:
            result.rejected_reasons.append(f"line {line_no}: workbook_sha256 does not match this workbook")
            continue

        scope = entry.get("scope")
        if scope == "sense":
            sense_id = str(entry.get("sense_id") or "")
            rec = by_id.get(sense_id)
            if rec is None:
                result.rejected_reasons.append(f"line {line_no}: unknown sense_id {sense_id!r}")
                continue
            expected_zomi_hash = entry.get("zomi_sha256")
            if expected_zomi_hash:
                actual = hashlib.sha256(zomi_of(rec).encode("utf-8")).hexdigest()
                if actual != expected_zomi_hash:
                    result.rejected_reasons.append(f"line {line_no}: zomi_sha256 mismatch for {sense_id}")
                    continue
            result.approved_ids.add(sense_id)
            result.accepted_records += 1
        elif scope == "batch":
            source_file = entry.get("source_file")
            status = entry.get("status")
            id_range = entry.get("id_range")
            if not (source_file or status or id_range):
                result.rejected_reasons.append(f"line {line_no}: batch approval must specify source_file, status, or id_range")
                continue
            matched = _select_scope(records, source_file=source_file, status=status, id_range=id_range)
            if not matched:
                result.rejected_reasons.append(f"line {line_no}: batch selector matched 0 senses")
                continue
            if entry.get("sense_count") != len(matched):
                result.rejected_reasons.append(
                    f"line {line_no}: sense_count {entry.get('sense_count')} != matched {len(matched)}"
                )
                continue
            actual_digest = batch_digest(matched)
            if entry.get("batch_sha256") != actual_digest:
                result.rejected_reasons.append(f"line {line_no}: batch_sha256 mismatch (rows changed since approval)")
                continue
            for rec in matched:
                result.approved_ids.add(rec.record_id)
            result.accepted_records += 1
        else:
            result.rejected_reasons.append(f"line {line_no}: unknown scope {scope!r} (expected 'sense' or 'batch')")
    return result


@dataclass
class EligibilityReport:
    workbook_sha256: str
    total_senses: int
    total_headwords: int
    eligible_senses: int
    eligible_headwords: int
    eligible_records: list[SourceRecord]
    excluded_counts: dict[str, int]
    layers: dict[str, dict[str, Any]]
    ai_draft_scope: dict[str, Any]
    approval_errors: list[str]

    def summary_dict(self) -> dict[str, Any]:
        return {
            "workbook_sha256": self.workbook_sha256,
            "total_senses": self.total_senses,
            "total_headwords": self.total_headwords,
            "eligible_senses": self.eligible_senses,
            "eligible_headwords": self.eligible_headwords,
            "excluded_counts": self.excluded_counts,
            "approval_errors": self.approval_errors,
            "ai_draft_scope": self.ai_draft_scope,
            "layers": self.layers,
        }


def evaluate_workbook(
    workbook_path: Path,
    *,
    rights_sources: dict[str, dict[str, Any]],
    approvals_path: Path | None = None,
    owner_codes: frozenset[str] = DEFAULT_OWNER_CODES,
    use: str = "display",
) -> EligibilityReport:
    sha = file_sha256(workbook_path)
    read = read_szsd_workbook(workbook_path)
    records = read.records
    approvals = load_owner_approvals(
        approvals_path, workbook_sha256=sha, records=records, owner_codes=owner_codes
    )
    return evaluate_records(
        records,
        workbook_sha256=sha,
        rights_sources=rights_sources,
        approved_ids=approvals.approved_ids,
        approval_errors=approvals.rejected_reasons,
        use=use,
    )


def evaluate_records(
    records: list[SourceRecord],
    *,
    workbook_sha256: str,
    rights_sources: dict[str, dict[str, Any]],
    approved_ids: set[str],
    approval_errors: list[str] | None = None,
    use: str = "display",
) -> EligibilityReport:
    # Cache rights decisions per mapped rights key
    rights_cache: dict[str | None, rights_policy.Decision] = {}

    def check_rights(rights_key: str | None) -> rights_policy.Decision:
        if rights_key not in rights_cache:
            if not rights_key:
                rights_cache[rights_key] = rights_policy.Decision(
                    allowed=False,
                    status="needs_review",
                    reason="Source File layer is not mapped in SOURCE_LAYER_RIGHTS (default deny)",
                    basis="none",
                )
            else:
                rights_cache[rights_key] = rights_policy.authorize(rights_sources, rights_key, use)
        return rights_cache[rights_key]

    by_layer_records: dict[str, list[SourceRecord]] = defaultdict(list)
    for rec in records:
        by_layer_records[str(rec.raw.get("Source File") or "")].append(rec)

    eligible: list[SourceRecord] = []
    excluded: Counter[str] = Counter()
    all_hw = {normalize_headword_key(r.headword) for r in records}
    eligible_hw: set[str] = set()
    layers_out: dict[str, dict[str, Any]] = {}

    for layer_name, layer_recs in sorted(by_layer_records.items(), key=lambda kv: -len(kv[1])):
        rights_key = SOURCE_LAYER_RIGHTS.get(layer_name)
        decision = check_rights(rights_key)
        statuses = Counter(str(r.raw.get("Status") or "") for r in layer_recs)
        hw_set = {normalize_headword_key(r.headword) for r in layer_recs}
        ids = sorted(r.record_id for r in layer_recs)
        layer_approved = 0
        layer_eligible = 0
        for rec in layer_recs:
            is_approved = rec.record_id in approved_ids
            if is_approved:
                layer_approved += 1
            if rights_key is None:
                excluded["unknown_source_layer"] += 1
            elif decision.allowed and is_approved:
                eligible.append(rec)
                eligible_hw.add(normalize_headword_key(rec.headword))
                layer_eligible += 1
            elif decision.allowed and not is_approved:
                excluded["unapproved_only"] += 1
            elif not decision.allowed and is_approved:
                excluded["uncleared_rights_only"] += 1
            else:
                excluded["unapproved_and_uncleared"] += 1

        source_entry = rights_sources.get(rights_key) if rights_key else None
        needed_evidence = (
            []
            if decision.allowed
            else (
                rights_policy.next_steps(source_entry, use)
                if isinstance(source_entry, dict)
                else ["map Source File layer to data/rights.json before clearance"]
            )
        )
        layers_out[layer_name] = {
            "rights_key": rights_key,
            "rights_allowed": decision.allowed,
            "rights_status": decision.status,
            "rights_path": decision.path,
            "rights_reason": decision.reason,
            "evidence_needed": needed_evidence,
            "total_senses": len(layer_recs),
            "unique_headwords": len(hw_set),
            "id_range": [ids[0], ids[-1]] if ids else [],
            "batch_sha256": batch_digest(layer_recs),
            "statuses": dict(statuses.most_common()),
            "approved_senses": layer_approved,
            "eligible_senses": layer_eligible,
        }

    # Exact AI-draft batch scope so the owner can record an auditable owner_sole approval
    ai_rows = _select_scope(records, status=AI_DRAFT_STATUS)
    ai_ids = sorted(r.record_id for r in ai_rows)
    ai_by_sf: dict[str, dict[str, Any]] = {}
    for sf in sorted({str(r.raw.get("Source File") or "") for r in ai_rows}):
        sub = [r for r in ai_rows if str(r.raw.get("Source File") or "") == sf]
        sub_ids = sorted(r.record_id for r in sub)
        ai_by_sf[sf] = {
            "sense_count": len(sub),
            "unique_headwords": len({normalize_headword_key(r.headword) for r in sub}),
            "id_range": [sub_ids[0], sub_ids[-1]] if sub_ids else [],
            "batch_sha256": batch_digest(sub),
        }
    ai_draft_scope = {
        "status": AI_DRAFT_STATUS,
        "sense_count": len(ai_rows),
        "unique_headwords": len({normalize_headword_key(r.headword) for r in ai_rows}),
        "id_range": [ai_ids[0], ai_ids[-1]] if ai_ids else [],
        "batch_sha256": batch_digest(ai_rows),
        "by_source_file": ai_by_sf,
    }

    return EligibilityReport(
        workbook_sha256=workbook_sha256,
        total_senses=len(records),
        total_headwords=len(all_hw),
        eligible_senses=len(eligible),
        eligible_headwords=len(eligible_hw),
        eligible_records=eligible,
        excluded_counts=dict(excluded),
        layers=layers_out,
        ai_draft_scope=ai_draft_scope,
        approval_errors=list(approval_errors or []),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Audit SZSD 75K v4 release eligibility (sanitized aggregates only).")
    sub = parser.add_subparsers(dest="cmd", required=True)
    audit = sub.add_parser("audit", help="Report eligible senses/headwords, AI-draft batch scope, and rights blockers")
    audit.add_argument("--workbook", type=Path, required=True)
    audit.add_argument("--rights", type=Path, default=DEFAULT_RIGHTS)
    audit.add_argument("--approvals", type=Path, default=None)
    audit.add_argument("--json", type=Path, default=None, help="Write sanitized JSON summary to this path")
    args = parser.parse_args(argv)

    rights_sources = json.loads(args.rights.read_text(encoding="utf-8"))["sources"]
    report = evaluate_workbook(args.workbook, rights_sources=rights_sources, approvals_path=args.approvals)
    summary = report.summary_dict()
    if args.json:
        args.json.write_text(json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
