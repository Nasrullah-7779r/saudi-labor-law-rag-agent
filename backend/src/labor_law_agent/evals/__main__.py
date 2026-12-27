"""CLI.

``python -m labor_law_agent.evals run --model haiku --output-dir out``
    Asks every question, scores the answers and writes ``report.md``, ``summary.json``,
    ``answers.json`` and ``hand_check.csv``.
    Env: ``LANGSMITH_API_KEY``, ``PINECONE_INDEX_NAME``, ``PINECONE_API_KEY_SECRET_ID``, AWS
    credentials/region from the standard chain. Costs real money (see the README).

``python -m labor_law_agent.evals agreement --hand-check hand_check.csv --answers answers.json``
    Compares the owner's verdicts with the judge's. No model calls.
"""

from __future__ import annotations

import argparse
import asyncio
import os
from datetime import UTC, datetime
from pathlib import Path

import boto3
from langchain.chat_models import init_chat_model
from langgraph.checkpoint.memory import InMemorySaver
from langsmith import Client
from pydantic import TypeAdapter

from labor_law_agent.agent import build_agent
from labor_law_agent.evals.langsmith_experiment import run_experiment
from labor_law_agent.evals.questions import load_questions
from labor_law_agent.evals.report import (
    EvalSummary,
    ScoredAnswer,
    hand_check_csv,
    judge_agreement,
    render_markdown,
    summarize,
)
from labor_law_agent.pinecone_retriever import open_pinecone_law_retriever

AGENT_MODEL_IDS = {
    "haiku": "us.anthropic.claude-haiku-4-5-20251001-v1:0",  # the live chat model
    "sonnet": "us.anthropic.claude-sonnet-4-6",
}
JUDGE_MODEL_ID = "us.anthropic.claude-opus-4-6-v1"
AGENT_MAX_OUTPUT_TOKENS = 1024  # keep in sync with infra chat_max_output_tokens
JUDGE_MAX_OUTPUT_TOKENS = 1024
EVALS_DIR = Path("evals")  # relative to backend/
SCORED_ANSWERS = TypeAdapter(list[ScoredAnswer])


async def _run(model_id: str, output_dir: Path) -> None:
    questions = load_questions(EVALS_DIR / "labor_law_questions.json")
    pinecone_api_key = boto3.client("secretsmanager").get_secret_value(
        SecretId=os.environ["PINECONE_API_KEY_SECRET_ID"]
    )["SecretString"]
    retriever = open_pinecone_law_retriever(pinecone_api_key, os.environ["PINECONE_INDEX_NAME"])
    agent = build_agent(
        init_chat_model(
            model_id, model_provider="bedrock_converse", max_tokens=AGENT_MAX_OUTPUT_TOKENS
        ),
        retriever,
        InMemorySaver(),
    )
    judge_model = init_chat_model(
        JUDGE_MODEL_ID,
        model_provider="bedrock_converse",
        max_tokens=JUDGE_MAX_OUTPUT_TOKENS,
        temperature=0,
    )
    answers = await run_experiment(
        Client(), agent, judge_model, questions, model_id=model_id, judge_model_id=JUDGE_MODEL_ID
    )
    summary = summarize(
        answers,
        model_id=model_id,
        judge_model_id=JUDGE_MODEL_ID,
        date=datetime.now(UTC).date().isoformat(),
    )
    baseline_path = EVALS_DIR / "baseline.json"
    baseline = (
        EvalSummary.model_validate_json(baseline_path.read_bytes())
        if baseline_path.exists()
        else None
    )
    output_dir.mkdir(parents=True, exist_ok=True)
    report = render_markdown(summary, answers, baseline)
    (output_dir / "report.md").write_text(report, encoding="utf-8")
    (output_dir / "summary.json").write_text(summary.model_dump_json(indent=2) + "\n")
    (output_dir / "answers.json").write_bytes(SCORED_ANSWERS.dump_json(answers, indent=2))
    # utf-8-sig: Excel needs the BOM to show Arabic.
    (output_dir / "hand_check.csv").write_text(
        hand_check_csv(answers), encoding="utf-8-sig", newline=""
    )
    # Not printed: the owner fills in hand_check.csv before seeing any score.
    print(f"Results written to {output_dir}")
    if summary.errors:
        raise SystemExit(f"{summary.errors} question(s) could not be fully scored")


def _print_agreement(hand_check: Path, answers: Path) -> None:
    with hand_check.open(encoding="utf-8-sig", newline="") as f:
        result = judge_agreement(f.read(), SCORED_ANSWERS.validate_json(answers.read_bytes()))
    print(f"Judge agreed with the owner on {result.agreed} of {result.checked} answers.")
    for question_id in result.disagreements:
        print(f"- disagreed: {question_id}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Eval suite for the labor-law agent.")
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run")
    run.add_argument("--model", choices=sorted(AGENT_MODEL_IDS), default="haiku")
    run.add_argument("--output-dir", type=Path, required=True)
    agreement = commands.add_parser("agreement")
    agreement.add_argument("--hand-check", type=Path, required=True)
    agreement.add_argument("--answers", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "run":
        asyncio.run(_run(AGENT_MODEL_IDS[args.model], args.output_dir))
    else:
        _print_agreement(args.hand_check, args.answers)


if __name__ == "__main__":
    main()
