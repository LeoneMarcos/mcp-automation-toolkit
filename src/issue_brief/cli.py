"""Render an issue snapshot as a Markdown or JSON brief."""

import argparse
import asyncio
import os
import sys
from pathlib import Path

import httpx
from dotenv import load_dotenv

from .agent import triage
from .domain import Report, load_snapshot
from .model import OfflineModel, OllamaModel


def line(text: str) -> str:
    # Keep untrusted text inside a field, not in Markdown headings or HTML.
    text = " ".join(text.split())
    special = set("\\`*_{}[]<>()#+!|&~")
    return "".join(f"\\{char}" if char in special else char for char in text)


def render(report: Report, backend: str) -> str:
    items = ["# Issue triage", "", f"Mode: {backend}", ""]
    if not report.recommendations:
        items.append("No open issues recommended.")
    for card in report.recommendations:
        items.extend(
            [
                f"## #{card.issue_id} · {card.priority}",
                f"- Summary: {line(card.summary)}",
                f"- Evidence (#{card.issue_id}): {line(card.evidence)}",
                f"- Next step: {line(card.next_step)}",
                "",
            ]
        )
    return "\n".join(items).rstrip()


async def run(args: argparse.Namespace) -> Report:
    # Validate before launching the MCP child so input errors are legible.
    load_snapshot(args.snapshot)
    if args.backend == "offline":
        return await triage(args.snapshot, OfflineModel())
    load_dotenv(Path.cwd() / ".env")
    async with httpx.AsyncClient(timeout=120, trust_env=False, follow_redirects=False) as http:
        model = OllamaModel(
            http,
            os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434"),
            os.environ.get("OLLAMA_MODEL", "qwen3:4b"),
        )
        return await triage(args.snapshot, model)


def error_detail(error: BaseException) -> str:
    if isinstance(error, BaseExceptionGroup):
        return "; ".join(error_detail(item) for item in error.exceptions)
    return str(error)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path, help="Local issue snapshot in JSON.")
    parser.add_argument("--backend", choices=("offline", "ollama"), default="offline")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    args = parser.parse_args()
    try:
        report = asyncio.run(run(args))
    except httpx.HTTPError as error:
        print(
            f"Ollama request failed ({error}); check the local server and model.", file=sys.stderr
        )
        raise SystemExit(1) from None
    except Exception as error:
        print(f"Triage failed: {error_detail(error)}", file=sys.stderr)
        raise SystemExit(1) from None
    print(
        report.model_dump_json(indent=2) if args.format == "json" else render(report, args.backend)
    )


if __name__ == "__main__":
    main()
