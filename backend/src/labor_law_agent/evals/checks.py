"""Deterministic checks: no model call. ``None`` means the check does not apply."""

from __future__ import annotations

import re
from decimal import Decimal

from labor_law_agent.agent_responder import cited_article_numbers
from labor_law_agent.evals.agent_run import AgentRun
from labor_law_agent.evals.questions import EvalQuestion

# Arabic-Indic digits, the Arabic decimal (٫) and thousands (٬) separators, and the Arabic comma
# (،), which is often typed as a thousands separator.
_WESTERN = str.maketrans("٠١٢٣٤٥٦٧٨٩٫٬،", "0123456789.,,")
_NUMBER_RE = re.compile(r"\d+(?:,\d{3})*(?:\.\d+)?")


def _numbers(text: str) -> set[Decimal]:
    return {
        Decimal(n.replace(",", "")) for n in _NUMBER_RE.findall(text.translate(_WESTERN))
    }


def expected_articles_cited(question: EvalQuestion, run: AgentRun) -> bool | None:
    """Every expected article would get a citation chip in the UI: same matching as the live app.

    That matching only reads "Article 75" / "المادة 75" (the form the system prompt asks for), so an
    answer that writes "Articles 75 and 76" fails here even when it is right.
    """
    if not question.expected_articles:
        return None
    return set(question.expected_articles) <= cited_article_numbers(run.answer)


def calculator_inputs_correct(question: EvalQuestion, run: AgentRun) -> bool | None:
    """The last valid calculator call of the scored turn used exactly the expected inputs."""
    if question.expected_calculation is None:
        return None
    if not run.calculator_requests:
        return False
    return run.calculator_requests[-1] == question.expected_calculation.request()


def award_amount_stated(question: EvalQuestion, run: AgentRun) -> bool | None:
    """The expected SAR amount appears in the answer. The judge decides whether it is presented
    as the award."""
    if question.expected_calculation is None:
        return None
    return question.expected_calculation.amount_sar in _numbers(run.answer)
