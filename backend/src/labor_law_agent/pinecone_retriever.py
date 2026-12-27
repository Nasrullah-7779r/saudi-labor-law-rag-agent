"""Opens the production ``PineconeLawRetriever``; shared by the chat API and the eval suite.

Docs: ``BedrockEmbeddings`` embeds queries with Cohere ``input_type="search_query"``
(langchain-aws 1.9); ``PineconeVectorStore(index=, embedding=)`` (langchain-pinecone 0.2);
``Pinecone(api_key).Index(name=)`` (pinecone 7.x).
"""

from __future__ import annotations

from langchain_aws import BedrockEmbeddings
from langchain_pinecone import PineconeVectorStore
from pinecone import Pinecone

from labor_law_agent.ingest.embeddings import COHERE_MULTILINGUAL_MODEL_ID
from labor_law_agent.retrieval import PineconeLawRetriever


def open_pinecone_law_retriever(pinecone_api_key: str, index_name: str) -> PineconeLawRetriever:
    return PineconeLawRetriever(
        PineconeVectorStore(
            index=Pinecone(api_key=pinecone_api_key).Index(name=index_name),
            embedding=BedrockEmbeddings(model_id=COHERE_MULTILINGUAL_MODEL_ID),
        )
    )
