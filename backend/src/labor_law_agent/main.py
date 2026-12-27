"""Production app: wires the agent to Bedrock and Pinecone from environment settings.

Env (set by Terraform): ``CHAT_MODEL_ID`` (fallback), ``CHAT_MODEL_PARAMETER_NAME``,
``CHAT_MODEL_PROVIDER``, ``CHAT_MAX_OUTPUT_TOKENS``,
``PINECONE_INDEX_NAME``, ``PINECONE_API_KEY_SECRET_ID``, ``USAGE_TABLE_NAME``,
``IP_DAILY_QUESTION_QUOTA``, ``GLOBAL_DAILY_TOKEN_BUDGET``, ``CHECKPOINT_TABLE_NAME``,
``LANGSMITH_API_KEY_SECRET_ID`` (empty: no LangSmith tracing). AWS access uses the Lambda role.

LangSmith tracing: LangChain traces every run when ``LANGSMITH_TRACING=true`` and
``LANGSMITH_API_KEY`` are in the environment. Terraform sets the first (plus
``LANGCHAIN_CALLBACKS_BACKGROUND=false`` so callbacks finish within the turn; the traces themselves
are sent by ``flush_langsmith_traces`` before the response stream closes);
``build_app`` loads the key from Secrets Manager into the environment before any model runs
(https://docs.langchain.com/langsmith/trace-with-langchain).

Docs: ``init_chat_model(model, model_provider="bedrock_converse", max_tokens=...)``
(https://docs.langchain.com/oss/python/langchain/models); ``BedrockEmbeddings`` embeds queries
with Cohere ``input_type="search_query"`` (langchain-aws 1.9); ``PineconeVectorStore(index=,
embedding=)`` (langchain-pinecone 0.2); ``Pinecone(api_key).Index(name=)`` (pinecone 7.x);
``DynamoDBSaver(table_name=, ttl_seconds=)`` (langgraph-checkpoint-aws 1.2,
https://github.com/langchain-ai/langchain-aws/tree/main/libs/langgraph-checkpoint-aws).
"""

from __future__ import annotations

import logging
import os
from typing import Any

import boto3
from botocore.exceptions import ClientError
from fastapi import FastAPI
from langchain.chat_models import init_chat_model
from langchain_aws import BedrockEmbeddings
from langchain_pinecone import PineconeVectorStore
from langgraph.graph.state import CompiledStateGraph
from langgraph_checkpoint_aws import DynamoDBSaver
from pinecone import Pinecone
from pydantic import BaseModel

from labor_law_agent.agent import build_agent
from labor_law_agent.agent_responder import AgentChatResponder
from labor_law_agent.api import create_app
from labor_law_agent.chat_metrics import CloudWatchChatMetrics
from labor_law_agent.chat_model_switch import ChatModelSelector, SwitchingAgentProvider
from labor_law_agent.ingest.embeddings import COHERE_MULTILINGUAL_MODEL_ID
from labor_law_agent.langsmith_flush import flush_langsmith_traces
from labor_law_agent.retrieval import PineconeLawRetriever
from labor_law_agent.usage_guard import DynamoUsageGuard, UsageLimits

DEFAULT_CHAT_MODEL_ID = "zai.glm-4.7-flash"  # keep in sync with infra chat_model_id
DEFAULT_CHAT_MODEL_PROVIDER = "bedrock_converse"
DEFAULT_MAX_OUTPUT_TOKENS = 1024
DEFAULT_IP_DAILY_QUESTION_QUOTA = 20  # keep in sync with infra ip_daily_question_quota
DEFAULT_GLOBAL_DAILY_TOKEN_BUDGET = 2_000_000  # keep in sync with infra global_daily_token_budget
THREAD_TTL_SECONDS = 7 * 24 * 60 * 60  # conversation threads expire after 7 days


class AgentSettings(BaseModel):
    chat_model_id: str = DEFAULT_CHAT_MODEL_ID
    chat_model_provider: str = DEFAULT_CHAT_MODEL_PROVIDER
    chat_model_parameter_name: str = ""  # empty: no runtime switching
    chat_max_output_tokens: int = DEFAULT_MAX_OUTPUT_TOKENS
    pinecone_index_name: str
    pinecone_api_key_secret_id: str
    frontend_origin: str = ""
    usage_table_name: str
    ip_daily_question_quota: int = DEFAULT_IP_DAILY_QUESTION_QUOTA
    global_daily_token_budget: int = DEFAULT_GLOBAL_DAILY_TOKEN_BUDGET
    checkpoint_table_name: str
    langsmith_api_key_secret_id: str = ""

    @classmethod
    def from_env(cls) -> AgentSettings:
        keys = cls.model_fields
        return cls.model_validate(
            {k: os.environ[k.upper()] for k in keys if k.upper() in os.environ}
        )


def _load_langsmith_api_key(secrets: Any, secret_id: str) -> None:
    """Put the LangSmith key in the environment, or turn tracing off if it has no value yet.

    Tracing is optional: a secret whose value was never set must not stop the chat API.
    """
    try:
        os.environ["LANGSMITH_API_KEY"] = secrets.get_secret_value(SecretId=secret_id)[
            "SecretString"
        ]
    except ClientError as e:
        if e.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
        logging.getLogger(__name__).warning("LangSmith API key not set; tracing is off")
        os.environ["LANGSMITH_TRACING"] = "false"


def build_app(settings: AgentSettings) -> FastAPI:
    secrets = boto3.client("secretsmanager")
    pinecone_api_key = secrets.get_secret_value(
        SecretId=settings.pinecone_api_key_secret_id
    )["SecretString"]
    if settings.langsmith_api_key_secret_id:
        _load_langsmith_api_key(secrets, settings.langsmith_api_key_secret_id)
    vector_store = PineconeVectorStore(
        index=Pinecone(api_key=pinecone_api_key).Index(name=settings.pinecone_index_name),
        embedding=BedrockEmbeddings(model_id=COHERE_MULTILINGUAL_MODEL_ID),
    )
    retriever = PineconeLawRetriever(vector_store)
    # One saver shared across model switches, so a thread survives a model change.
    checkpointer = DynamoDBSaver(
        table_name=settings.checkpoint_table_name, ttl_seconds=THREAD_TTL_SECONDS
    )

    def build_agent_for(model_id: str) -> CompiledStateGraph[Any]:
        model = init_chat_model(
            model_id,
            model_provider=settings.chat_model_provider,
            max_tokens=settings.chat_max_output_tokens,
        )
        return build_agent(model, retriever, checkpointer)

    if settings.chat_model_parameter_name:
        selector = ChatModelSelector(
            boto3.client("ssm"),
            settings.chat_model_parameter_name,
            fallback_model_id=settings.chat_model_id,
        )
        responder = AgentChatResponder.from_provider(
            SwitchingAgentProvider(selector, build_agent_for)
        )
    else:
        responder = AgentChatResponder(build_agent_for(settings.chat_model_id))
    guard = DynamoUsageGuard(
        settings.usage_table_name,
        UsageLimits(
            ip_daily_question_quota=settings.ip_daily_question_quota,
            global_daily_token_budget=settings.global_daily_token_budget,
        ),
        boto3.client("dynamodb"),
    )
    return create_app(
        responder, guard,
        cors_origins=(settings.frontend_origin,) if settings.frontend_origin else (),
        metrics=CloudWatchChatMetrics(),
        flush_traces=(
            flush_langsmith_traces if os.environ.get("LANGSMITH_TRACING") == "true" else None
        ),
    )


app = build_app(AgentSettings.from_env())
