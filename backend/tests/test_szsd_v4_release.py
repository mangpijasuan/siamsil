"""End-to-end tests for the 75K SZSD Clean v4 release gate, SQLite build, and public Dictionary API.

Uses synthetic placeholder strings only; never reads or prints real corpus or dictionary text.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PROJECT_ROOT = BACKEND_ROOT.parent
sys.path.insert(0, str(BACKEND_ROOT))
sys.path.insert(0, str(PROJECT_ROOT / "ml_pipeline" / "scripts"))

import openpyxl  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import build_language_db  # type: ignore  # noqa: E402
import main as api_main  # type: ignore  # noqa: E402
import szsd_release  # type: ignore  # noqa: E402
from dictionary_sources import read_szsd_workbook  # type: ignore  # noqa: E402
from services import language_engine  # type: ignore  # noqa: E402
from settings import get_settings  # type: ignore  # noqa: E402

HEADER = [
    "Entry ID", "Headword", "Part of speech", "Sense number", "Simple English definition",
    "Standard Zomi (Tedim Clean)", "Original Zomi", "Status", "Rules / Fixes Applied",
    "Burmese (reference only)", "Source File", "Source Reference",
]


def _make_workbook(path: Path) -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Master Dictionary"
    ws.append(HEADER)
    # 1. Owner-curated modern term: eligible when Path A display is cleared AND owner_sole approved
    ws.append([
        "SZSD-000001", "sunbeam", "n.", 1, "A ray of sunlight.", "ZOMI_SUNBEAM", "ZOMI_SUNBEAM_OLD",
        "Approved (Native Reviewed)", "cleaned", "MY_SUNBEAM", "Curated Modern (Reviewed)", "Domain: Tech/AI",
    ])
    # 2. 50K Master layer: even if owner_sole approved, display is needs_review -> MUST be excluded
    ws.append([
        "SZSD-000002", "riverbank", "n.", 1, "Edge of a river.", "ZOMI_RIVER", "ZOMI_RIVER",
        "Unchanged (SZSF Final)", None, "MY_RIVER", "SZSF Final Reviewed (50K)", "Orig ID: ZD-000002",
    ])
    # 3. 2011 PDF layer: display is needs_review -> MUST be excluded
    ws.append([
        "SZSD-000003", "mountain", "n.", 1, "A high peak.", "ZOMI_PEAK", "ZOMI_PEAK",
        "Unchanged (Merged)", None, None, "PDF Draft", "PDF src p. 12",
    ])
    # 4. AI Draft (Pending Review): even if rights were cleared, unapproved -> MUST be excluded
    ws.append([
        "SZSD-060056", "starlight", "n.", 1, "Light from stars.", "ZOMI_STAR", "ZOMI_STAR",
        "AI Draft (Pending Review)", "derived", None, "AI Draft (Derived)", "Derived (n)",
    ])
    # 5. Unmapped Source File layer -> MUST fail closed
    ws.append([
        "SZSD-070001", "mystery", "n.", 1, "Unknown layer.", "ZOMI_MYSTERY", "ZOMI_MYSTERY",
        "Approved (Native Reviewed)", None, None, "Unknown Unmapped Layer", "ref 1",
    ])
    wb.save(path)


def _cleared_path_a_source(sha256: str) -> dict:
    return {
        "description": "Synthetic owner-original layer",
        "origin": "owner_original",
        "display": "cleared",
        "train": "needs_review",
        "redistribute": "needs_review",
        "commercial": "needs_review",
        "provenance": {
            "author": "project owner",
            "attested_on": "2026-12-04",
            "attestations": ["sole_author", "no_third_party_content"],
            "ai_assistance": "none",
            "sha256": sha256,
        },
        "uses": {
            "display": {
                "status": "cleared",
                "path": "owner_original",
                "decided_by": "O01",
                "decided_on": "2026-12-04",
                "evidence_type": "owner_authorship",
                "evidence": "Synthetic test clearance for owner-written modern terms.",
            }
        },
    }


def _needs_review_source() -> dict:
    return {
        "description": "Synthetic uncleared third-party layer",
        "origin": "third_party",
        "display": "needs_review",
        "train": "needs_review",
        "redistribute": "not_permitted",
        "commercial": "not_permitted",
    }


class SzsdV4ReleaseTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.workbook = self.root / "szsd_v4.xlsx"
        _make_workbook(self.workbook)
        self.wb_sha = szsd_release.file_sha256(self.workbook)
        self.records = read_szsd_workbook(self.workbook).records
        self.rights_sources = {
            "szsd_curated_modern": _cleared_path_a_source(self.wb_sha),
            "translation_master_50k": _needs_review_source(),
            "haokip_lind_2011": _needs_review_source(),
            "zomi_standard_dictionary": _needs_review_source(),
            "szsd_ai_drafts": _cleared_path_a_source(self.wb_sha),  # cleared in test to prove approval gate still blocks
        }

    def _write_approvals(self, entries: list[dict]) -> Path:
        path = self.root / "approvals.jsonl"
        path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
        return path

    def test_project_config_keeps_szsd_v4_private_reference_and_high_risk_gated(self) -> None:
        cfg = json.loads((PROJECT_ROOT / "data" / "dictionary_sources.json").read_text(encoding="utf-8"))["sources"]
        rights = json.loads((PROJECT_ROOT / "data" / "rights.json").read_text(encoding="utf-8"))["sources"]
        self.assertIn("szsd_75k_v4", cfg)
        self.assertEqual(cfg["szsd_75k_v4"]["format"], "szsd_workbook")
        self.assertEqual(cfg["szsd_75k_v4"]["role"], "reference")
        self.assertEqual(cfg["szsd_75k_v4"]["root"], "data_repo")
        # Composite and provider-derived/third-party layers keep high-risk uses strictly gated
        for key in ("szsd_75k_v4", "szsd_ai_drafts", "translation_master_50k", "zomi_standard_dictionary"):
            self.assertNotEqual(rights[key]["train"], "cleared", key)
            self.assertNotEqual(rights[key]["redistribute"], "cleared", key)

    def test_both_gates_are_independent_and_strict(self) -> None:
        # Approve SZSD-000001 (cleared) AND SZSD-000002 (uncleared 50K) via owner_sole.
        # Leave SZSD-060056 (AI draft, cleared in synthetic rights) UNAPPROVED.
        curated_recs = [r for r in self.records if r.record_id == "SZSD-000001"]
        approvals = self._write_approvals([
            {
                "approval": "owner_sole",
                "approver": "O01",
                "approved_at_utc": "2026-12-04T20:00:00Z",
                "workbook_sha256": self.wb_sha,
                "scope": "batch",
                "source_file": "Curated Modern (Reviewed)",
                "id_range": ["SZSD-000001", "SZSD-000001"],
                "sense_count": 1,
                "batch_sha256": szsd_release.batch_digest(curated_recs),
            },
            {
                "approval": "owner_sole",
                "approver": "O01",
                "approved_at_utc": "2026-12-04T20:00:00Z",
                "workbook_sha256": self.wb_sha,
                "scope": "sense",
                "sense_id": "SZSD-000002",
            },
        ])
        report = szsd_release.evaluate_workbook(
            self.workbook, rights_sources=self.rights_sources, approvals_path=approvals
        )
        self.assertEqual(report.approval_errors, [])
        self.assertEqual([r.record_id for r in report.eligible_records], ["SZSD-000001"])
        self.assertEqual(report.eligible_senses, 1)
        self.assertEqual(report.eligible_headwords, 1)
        self.assertEqual(report.excluded_counts, {
            "uncleared_rights_only": 1,       # SZSD-000002 (approved, but 50K display not cleared)
            "unapproved_and_uncleared": 1,    # SZSD-000003 (PDF Draft)
            "unapproved_only": 1,             # SZSD-060056 (AI Draft, unapproved)
            "unknown_source_layer": 1,        # SZSD-070001 (unmapped Source File)
        })
        self.assertEqual(report.ai_draft_scope["sense_count"], 1)
        self.assertEqual(report.ai_draft_scope["id_range"], ["SZSD-060056", "SZSD-060056"])

    def test_tampered_digest_and_non_owner_approvals_are_rejected(self) -> None:
        approvals = self._write_approvals([
            {
                "approval": "owner_sole",
                "approver": "R01",  # not an owner code
                "approved_at_utc": "2026-12-04T20:00:00Z",
                "workbook_sha256": self.wb_sha,
                "scope": "sense",
                "sense_id": "SZSD-000001",
            },
            {
                "approval": "owner_sole",
                "approver": "O01",
                "approved_at_utc": "2026-12-04T20:00:00Z",
                "workbook_sha256": self.wb_sha,
                "scope": "batch",
                "source_file": "Curated Modern (Reviewed)",
                "sense_count": 1,
                "batch_sha256": "0" * 64,  # wrong digest
            },
        ])
        report = szsd_release.evaluate_workbook(
            self.workbook, rights_sources=self.rights_sources, approvals_path=approvals
        )
        self.assertEqual(report.eligible_senses, 0)
        self.assertEqual(len(report.approval_errors), 2)

    def test_staging_build_and_public_dictionary_api_serve_only_eligible_entries(self) -> None:
        approvals = self._write_approvals([
            {
                "approval": "owner_sole",
                "approver": "O01",
                "approved_at_utc": "2026-12-04T20:00:00Z",
                "workbook_sha256": self.wb_sha,
                "scope": "sense",
                "sense_id": "SZSD-000001",
            },
        ])
        db_path = self.root / "staging_language.sqlite"
        con = build_language_db.connect(db_path)
        build_language_db.create_schema(con)
        stats = build_language_db.ingest_szsd_v4(
            con,
            self.workbook,
            "2026-12-04T20:00:00+00:00",
            rights_sources=self.rights_sources,
            approvals_path=approvals,
        )
        con.close()

        self.assertEqual(stats["ingested"], 1)
        self.assertEqual(stats["eligible_headwords"], 1)

        # Verify excluded entries never entered SQLite or FTS
        check = sqlite3.connect(db_path)
        self.assertEqual(check.execute("SELECT COUNT(*) FROM dictionary_entries").fetchone()[0], 1)
        self.assertEqual(check.execute("SELECT COUNT(*) FROM dictionary_fts").fetchone()[0], 1)
        check.close()

        # Verify existing public Dictionary API search, suggest, and entry endpoints
        env = {"SIAMSIL_LANGUAGE_DB": str(db_path), "SIAMSIL_ENVIRONMENT": "test"}
        with mock.patch.dict(os.environ, env, clear=False):
            get_settings.cache_clear()
            language_engine.get_engine.cache_clear()
            try:
                client = TestClient(api_main.app)
                # Eligible entry appears in search
                resp = client.get("/api/v1/dictionary", params={"q": "sunbeam"})
                self.assertEqual(resp.status_code, 200)
                body = resp.json()
                self.assertEqual(body["count"], 1)
                entry = body["results"][0]
                self.assertEqual(entry["source_word"], "sunbeam")
                self.assertEqual(entry["source_reference"], "SZSD-000001")
                self.assertEqual(entry["verification_status"], "verified")
                self.assertEqual(entry["zomi"], "ZOMI_SUNBEAM")
                self.assertEqual(entry["definition"], "A ray of sunlight.")
                self.assertEqual(entry["definition_language"], "en")
                self.assertTrue(entry["verified"])

                # Excluded entries do NOT appear in search
                for blocked_word in ("riverbank", "mountain", "starlight", "mystery"):
                    r = client.get("/api/v1/dictionary", params={"q": blocked_word})
                    self.assertEqual(r.status_code, 200)
                    self.assertEqual(r.json()["count"], 0, blocked_word)

                # Suggest returns eligible entry
                sug = client.get("/api/v1/dictionary/suggest", params={"q": "sun"})
                self.assertEqual(sug.status_code, 200)
                self.assertEqual([item["source_word"] for item in sug.json()["results"]], ["sunbeam"])

                # Entry detail page endpoint works
                detail = client.get(f"/api/v1/dictionary/{entry['id']}")
                self.assertEqual(detail.status_code, 200)
                self.assertEqual(detail.json()["source_reference"], "SZSD-000001")
                self.assertEqual(detail.json()["zomi"], "ZOMI_SUNBEAM")
            finally:
                get_settings.cache_clear()
                language_engine.get_engine.cache_clear()


if __name__ == "__main__":
    unittest.main()
