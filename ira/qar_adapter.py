"""Thin structured input adapter for QuantAdvisorResearch (QAR) weekly top-3 candidates.

Consumes a QAR top-3 candidate JSON payload, validates all contract and
research-only invariants (failing closed if ``execution_allowed`` is truthy or
non-False), and emits deterministic abstain/intake ``ira.card`` research card
skeletons plus the ordered IRA skill verification checklist.

Pure Python 3 standard library only. Never fetches network data, never
fabricates primary sources, and strictly enforces ``execution_allowed: false``.
"""

from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sys
from typing import Any, Mapping
from urllib.parse import urlparse

from ira.card import FORBIDDEN_KEYS, instrument_id, validate_card

SCHEMA_VERSION = "qar-ira-intake/v1"
DEFAULT_REVIEW_DAYS = 7
REQUIRED_CANDIDATE_FIELDS = (
    "as_of",
    "ticker",
    "exchange",
    "rank",
    "reason",
    "report_url",
)
SKILL_WORKFLOW_ORDER = (
    "fact-check",
    "etf-analysis",
    "catalyst-calendar",
    "bear-case",
    "adversarial-review",
)

DEFAULT_ALLOWED_REPORT_HOSTS = frozenset({"quantstrategylab.github.io"})
SYNTHETIC_REPORT_HOSTS = frozenset({"example.invalid", "example.test"})
_FILENAME_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


class QarAdapterError(ValueError):
    """Raised when a QAR candidate payload violates input or safety contracts."""


def _check_forbidden_keys(value: Any, path: str = "$") -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            if isinstance(key, str):
                lower = key.lower()
                if lower in FORBIDDEN_KEYS:
                    raise QarAdapterError(f"forbidden field: {path}.{key}")
                if lower == "execution_allowed" and child is not False:
                    raise QarAdapterError(f"{path}.{key} must be boolean false")
            _check_forbidden_keys(child, f"{path}.{key}")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            _check_forbidden_keys(child, f"{path}[{index}]")


def _https_url(
    value: Any,
    *,
    allowed_hosts: frozenset[str] = DEFAULT_ALLOWED_REPORT_HOSTS,
) -> bool:
    if not isinstance(value, str) or not value or any(ch.isspace() for ch in value):
        return False
    try:
        parsed = urlparse(value)
        hostname = (parsed.hostname or "").lower()
        _ = parsed.port
    except ValueError:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    return parsed.scheme == "https" and hostname in allowed_hosts


def _parse_as_of(value: Any, label: str) -> tuple[date, str]:
    """Parse an ISO date (YYYY-MM-DD) or timezone-aware ISO-8601 timestamp."""
    if not isinstance(value, str) or not value.strip():
        raise QarAdapterError(f"{label} must be an ISO date (YYYY-MM-DD) or ISO-8601 UTC timestamp")
    text = value.strip()
    if len(text) == 10:
        try:
            parsed_date = date.fromisoformat(text)
        except ValueError as exc:
            raise QarAdapterError(f"{label} is not a valid ISO date: {value!r}") from exc
        return parsed_date, f"{parsed_date.isoformat()}T00:00:00Z"

    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        parsed_dt = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise QarAdapterError(f"{label} is not a valid ISO-8601 timestamp: {value!r}") from exc
    if parsed_dt.tzinfo is None or parsed_dt.utcoffset() is None:
        raise QarAdapterError(f"{label} timestamp must include a timezone")
    utc_dt = parsed_dt.astimezone(timezone.utc)
    return utc_dt.date(), utc_dt.isoformat().replace("+00:00", "Z")


