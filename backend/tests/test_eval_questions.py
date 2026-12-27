"""The committed eval question set and its loader."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import pytest

from labor_law_agent.calculator import calculate_end_of_service
from labor_law_agent.evals.questions import QuestionType, load_questions

QUESTIONS_FILE = Path(__file__).parents[1] / "evals" / "labor_law_questions.json"


def test_real_question_set_is_balanced() -> None:
    questions = load_questions(QUESTIONS_FILE)

    assert len(questions) == 18
    assert Counter(q.language for q in questions) == {"ar": 9, "en": 9}
    assert Counter(q.type for q in questions) == {t: 3 for t in QuestionType}


def test_expected_amounts_match_the_calculator() -> None:
    expected = {
        q.id: q.expected_calculation
        for q in load_questions(QUESTIONS_FILE)
        if q.expected_calculation is not None
    }

    assert expected
    for question_id, calculation in expected.items():
        amount = calculate_end_of_service(calculation.request()).amount
        assert amount == calculation.amount_sar, question_id


def test_duplicate_ids_are_rejected(tmp_path: Path) -> None:
    first = json.loads(QUESTIONS_FILE.read_text(encoding="utf-8"))[0]
    path = tmp_path / "questions.json"
    path.write_text(json.dumps([first, first]), encoding="utf-8")

    with pytest.raises(ValueError, match="duplicate question ids"):
        load_questions(path)
