"""Compile a clean, single-file Grok Bot prompt pack from repository adapters and skills.

Vendored files under `third_party/` remain unmodified on disk. During bundle
generation, any upstream sections referencing order placement, broker execution,
position sizing, or third-party execution terminals are stripped so the compiled
Grok Bot instructions strictly enforce `execution_allowed: false`.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]

ADAPTER_ORDER = (
    "adapters/research-only.md",
    "adapters/simplified-chinese.md",
    "adapters/research-card.md",
)

LOCAL_SKILL_ORDER = (
    "skills/us-equity-research/SKILL.md",
    "skills/x-topic-discovery/SKILL.md",
)

_FORBIDDEN_LINE_PATTERNS = (
    re.compile(r"\bfirstmate\b", re.IGNORECASE),
    re.compile(r"\b(?:place|submit|execute)\s+(?:an?\s+)?(?:order|trade)\b", re.IGNORECASE),
    re.compile(r"\bposition\s+siz(?:e|ing)\b", re.IGNORECASE),
    re.compile(r"\bstop[- ]loss\b", re.IGNORECASE),
    re.compile(r"\btake[- ]profit\b", re.IGNORECASE),
    re.compile(r"\btarget_shares\b", re.IGNORECASE),
    re.compile(r"\blimit_price\b", re.IGNORECASE),
)


def strip_frontmatter(text: str) -> str:
    """Remove leading YAML frontmatter block if present."""
    if not text.startswith("---\n"):
        return text.strip()
    end = text.find("\n---\n", 4)
    if end == -1:
        return text.strip()
    return text[end + 5 :].strip()


def sanitize_upstream_markdown(text: str) -> str:
    """Filter out lines containing forbidden execution/position/terminal instructions."""
    cleaned_lines: list[str] = []
    for line in strip_frontmatter(text).splitlines():
        if any(pattern.search(line) for pattern in _FORBIDDEN_LINE_PATTERNS):
            continue
        cleaned_lines.append(line)
    return "\n".join(cleaned_lines).strip()


def discover_third_party_skills(repo_root: Path) -> list[Path]:
    third_party = repo_root / "third_party"
    if not third_party.is_dir():
        return []
    return sorted(third_party.rglob("SKILL.md"))


def compile_grok_bot_bundle(repo_root: Path = ROOT, *, include_third_party: bool = True) -> str:
    """Compile adapters, local skills, and optional sanitized third-party skill sections."""
    sections: list[str] = [
        "# InvestmentResearchAssistant — Grok Bot Prompt Pack",
        "",
        "> Hard boundary: `execution_allowed` is strictly `false`. Research-only analysis; no order, account, broker, or position-sizing output.",
    ]

    for rel in ADAPTER_ORDER:
        path = repo_root / rel
        if not path.is_file():
            raise FileNotFoundError(f"required adapter missing: {rel}")
        sections.extend(["", f"## Adapter: `{rel}`", "", strip_frontmatter(path.read_text(encoding="utf-8"))])

    for rel in LOCAL_SKILL_ORDER:
        path = repo_root / rel
        if not path.is_file():
            raise FileNotFoundError(f"required skill missing: {rel}")
        sections.extend(["", f"## Local Skill: `{rel}`", "", strip_frontmatter(path.read_text(encoding="utf-8"))])

    if include_third_party:
        for skill_path in discover_third_party_skills(repo_root):
            rel = skill_path.relative_to(repo_root).as_posix()
            sanitized = sanitize_upstream_markdown(skill_path.read_text(encoding="utf-8"))
            if not sanitized:
                continue
            sections.extend(
                [
                    "",
                    f"## Sanitized Upstream Reference: `{rel}`",
                    "",
                    sanitized,
                ]
            )

    return "\n".join(sections).rstrip() + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compile a single clean Grok Bot prompt pack.")
    parser.add_argument(
        "--output",
        help="Destination markdown file path. Prints to stdout when omitted.",
    )
    parser.add_argument(
        "--no-third-party",
        action="store_true",
        help="Include only repository adapters and local skills.",
    )
    args = parser.parse_args(argv)

    bundle = compile_grok_bot_bundle(ROOT, include_third_party=not args.no_third_party)
    if args.output:
        output_path = Path(args.output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(bundle, encoding="utf-8")
        print(f"Wrote Grok Bot prompt pack ({len(bundle)} chars) to {output_path}")
    else:
        sys.stdout.write(bundle)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