def validate_qar_payload(payload: Any) -> tuple[str, list[dict[str, Any]], bool]:
    """Validate and normalize a QAR top-3 candidate payload.

    Accepts either:
    - An envelope dict with ``as_of`` and ``candidates`` (plus optional
      ``execution_allowed: false`` and ``synthetic: true``), or
    - A non-empty top-level list of candidate dicts.
    """
    if not isinstance(payload, (dict, list)):
        raise QarAdapterError("QAR payload must be a JSON object or a non-empty list of candidates")

    _check_forbidden_keys(payload)

    top_as_of_date: date | None = None
    top_synthetic = False
    if isinstance(payload, dict):
        if "execution_allowed" in payload and payload["execution_allowed"] is not False:
            raise QarAdapterError("execution_allowed must be boolean false")
        if "synthetic" in payload:
            if not isinstance(payload["synthetic"], bool):
                raise QarAdapterError("synthetic must be a boolean when present")
            top_synthetic = payload["synthetic"]
        if "as_of" not in payload:
            raise QarAdapterError("missing required top-level field: as_of")
        top_as_of_date, _ = _parse_as_of(payload["as_of"], "as_of")
        raw_candidates = payload.get("candidates")
        if not isinstance(raw_candidates, list) or not raw_candidates:
            raise QarAdapterError("candidates must be a non-empty list")
    else:
        raw_candidates = payload
        if not raw_candidates:
            raise QarAdapterError("candidates must be a non-empty list")

    if len(raw_candidates) > 3:
        raise QarAdapterError("candidates must contain at most 3 top-3 entries")

    seen_instruments: set[str] = set()
    seen_ranks: set[int] = set()
    normalized_candidates: list[dict[str, Any]] = []
    any_synthetic = top_synthetic

    for index, raw in enumerate(raw_candidates):
        prefix = f"candidates[{index}]"
        if not isinstance(raw, dict):
            raise QarAdapterError(f"{prefix} must be an object")

        if "execution_allowed" in raw and raw["execution_allowed"] is not False:
            raise QarAdapterError(f"{prefix}.execution_allowed must be boolean false")

        for field in REQUIRED_CANDIDATE_FIELDS:
            if field not in raw:
                raise QarAdapterError(f"{prefix} missing required field: {field}")

        cand_date, cand_as_of_iso = _parse_as_of(raw["as_of"], f"{prefix}.as_of")

        ticker = raw["ticker"]
        if not isinstance(ticker, str) or not ticker.strip():
            raise QarAdapterError(f"{prefix}.ticker must be a non-empty string")
        ticker_norm = ticker.strip().upper()

        exchange = raw["exchange"]
        if not isinstance(exchange, str) or not exchange.strip():
            raise QarAdapterError(f"{prefix}.exchange must be a non-empty string")
        exchange_norm = exchange.strip().upper()

        inst_id = instrument_id(ticker_norm, exchange_norm)
        if inst_id in seen_instruments:
            raise QarAdapterError(f"duplicate candidate instrument: {inst_id}")
        seen_instruments.add(inst_id)

        rank = raw["rank"]
        if isinstance(rank, bool) or not isinstance(rank, int) or not (1 <= rank <= 3):
            raise QarAdapterError(f"{prefix}.rank must be an integer between 1 and 3")
        if rank in seen_ranks:
            raise QarAdapterError(f"duplicate candidate rank: {rank}")
        seen_ranks.add(rank)

        reason = raw["reason"]
        if not isinstance(reason, str) or not reason.strip():
            raise QarAdapterError(f"{prefix}.reason must be a non-empty string")
        reason_norm = reason.strip()

        cand_synthetic = top_synthetic
        if "synthetic" in raw:
            if not isinstance(raw["synthetic"], bool):
                raise QarAdapterError(f"{prefix}.synthetic must be a boolean when present")
            cand_synthetic = cand_synthetic or raw["synthetic"]
            any_synthetic = any_synthetic or raw["synthetic"]

        effective_hosts = (
            DEFAULT_ALLOWED_REPORT_HOSTS | SYNTHETIC_REPORT_HOSTS
            if cand_synthetic
            else DEFAULT_ALLOWED_REPORT_HOSTS
        )
        report_url = raw["report_url"]
        if not _https_url(report_url, allowed_hosts=effective_hosts):
            raise QarAdapterError(f"{prefix}.report_url must be an approved https QAR URL")

        normalized_candidates.append(
            {
                "as_of": cand_date.isoformat(),
                "as_of_utc": cand_as_of_iso,
                "ticker": ticker_norm,
                "exchange": exchange_norm,
                "instrument_id": inst_id,
                "rank": rank,
                "reason": reason_norm,
                "report_url": report_url,
                "execution_allowed": False,
                "synthetic": cand_synthetic,
            }
        )

    normalized_candidates.sort(key=lambda item: (item["rank"], item["instrument_id"]))
    resolved_top_as_of = (
        top_as_of_date.isoformat()
        if top_as_of_date is not None
        else max(item["as_of"] for item in normalized_candidates)
    )
    return resolved_top_as_of, normalized_candidates, any_synthetic


