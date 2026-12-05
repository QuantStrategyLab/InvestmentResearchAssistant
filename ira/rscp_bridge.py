"""Read-only compiler from human-reviewed ResearchCard files to RSCP v2 shadow signals.

Emits a ResearchSignalContextPipelines-compatible `latest_signal.json` +
`latest_signal.manifest.json` pair strictly in shadow mode (`execution_allowed=false`,
`portfolio_allocation_allowed=false`). Every input card must pass `validate_card`
before compilation.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Any, Mapping, Sequence

from ira.card import validate_card

ALLOWED_REGIMES = frozenset({"risk_on", "risk_off", "neutral", "mixed", "unknown"})
ALLOWED_BIASES = frozenset({"positive", "negative", "neutral", "watch", "avoid"})
COMMIT_SHA_PATTERN = re.compile(r"^[0-9a-f]{40}$")
RSCP_REPOSITORY = "QuantStrategyLab/ResearchSignalContextPipelines"
RSCP_ARTIFACT_PATH = "data/output/latest_signal.json"
DEFAULT_EXPIRY_DAYS = 35


class BridgeCompilationError(ValueError):
    """Raised when cards or compilation metadata fail contract checks."""


def _parse_iso_date(value: str, label: str) -> dt.date:
    try:
        return dt.date.fromisoformat(value.strip())
    except ValueError as exc:
        raise BridgeCompilationError(f"{label} must be an ISO date YYYY-MM-DD") from exc


def _normalize_utc_iso(value: str | dt.datetime) -> str:
    if isinstance(value, dt.datetime):
        parsed = value
    else:
        text = value.strip()
        parsed = dt.datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise BridgeCompilationError("generated_at must include a timezone")
    return parsed.astimezone(dt.timezone.utc).isoformat().replace("+00:00", "Z")


def compile_rscp_signal_pair(
    cards: Sequence[Mapping[str, Any]],
    *,
    as_of: str,
    generated_at: str | dt.datetime,
    producer_commit_sha: str,
    symbol_biases: Mapping[str, str] | None = None,
    regime: str = "neutral",
    expiry_days: int = DEFAULT_EXPIRY_DAYS,
    model_version: str = "ira-human-reviewed-v1",
    scoring_version: str = "ira-bridge-v1",
) -> tuple[dict[str, Any], dict[str, Any], bytes, bytes]:
    """Compile validated human-reviewed ResearchCards into a v2 RSCP signal + manifest pair."""
    if not cards:
        raise BridgeCompilationError("at least one validated research card is required")
    as_of_date = _parse_iso_date(as_of, "as_of")
    generated_iso = _normalize_utc_iso(generated_at)
    if regime not in ALLOWED_REGIMES:
        raise BridgeCompilationError(f"unsupported regime: {regime}")
    if not COMMIT_SHA_PATTERN.fullmatch(producer_commit_sha):
        raise BridgeCompilationError("producer_commit_sha must be a 40-char lowercase hex SHA")
    if expiry_days < 1 or expiry_days > 90:
        raise BridgeCompilationError("expiry_days must be between 1 and 90")

    requested_biases = {str(k).strip().upper(): str(v).strip().lower() for k, v in (symbol_biases or {}).items()}
    for sym, bias in requested_biases.items():
        if bias not in ALLOWED_BIASES:
            raise BridgeCompilationError(f"unsupported bias {bias!r} for {sym}")

    validated_cards: list[Mapping[str, Any]] = []
    for index, card in enumerate(cards):
        errors = validate_card(card)
        if errors:
            raise BridgeCompilationError(f"card[{index}] failed validation: {'; '.join(errors)}")
        if card["execution_allowed"] is not False:
            raise BridgeCompilationError(f"card[{index}] violates execution_allowed=false")
        validated_cards.append(card)

    universe: list[str] = []
    candidate_bias: dict[str, dict[str, Any]] = {}
    sources: list[str] = []
    data_gaps: list[str] = []
    risk_flags: list[str] = []
    supported_count = 0

    for card in validated_cards:
        ticker = str(card["ticker"]).strip().upper()
        if ticker not in universe:
            universe.append(ticker)
        state = str(card["evidence_state"])
        requested = requested_biases.get(ticker)

        if state == "supported":
            supported_count += 1
            bias_value = requested or "positive"
            confidence = 0.65
        elif state == "contradicted":
            bias_value = "avoid" if requested in {None, "avoid", "negative"} else "watch"
            confidence = 0.35
            risk_flags.append(f"{ticker.lower()}_evidence_contradicted")
        else:
            if requested in {"positive", "negative"}:
                raise BridgeCompilationError(
                    f"{ticker} has evidence_state={state!r} and cannot carry directional bias {requested!r}"
                )
            bias_value = requested or "watch"
            confidence = 0.25
            data_gaps.append(f"{ticker}: evidence_state={state}")

        for item in card.get("missing_data", []):
            if isinstance(item, str) and item.strip():
                data_gaps.append(f"{ticker}: {item.strip()}")
        for ev in card.get("primary_evidence", []):
            url = str(ev.get("url", "")).strip()
            if url and url not in sources:
                sources.append(url)

        candidate_bias[ticker] = {
            "bias": bias_value,
            "confidence": confidence,
            "rationale": str(card["claim"]).strip(),
            "horizon": "1-3 years",
            "risk_flags": [f"invalidation:{str(card['invalidation']).strip()[:120]}"],
            "linked_themes": [],
        }

    if not sources:
        sources = ["https://github.com/QuantStrategyLab/InvestmentResearchAssistant"]

    overall_confidence = round(0.25 + 0.50 * (supported_count / len(validated_cards)), 3)
    expires_at = (as_of_date + dt.timedelta(days=expiry_days)).isoformat()

    signal: dict[str, Any] = {
        "schema_version": "2",
        "model_version": model_version,
        "scoring_version": scoring_version,
        "as_of": as_of_date.isoformat(),
        "generated_at": generated_iso,
        "expires_at": expires_at,
        "mode": "shadow",
        "horizon": "1-3 years",
        "universe": sorted(universe),
        "regime": regime,
        "risk_flags": sorted(dict.fromkeys(risk_flags)),
        "candidate_bias": candidate_bias,
        "symbol_bias": dict(candidate_bias),
        "confidence": overall_confidence,
        "evidence": {
            "sources": sources,
            "summary": (
                f"Compiled from {len(validated_cards)} human-reviewed InvestmentResearchAssistant "
                f"research cards ({supported_count} supported); shadow-only."
            ),
            "data_gaps": list(dict.fromkeys(data_gaps)),
        },
        "policy": {
            "execution_allowed": False,
            "portfolio_allocation_allowed": False,
            "downstream_use": "research_shadow_only",
        },
    }

    signal_bytes = (json.dumps(signal, indent=2, sort_keys=False, ensure_ascii=False) + "\n").encode("utf-8")
    signal_sha256 = hashlib.sha256(signal_bytes).hexdigest()
    cards_canonical = json.dumps(validated_cards, sort_keys=True, ensure_ascii=False).encode("utf-8")
    input_digest = f"sha256:{hashlib.sha256(cards_canonical).hexdigest()}"

    manifest: dict[str, Any] = {
        "manifest_type": "research_signal_context",
        "schema_version": 2,
        "artifact": {
            "path": RSCP_ARTIFACT_PATH,
            "sha256": signal_sha256,
        },
        "as_of": signal["as_of"],
        "generated_at": signal["generated_at"],
        "expires_at": signal["expires_at"],
        "mode": "shadow",
        "producer": {
            "repository": RSCP_REPOSITORY,
            "commit_sha": producer_commit_sha,
        },
        "input_digest": input_digest,
        "policy": {
            "execution_allowed": False,
        },
    }
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=False, ensure_ascii=False) + "\n").encode("utf-8")
    return signal, manifest, signal_bytes, manifest_bytes


def _parse_bias_overrides(items: Sequence[str]) -> dict[str, str]:
    result: dict[str, str] = {}
    for raw in items:
        if "=" not in raw:
            raise BridgeCompilationError(f"invalid --bias format {raw!r}; expected SYMBOL=BIAS")
        symbol, bias = raw.split("=", 1)
        result[symbol.strip().upper()] = bias.strip().lower()
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compile validated ResearchCard JSON files into RSCP v2 latest_signal.json + manifest."
    )
    parser.add_argument("cards", nargs="+", help="One or more ResearchCard JSON files")
    parser.add_argument("--as-of", required=True, help="Signal as_of date (YYYY-MM-DD)")
    parser.add_argument("--generated-at", help="Optional UTC ISO-8601 timestamp (defaults to now UTC)")
    parser.add_argument("--producer-commit-sha", required=True, help="40-hex RSCP producer commit SHA")
    parser.add_argument("--regime", default="neutral", choices=sorted(ALLOWED_REGIMES))
    parser.add_argument("--expiry-days", type=int, default=DEFAULT_EXPIRY_DAYS)
    parser.add_argument("--bias", action="append", default=[], help="Optional SYMBOL=BIAS override (repeatable)")
    parser.add_argument("--output-dir", required=True, help="Output directory for latest_signal.json and manifest")
    args = parser.parse_args(argv)

    loaded_cards: list[dict[str, Any]] = []
    for raw_path in args.cards:
        loaded_cards.append(json.loads(Path(raw_path).read_text(encoding="utf-8")))

    generated_at = args.generated_at or dt.datetime.now(dt.timezone.utc)
    _, _, signal_bytes, manifest_bytes = compile_rscp_signal_pair(
        loaded_cards,
        as_of=args.as_of,
        generated_at=generated_at,
        producer_commit_sha=args.producer_commit_sha,
        symbol_biases=_parse_bias_overrides(args.bias),
        regime=args.regime,
        expiry_days=args.expiry_days,
    )

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    signal_path = out_dir / "latest_signal.json"
    manifest_path = out_dir / "latest_signal.manifest.json"
    signal_path.write_bytes(signal_bytes)
    manifest_path.write_bytes(manifest_bytes)
    print(f"Wrote RSCP v2 shadow signal pair to {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
