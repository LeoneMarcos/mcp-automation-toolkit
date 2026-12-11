"""Render an issue snapshot as a Markdown or JSON brief."""

import argparse
import asyncio
import sys
from contextlib import nullcontext
from pathlib import Path

import httpx
from dotenv import load_dotenv

from .agent import leaf_errors, triage
from .domain import Report, load_snapshot
from .model import open_model
from .store import PostgresSource, Source, database_url_from_env
from .trace import ToolTrace, open_trace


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


def validated(snapshot: Path) -> Path:
    load_snapshot(snapshot)
    return snapshot


async def run(args: argparse.Namespace, trace: ToolTrace | None) -> Report:
    # Validate before launching the MCP child so input errors are legible.
    source: Source = (
        PostgresSource(database_url_from_env()) if args.postgres else validated(args.snapshot)
    )
    if args.backend == "ollama":
        load_dotenv(Path.cwd() / ".env")
    async with open_model(args.backend) as model:
        return await triage(source, model, trace=trace)


def error_detail(error: BaseException) -> str:
    return "; ".join(str(leaf) for leaf in leaf_errors(error))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path, nargs="?", help="Local issue snapshot in JSON.")
    parser.add_argument(
        "--postgres", action="store_true", help="Read issues from $ISSUE_BRIEF_DATABASE_URL."
    )
    parser.add_argument("--backend", choices=("offline", "ollama"), default="offline")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    parser.add_argument("--trace", type=Path, metavar="PATH", help="Write a new local JSONL trace.")
    args = parser.parse_args()
    if (args.snapshot is None) == (not args.postgres):
        parser.error("give either a snapshot file or --postgres")
    try:
        with open_trace(args.trace) if args.trace is not None else nullcontext() as trace:
            report = asyncio.run(run(args, trace))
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
