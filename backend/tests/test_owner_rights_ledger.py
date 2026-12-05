"""The 2026-12-03 owner authorization ledger records intent only (docs/RIGHTS_RECONCILIATION_2026-12-03.md).

These tests keep it that way: it must match the register's source and use names, must not be read by any code, and
must not change what the rights checker allows today."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from services import rights_policy  # noqa: E402

LEDGER = ROOT / "docs" / "owner-rights-decisions-2026-12-03.json"


class OwnerRightsLedger(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.ledger = json.loads(LEDGER.read_text(encoding="utf-8"))
        cls.sources = rights_policy.load_rights()

    def test_it_says_it_is_not_an_effective_grant(self) -> None:
        self.assertIn("not an effective rights grant", self.ledger["meaning"])
        self.assertEqual(self.ledger["decided_by"], "O01")

    def test_every_source_and_use_is_a_real_register_name(self) -> None:
        decisions = self.ledger["decisions"]
        self.assertEqual(sorted(set(decisions) - set(self.sources)), [])
        for source, uses in decisions.items():
            self.assertEqual(sorted(set(uses) - set(rights_policy.USE_RISK)), [], source)
            self.assertEqual(set(uses.values()), {"owner_authorized"}, source)

    def test_the_counts_stated_in_the_reconciliation_note_hold(self) -> None:
        decisions = self.ledger["decisions"]
        self.assertEqual(len(decisions), 26)
        self.assertEqual(sum(len(uses) for uses in decisions.values()), 182)

    def test_no_code_reads_the_ledger(self) -> None:
        readers = []
        for folder in ("backend", "ml_pipeline", "frontend/lib", "frontend/app", ".github"):
            for path in (ROOT / folder).rglob("*"):
                if path.suffix in {".py", ".ts", ".tsx", ".yml", ".yaml", ".js"} and "node_modules" not in path.parts:
                    if "owner-rights-decisions" in path.read_text(encoding="utf-8", errors="ignore") and path != Path(__file__):
                        readers.append(str(path.relative_to(ROOT)))
        self.assertEqual(readers, [])

    def test_restricted_sources_stay_denied_by_the_effective_checker(self) -> None:
        for source in ("zomi_bethel_church_web", "zolai_standard_format_2018"):
            for use in rights_policy.USE_RISK:
                decision = rights_policy.authorize(self.sources, source, use)
                self.assertFalse(decision.allowed, f"{source}/{use} must remain denied until evidence is recorded")
        for use in ("train", "redistribute", "commercial_inference", "external_llm"):
            decision = rights_policy.authorize(self.sources, "parallel_corpus", use)
            self.assertFalse(decision.allowed, f"parallel_corpus/{use} must remain blocked")

    def test_external_llm_stays_denied_for_every_source_without_a_register_entry(self) -> None:
        for source in self.ledger["decisions"]:
            if rights_policy.authorize(self.sources, source, "external_llm").allowed:
                entry = self.sources[source]["uses"]["external_llm"]
                self.assertEqual(entry.get("status"), "cleared", source)  # only through a recorded register entry


if __name__ == "__main__":
    unittest.main()