def build_skill_checklist(candidate: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Map a normalized QAR candidate onto the ordered IRA research skill workflow."""
    ticker = candidate["ticker"]
    exchange = candidate["exchange"]
    inst_id = candidate["instrument_id"]
    as_of = candidate["as_of"]
    rank = candidate["rank"]
    reason = candidate["reason"]
    report_url = candidate["report_url"]

    return [
        {
            "skill": "fact-check",
            "objective": (
                f"Verify QAR rank #{rank} screening rationale for {inst_id} against primary "
                "issuer, SEC, or exchange sources rather than treating the QAR report as primary evidence."
            ),
            "prompts": [
                f"Treat QAR report ({report_url}) and reason ({reason!r}) strictly as secondary intake context.",
                f"Retrieve exact HTTPS primary-source URLs for {inst_id} as of {as_of} with distinct published and retrieved timestamps.",
            ],
            "abstain_rule": (
                "If primary sources are unavailable or blocked, keep evidence_state='abstain' "
                "(or 'unavailable'/'blocked') and note that missing sources are not proof that no news exists (不能证明没有新闻)."
            ),
        },
        {
            "skill": "etf-analysis",
            "objective": (
                f"Verify official issuer expense ratio and same-day constituent weight overlap for {inst_id}."
            ),
            "prompts": [
                f"Issuer expense ratio check: confirm current net and gross expense ratio from the official {ticker} prospectus or issuer fact sheet with exact HTTPS URL.",
                f"Same-day constituent overlap check: compare {ticker} top holdings and sector weights on {as_of} against peer/benchmark ETFs to identify unintended concentration.",
            ],
            "abstain_rule": (
                "Never estimate or fabricate expense ratios or constituent weights; abstain if official issuer disclosures cannot be retrieved."
            ),
        },
        {
            "skill": "catalyst-calendar",
            "objective": (
                f"Check official catalyst calendars for upcoming events affecting {inst_id} after {as_of}."
            ),
            "prompts": [
                f"Official catalyst calendar check: verify index rebalance dates, distribution schedules, macro releases (FOMC/CPI), regulatory dates, and major-constituent earnings dates for {ticker}.",
            ],
            "abstain_rule": (
                "An empty or incomplete search is not proof that no catalyst exists; keep evidence_state='abstain' until official calendars are checked."
            ),
        },
        {
            "skill": "bear-case",
            "objective": (
                f"Articulate the strongest bear case and explicit invalidation criteria for {inst_id}."
            ),
            "prompts": [
                f"Strongest bear case: identify structural headwinds, fee/tracking drag, crowding, or regime-reversal risks that challenge {reason!r}.",
                "Invalidation criteria: state concrete, observable primary-source conditions that would refute the QAR screening rationale.",
            ],
            "abstain_rule": (
                "Record unresolved counter-evidence in counter_evidence; never mark a card 'supported' while material counter-evidence remains unresolved."
            ),
        },
        {
            "skill": "adversarial-review",
            "objective": (
                f"Run an independent adversarial review of the {inst_id} research card before human review."
            ),
            "prompts": [
                "Confirm execution_allowed remains false with zero order, account, broker, or position-sizing recommendations.",
                "Verify every quantitative figure cites an exact HTTPS primary URL with published_at <= retrieved_at, or remains omitted.",
            ],
            "abstain_rule": (
                "Default to evidence_state='abstain' whenever primary sources are missing, stale, or contradicted; never fabricate primary sources."
            ),
        },
    ]


def build_intake_card(
    candidate: Mapping[str, Any],
    *,
    review_days: int = DEFAULT_REVIEW_DAYS,
    retrieved_at: str | None = None,
) -> dict[str, Any]:
    """Build a valid ``ira.card`` abstain/intake research card skeleton for one QAR candidate."""
    if isinstance(review_days, bool) or not isinstance(review_days, int) or review_days < 0:
        raise QarAdapterError("review_days must be a non-negative integer")

    as_of_utc = candidate["as_of_utc"]
    as_of_dt = datetime.fromisoformat(as_of_utc.replace("Z", "+00:00"))
    if retrieved_at is not None:
        _, retrieved_at_utc = _parse_as_of(retrieved_at, "retrieved_at")
    else:
        retrieved_at_utc = as_of_utc
    retrieved_dt = datetime.fromisoformat(retrieved_at_utc.replace("Z", "+00:00"))
    card_as_of_dt = max(as_of_dt, retrieved_dt)
    card_as_of_utc = card_as_of_dt.isoformat().replace("+00:00", "Z")
    ticker = candidate["ticker"]
    exchange = candidate["exchange"]
    inst_id = candidate["instrument_id"]
    rank = candidate["rank"]
    reason = candidate["reason"]
    report_url = candidate["report_url"]
    try:
        next_review = (card_as_of_dt.date() + timedelta(days=review_days)).isoformat()
    except OverflowError as exc:
        raise QarAdapterError("next_review date out of supported range") from exc

    card: dict[str, Any] = {
        "as_of": card_as_of_utc,
        "source_times": [
            {
                "role": "retrieved",
                "at": retrieved_at_utc,
                "url": report_url,
            }
        ],
        "ticker": ticker,
        "exchange": exchange,
        "claim": (
            f"QAR rank #{rank} intake scaffold for {inst_id}: {reason} "
            "(secondary quantitative screening context only; primary-source verification pending)."
        ),
        "evidence_state": "abstain",
        "primary_evidence": [],
        "counter_evidence": [],
        "confidence_reason": (
            f"Abstaining at QAR intake stage (secondary report {report_url}; "
            "source_times records offline intake metadata rather than a live fetch); "
            "no primary issuer, filing, or regulatory sources have been retrieved yet, "
            "and execution_allowed is fixed false."
        ),
        "missing_data": [
            "Primary sources have not been retrieved yet; missing primary evidence is not proof that no news exists (不能证明没有新闻).",
            "Official issuer expense ratio and fact sheet (etf-analysis).",
            "Same-day constituent weight overlap against benchmark and peer ETFs (etf-analysis).",
            "Official catalyst calendar and rebalance/earnings schedule (catalyst-calendar).",
            "Strongest bear case and primary-source invalidation evidence (bear-case / adversarial-review).",
        ],
        "invalidation": (
            f"Primary issuer filings, official expense/holdings disclosures, or regulatory/catalyst "
            f"records contradict the QAR rank #{rank} screening rationale ({reason}) or expose unresolved adverse risks."
        ),
        "next_review": next_review,
        "execution_allowed": False,
    }
    if candidate.get("synthetic") is True:
        card["synthetic"] = True

    errors = validate_card(card)
    if errors:
        raise QarAdapterError(f"generated intake card failed validation: {'; '.join(errors)}")
    return card


def adapt_qar_candidates(
    payload: Any,
    *,
    review_days: int = DEFAULT_REVIEW_DAYS,
    retrieved_at: str | None = None,
) -> dict[str, Any]:
    """Validate QAR top-3 candidates and produce deterministic research-intake scaffolds."""
    top_as_of, candidates, is_synthetic = validate_qar_payload(payload)
    items: list[dict[str, Any]] = []
    for candidate in candidates:
        card = build_intake_card(
            candidate,
            review_days=review_days,
            retrieved_at=retrieved_at,
        )
        checklist = build_skill_checklist(candidate)
        public_candidate = {
            "as_of": candidate["as_of"],
            "ticker": candidate["ticker"],
            "exchange": candidate["exchange"],
            "instrument_id": candidate["instrument_id"],
            "rank": candidate["rank"],
            "reason": candidate["reason"],
            "report_url": candidate["report_url"],
            "execution_allowed": False,
        }
        if candidate.get("synthetic") is True:
            public_candidate["synthetic"] = True
        items.append(
            {
                "candidate": public_candidate,
                "research_card": card,
                "skill_checklist": checklist,
            }
        )

    bundle: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "as_of": top_as_of,
        "execution_allowed": False,
        "skill_workflow": list(SKILL_WORKFLOW_ORDER),
        "items": items,
    }
    if is_synthetic:
        bundle["synthetic"] = True
    return bundle


def _card_filename(candidate: Mapping[str, Any]) -> str:
    raw = f"rank-{candidate['rank']}-{candidate['ticker']}-{candidate['exchange']}.card.json"
    return _FILENAME_SAFE.sub("_", raw)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for converting QAR top-3 JSON into IRA abstain research cards and checklists."""
    parser = argparse.ArgumentParser(
        description=(
            "Convert QAR weekly top-3 candidate JSON into validated IRA abstain research "
            "card skeletons and structured skill checklists (execution_allowed=false)."
        )
    )
    parser.add_argument("input_path", help="Path to QAR top-3 candidates JSON file")
    parser.add_argument(
        "--output",
        help="Destination path for the full intake bundle JSON. Prints JSON to stdout when omitted.",
    )
    parser.add_argument(
        "--cards-dir",
        help="Optional directory to write individual validated ResearchCard JSON files.",
    )
    parser.add_argument(
        "--review-days",
        type=int,
        default=DEFAULT_REVIEW_DAYS,
        help=f"Days after as_of for card next_review (default: {DEFAULT_REVIEW_DAYS}).",
    )
    args = parser.parse_args(argv)

    input_file = Path(args.input_path)
    try:
        payload = json.loads(input_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        print(f"FAIL {input_file}: unable to parse JSON ({exc})", file=sys.stderr)
        return 1

    try:
        bundle = adapt_qar_candidates(payload, review_days=args.review_days)
    except QarAdapterError as exc:
        print(f"FAIL {input_file}: {exc}", file=sys.stderr)
        return 1

    if args.cards_dir:
        cards_dir = Path(args.cards_dir)
        cards_dir.mkdir(parents=True, exist_ok=True)
        for stale in cards_dir.glob("rank-*.card.json"):
            stale.unlink()
        for item in bundle["items"]:
            card_path = cards_dir / _card_filename(item["candidate"])
            card_path.write_text(
                json.dumps(item["research_card"], indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )

    rendered = json.dumps(bundle, indent=2, ensure_ascii=False) + "\n"
    if args.output:
        output_path = Path(args.output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(rendered, encoding="utf-8")
        print(f"Wrote QAR intake bundle ({len(bundle['items'])} candidates) to {output_path}")
    else:
        sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
