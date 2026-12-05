"""Tests for card validator upgrades, CLI, Grok Bot bundler, and RSCP shadow bridge."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from ira.bundler import compile_grok_bot_bundle, sanitize_upstream_markdown
from ira.card import main as card_cli_main, validate_card
from ira.rscp_bridge import BridgeCompilationError, compile_rscp_signal_pair, main as bridge_cli_main
from test_card import _time, valid_card

SYNTHETIC_SHA = "a" * 40


class ValidatorUpgradeTest(unittest.TestCase):
    def test_supported_card_allows_addressed_counter_evidence_with_note(self):
        card = valid_card(
            counter_evidence=[
                {
                    "url": "https://example.test/analyst/bear-case",
                    "note": "Primary filing directly addresses margin concern with audited segment data.",
                    "disposition": "addressed",
                }
            ]
        )
        self.assertEqual(validate_card(card), [])

    def test_supported_card_rejects_addressed_counter_evidence_without_note(self):
        card = valid_card(
            counter_evidence=[
                {
                    "url": "https://example.test/analyst/bear-case",
                    "disposition": "addressed",
                }
            ]
        )
        errors = validate_card(card)
        self.assertTrue(any("note" in error for error in errors), errors)

    def test_filing_source_kind_allows_quarterly_age_while_news_stays_14_days(self):
        filing_card = valid_card(
            primary_evidence=[
                {
                    "url": "https://example.test/sec/10q",
                    "note": "synthetic quarterly filing",
                    "source_kind": "filing",
                }
            ],
            source_times=[
                {
                    "role": "published",
                    "at": _time("2026-09-20"),
                    "url": "https://example.test/sec/10q",
                },
                {
                    "role": "retrieved",
                    "at": _time("2026-11-20"),
                    "url": "https://example.test/sec/10q",
                },
            ],
        )
        self.assertEqual(validate_card(filing_card), [])

        too_old_filing = valid_card(
            primary_evidence=[
                {
                    "url": "https://example.test/sec/old-10k",
                    "source_kind": "filing",
                }
            ],
            source_times=[
                {
                    "role": "published",
                    "at": _time("2026-06-01"),
                    "url": "https://example.test/sec/old-10k",
                },
                {
                    "role": "retrieved",
                    "at": _time("2026-11-20"),
                    "url": "https://example.test/sec/old-10k",
                },
            ],
        )
        self.assertTrue(any("stale" in error for error in validate_card(too_old_filing)))

    def test_card_cli_validates_files_and_returns_exit_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            ok_path = Path(tmp) / "ok.json"
            bad_path = Path(tmp) / "bad.json"
            ok_path.write_text(json.dumps(valid_card()), encoding="utf-8")
            bad_path.write_text(json.dumps(valid_card(execution_allowed=True)), encoding="utf-8")

            self.assertEqual(card_cli_main([str(ok_path)]), 0)
            self.assertEqual(card_cli_main([str(bad_path)]), 1)


class BundlerTest(unittest.TestCase):
    def test_sanitize_upstream_markdown_strips_trading_and_terminal_lines(self):
        raw = (
            "---\nname: test\n---\n"
            "Keep fundamental thesis checklist.\n"
            "Place an order via Firstmate with stop-loss and position sizing.\n"
            "Keep bear-case verification.\n"
        )
        cleaned = sanitize_upstream_markdown(raw)
        self.assertIn("Keep fundamental thesis checklist.", cleaned)
        self.assertIn("Keep bear-case verification.", cleaned)
        self.assertNotIn("Firstmate", cleaned)
        self.assertNotIn("stop-loss", cleaned)
        self.assertNotIn("position sizing", cleaned)

    def test_compile_grok_bot_bundle_includes_adapters_and_enforces_boundary(self):
        bundle = compile_grok_bot_bundle()
        self.assertIn("execution_allowed", bundle)
        self.assertIn("Adapter: `adapters/research-only.md`", bundle)
        self.assertIn("Local Skill: `skills/us-equity-research/SKILL.md`", bundle)
        upstream_part = bundle.split("## Sanitized Upstream Reference:", 1)[1]
        self.assertNotIn("firstmate", upstream_part.lower())


class RscpBridgeTest(unittest.TestCase):
    def test_compile_rscp_signal_pair_emits_valid_v2_shadow_signal_and_manifest(self):
        card = valid_card()
        signal, manifest, signal_bytes, manifest_bytes = compile_rscp_signal_pair(
            [card],
            as_of="2026-11-20",
            generated_at="2026-11-21T00:00:00Z",
            producer_commit_sha=SYNTHETIC_SHA,
            symbol_biases={"SYNTH": "positive"},
            regime="neutral",
        )
        self.assertEqual(signal["schema_version"], "2")
        self.assertEqual(signal["mode"], "shadow")
        self.assertEqual(signal["horizon"], "1-3 years")
        self.assertIs(signal["policy"]["execution_allowed"], False)
        self.assertIs(signal["policy"]["portfolio_allocation_allowed"], False)
        self.assertEqual(signal["candidate_bias"]["SYNTH"]["bias"], "positive")
        self.assertEqual(manifest["schema_version"], 2)
        self.assertEqual(manifest["manifest_type"], "research_signal_context")
        self.assertEqual(manifest["artifact"]["path"], "data/output/latest_signal.json")
        self.assertIs(manifest["policy"]["execution_allowed"], False)
        self.assertTrue(manifest["input_digest"].startswith("sha256:"))
        self.assertEqual(json.loads(signal_bytes.decode("utf-8")), signal)
        self.assertEqual(json.loads(manifest_bytes.decode("utf-8")), manifest)

    def test_bridge_rejects_invalid_card_and_non_supported_directional_bias(self):
        with self.assertRaises(BridgeCompilationError):
            compile_rscp_signal_pair(
                [valid_card(execution_allowed=True)],
                as_of="2026-11-20",
                generated_at="2026-11-21T00:00:00Z",
                producer_commit_sha=SYNTHETIC_SHA,
            )

        rumor_card = valid_card(
            evidence_state="rumor",
            confidence_reason="A synthetic social post is unverified until confirmed by a primary source.",
        )
        with self.assertRaises(BridgeCompilationError):
            compile_rscp_signal_pair(
                [rumor_card],
                as_of="2026-11-20",
                generated_at="2026-11-21T00:00:00Z",
                producer_commit_sha=SYNTHETIC_SHA,
                symbol_biases={"SYNTH": "positive"},
            )

    def test_bridge_cli_writes_pair(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            card_path = tmp_path / "card.json"
            out_dir = tmp_path / "out"
            card_path.write_text(json.dumps(valid_card()), encoding="utf-8")
            rc = bridge_cli_main(
                [
                    str(card_path),
                    "--as-of",
                    "2026-11-20",
                    "--generated-at",
                    "2026-11-21T00:00:00Z",
                    "--producer-commit-sha",
                    SYNTHETIC_SHA,
                    "--output-dir",
                    str(out_dir),
                ]
            )
            self.assertEqual(rc, 0)
            self.assertTrue((out_dir / "latest_signal.json").is_file())
            self.assertTrue((out_dir / "latest_signal.manifest.json").is_file())


if __name__ == "__main__":
    unittest.main()
