"""Sends buffered LangSmith traces before Lambda freezes the process.

The LangSmith client uploads runs from a background thread. Lambda freezes the process as soon as
the response stream closes, so without a flush the last updates are never sent and the run stays
"in progress" in LangSmith. ``LANGCHAIN_CALLBACKS_BACKGROUND=false`` does not cover this: it makes
callbacks synchronous, but they only hand runs to that background thread.

Docs: https://docs.langchain.com/langsmith/trace-with-langchain ("Ensure all traces are submitted
before exiting"). ``wait_for_all_tracers()`` (langchain-core 1.8) flushes this same cached client
but has no time limit; ``Client.flush(timeout=)`` (langsmith 0.14) does.
"""

from __future__ import annotations

import logging

from langchain_core.tracers.langchain import get_client

logger = logging.getLogger(__name__)

# Upper bound on how long a slow or unreachable LangSmith keeps a finished answer's stream open.
FLUSH_TIMEOUT_SECONDS = 3.0


def flush_langsmith_traces() -> None:
    """Block until pending traces are sent or the timeout passes. Never raises."""
    try:
        get_client().flush(timeout=FLUSH_TIMEOUT_SECONDS)
    except Exception:
        logger.warning("LangSmith trace flush failed", exc_info=True)
