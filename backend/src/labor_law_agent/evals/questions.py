"""The eval questions (``backend/evals/labor_law_questions.json``) and their typed model."""

from __future__ import annotations

from decimal import Decimal
from enum import StrEnum
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from labor_law_agent.calculator import EndOfServiceRequest


class QuestionType(StrEnum):
    LOOKUP = "lookup"
    MULTI_ARTICLE = "multi_article"
    CALCULATOR = "calculator"
    FOLLOW_UP = "follow_up"
    OUT_OF_SCOPE = "out_of_scope"
    LAW_IS_SILENT = "law_is_silent"


class ExpectedCalculation(EndOfServiceRequest):
    """The calculator inputs the agent should pass, and the award it should report."""

    amount_sar: Decimal

    def request(self) -> EndOfServiceRequest:
        return EndOfServiceRequest.model_validate(self.model_dump(exclude={"amount_sar"}))


class EvalQuestion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    type: QuestionType
    language: Literal["ar", "en"]
    turns: list[str] = Field(min_length=1)  # user messages in order; the last one is scored
    reference_answer: str
    expected_articles: list[int]  # empty: the answer should not rest on any article
    expected_calculation: ExpectedCalculation | None = None


def load_questions(path: Path) -> list[EvalQuestion]:
    questions = TypeAdapter(list[EvalQuestion]).validate_json(path.read_bytes())
    ids = [q.id for q in questions]
    if len(set(ids)) != len(ids):
        raise ValueError(f"duplicate question ids in {path}")
    return questions
