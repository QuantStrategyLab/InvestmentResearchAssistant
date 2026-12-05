"""Unit tests for the QAR top-3 structured input adapter (ira.qar_adapter)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
import tempfile
import unittest

from ira.card import main as card_cli_main, validate_card
from ira.qar_adapter import (
    REQUIRED_CANDIDATE_FIELDS,
    SKILL_WORKFLOW_ORDER,
    QarAdapterError,
    adapt_qar_candidates,
    main as qar_cli_main,
)

ROOT = Path(__file__).resolve().parents[1]
SYNTHETIC_FIXTURE = ROOT / "examples" / "synthetic-qar-top3.json"


def sample_candidate(**overrides):
    base = {
        "as_of": "2026-12-06",
        "ticker": "SYNTH1",
        "exchange": "ARCX",
        "rank": 1,
        "reason": "Synthetic TSMOM leader for unit tests.",
        "report_url": "https://quantstrategylab.github.io/QuantAdvisorResearch/weekly/2026-12-06#rank-1",
    }
    base.update(overrides)
    return base


def sample_payload(candidates=None, **overrides):
    base = {
        "as_of": "2026-12-06",
        "execution_allowed": False,
        "candidates": candidates if candidates is not None else [sample_candidate()],
    }
    base.update(overrides)
    return base


class QarAdapterTest(unittest.TestCase):
    def test_synthetic_fixture_adapts_to_valid_abstain_cards_and_checklist(self):
        payload = json.loads(SYNTHETIC_FIXTURE.read_text(encoding="utf-8"))
        self.assertIs(payload["synthetic"], True)
        self.assertIs(payload["execution_allowed"], False)

        bundle = adapt_qar_candidates(payload)
        self.assertIs(bundle["execution_allowed"], False)
        self.assertIs(bundle["synthetic"], True)
        self.assertEqual(bundle["as_of"], "2026-12-06")
        self.assertEqual(tuple(bundle["skill_workflow"]), SKILL_WORKFLOW_ORDER)
        self.assertEqual(len(bundle["items"]), 3)

        ranks = [item["candidate"]["rank"] for item in bundle["items"]]
        self.assertEqual(ranks, [1, 2, 3])

        for item in bundle["items"]:
            card = item["research_card"]
            cand = item["candidate"]
            self.assertEqual(validate_card(card), [])
            self.assertIs(card["execution_allowed"], False)
            self.assertEqual(card["evidence_state"], "abstain")
            self.assertEqual(card["primary_evidence"], [])
            self.assertEqual(card["ticker"], cand["ticker"])
            self.assertEqual(card["exchange"], cand["exchange"])
            self.assertEqual(card["as_of"], "2026-12-06T00:00:00Z")
            self.assertEqual(card["next_review"], "2026-12-13")
            self.assertIs(card["synthetic"], True)
            self.assertEqual(
                card["source_times"],
                [
                    {
                        "role": "retrieved",
                        "at": "2026-12-06T00:00:00Z",
                        "url": cand["report_url"],
                    }
                ],
            )

            checklist = item["skill_checklist"]
            self.assertEqual([step["skill"] for step in checklist], list(SKILL_WORKFLOW_ORDER))
            joined = json.dumps(checklist, ensure_ascii=False).lower()
            self.assertIn("expense ratio", joined)
            self.assertIn("constituent overlap", joined)
            self.assertIn("catalyst calendar", joined)
            self.assertIn("bear case", joined)
            self.assertIn("invalidation", joined)
            self.assertIn("abstain", joined)

    def test_accepts_top_level_candidate_list_and_sorts_by_rank(self):
        candidates = [
            sample_candidate(ticker="synth2", exchange="xnas", rank=2),
            sample_candidate(ticker="synth1", exchange="arcx", rank=1),
        ]
        bundle = adapt_qar_candidates(candidates)
        self.assertIs(bundle["execution_allowed"], False)
        self.assertNotIn("synthetic", bundle)
        self.assertEqual(
            [item["candidate"]["instrument_id"] for item in bundle["items"]],
            ["SYNTH1@ARCX", "SYNTH2@XNAS"],
        )
        for item in bundle["items"]:
            self.assertEqual(validate_card(item["research_card"]), [])
            self.assertNotIn("synthetic", item["research_card"])

    def test_accepts_timezone_aware_as_of_and_rejects_naive_or_invalid_as_of(self):
        payload = sample_payload(
            as_of="2026-12-06T12:30:00+00:00",
            candidates=[sample_candidate(as_of="2026-12-06T12:30:00+00:00")],
        )
        bundle = adapt_qar_candidates(payload)
        card = bundle["items"][0]["research_card"]
        self.assertEqual(card["as_of"], "2026-12-06T12:30:00Z")
        self.assertEqual(validate_card(card), [])

        for bad_as_of in ("2026-12-06T12:30:00", "2026-13-45", "", 20261206):
            with self.assertRaises(QarAdapterError):
                adapt_qar_candidates(sample_payload(candidates=[sample_candidate(as_of=bad_as_of)]))

    def test_fails_closed_when_execution_allowed_is_not_false(self):
        for bad_value in (True, 1, "false", None, "true"):
            with self.assertRaises(QarAdapterError):
                adapt_qar_candidates(sample_payload(execution_allowed=bad_value))
            with self.assertRaises(QarAdapterError):
                adapt_qar_candidates(
                    sample_payload(candidates=[sample_candidate(execution_allowed=bad_value)])
                )

    def test_rejects_missing_required_fields(self):
        for field in REQUIRED_CANDIDATE_FIELDS:
            cand = sample_candidate()
            del cand[field]
            with self.assertRaises(QarAdapterError):
                adapt_qar_candidates(sample_payload(candidates=[cand]))

        envelope = sample_payload()
        del envelope["as_of"]
        with self.assertRaises(QarAdapterError):
            adapt_qar_candidates(envelope)

    def test_rejects_non_https_report_url(self):
        for bad_url in (
            "http://example.invalid/qar/weekly",
            "file:///tmp/report.html",
            "https://example.invalid/has space",
            "https://",
            "",
        ):
            with self.assertRaises(QarAdapterError):
                adapt_qar_candidates(
                    sample_payload(candidates=[sample_candidate(report_url=bad_url)])
                )

    def test_rejects_duplicate_ticker_exchange_but_allows_different_exchanges(self):
        duplicate = sample_payload(
            candidates=[
                sample_candidate(ticker="SYNTH1", exchange="ARCX", rank=1),
                sample_candidate(ticker="synth1", exchange="arcx", rank=2),
            ]
        )
        with self.assertRaises(QarAdapterError):
            adapt_qar_candidates(duplicate)

        distinct_exchange = sample_payload(
            candidates=[
                sample_candidate(ticker="SYNTH1", exchange="ARCX", rank=1),
                sample_candidate(ticker="SYNTH1", exchange="XNAS", rank=2),
            ]
        )
        bundle = adapt_qar_candidates(distinct_exchange)
        self.assertEqual(len(bundle["items"]), 2)

    def test_rejects_empty_candidates_bad_rank_and_forbidden_keys(self):
        for empty in ([], sample_payload(candidates=[])):
            with self.assertRaises(QarAdapterError):
                adapt_qar_candidates(empty)

        for bad_rank in (0, -1, True, "1", 1.5):
            with self.assertRaises(QarAdapterError):
                adapt_qar_candidates(sample_payload(candidates=[sample_candidate(rank=bad_rank)]))

        with_forbidden = sample_payload(candidates=[sample_candidate(target_shares=100)])
        with self.assertRaises(QarAdapterError):
            adapt_qar_candidates(with_forbidden)

    def test_cli_generates_bundle_and_cards_validated_by_card_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bundle_path = tmp_path / "bundle.json"
            cards_dir = tmp_path / "cards"

            rc = qar_cli_main(
                [
                    str(SYNTHETIC_FIXTURE),
                    "--output",
                    str(bundle_path),
                    "--cards-dir",
                    str(cards_dir),
                ]
            )
            self.assertEqual(rc, 0)
            self.assertTrue(bundle_path.is_file())

            card_files = sorted(cards_dir.glob("*.card.json"))
            self.assertEqual(len(card_files), 3)
            self.assertEqual(card_cli_main([str(p) for p in card_files]), 0)

            bad_input = tmp_path / "bad.json"
            bad_payload = copy.deepcopy(json.loads(SYNTHETIC_FIXTURE.read_text(encoding="utf-8")))
            bad_payload["candidates"][0]["execution_allowed"] = True
            bad_input.write_text(json.dumps(bad_payload), encoding="utf-8")
            self.assertEqual(qar_cli_main([str(bad_input)]), 1)

    def test_rejects_nested_execution_allowed_rank_bounds_bad_urls_and_overflow(self):
        with self.assertRaises(QarAdapterError):
            adapt_qar_candidates(sample_payload(candidates=[sample_candidate(metadata={"execution_allowed": True})]))
        with self.assertRaises(QarAdapterError):
            adapt_qar_candidates(sample_payload(candidates=[sample_candidate(rank=4)]))
        with self.assertRaises(QarAdapterError):
            adapt_qar_candidates(
                sample_payload(
                    candidates=[
                        sample_candidate(ticker="A", rank=1),
                        sample_candidate(ticker="B", rank=1),
                    ]
                )
            )
        for bad_url in (
            "https://:443/week",
            "https://[",
            "https://user:pass@quantstrategylab.github.io/week",
            "https://quantstrategylab.github.io:99999/week",
            "https://attacker.example/qar/week",
            "https://example.invalid/qar/week",
        ):
            with self.assertRaises(QarAdapterError):
                adapt_qar_candidates(sample_payload(candidates=[sample_candidate(report_url=bad_url)]))
        later = adapt_qar_candidates(
            sample_payload(
                as_of="2026-12-06T12:30:00Z",
                candidates=[sample_candidate(as_of="2026-12-06T12:30:00Z")],
            ),
            retrieved_at="2026-12-08T12:30:00.500000Z",
        )
        later_card = later["items"][0]["research_card"]
        self.assertEqual(later_card["as_of"], "2026-12-08T12:30:00.500000Z")
        self.assertEqual(later_card["next_review"], "2026-12-15")
        self.assertEqual(validate_card(later_card), [])
        with self.assertRaises(QarAdapterError):
            adapt_qar_candidates(
                sample_payload(
                    as_of="9999-12-31",
                    candidates=[sample_candidate(as_of="9999-12-31")],
                )
            )


if __name__ == "__main__":
    unittest.main()
