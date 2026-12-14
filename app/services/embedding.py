# Copyright 2024
# Directory: yt-rag/app/services/embedding.py

"""
Embedding service for generating text embeddings.
Supports OpenAI and Google Gemini (selected via EMBEDDING_PROVIDER).
Focused solely on vector embeddings for RAG retrieval.
"""

import asyncio
import logging
from typing import List
from ..core.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()

# Gemini's batch embedding endpoint accepts at most 100 inputs per request
GEMINI_BATCH_SIZE = 100


class EmbeddingService:
    """Service for generating text embeddings using OpenAI or Gemini."""

    def __init__(self):
        """Initialize the client for the configured embedding provider."""
        self.provider = settings.embedding_provider
        self.dimensions = settings.embedding_dimensions

        if self.provider == "gemini":
            if not settings.gemini_api_key:
                raise ValueError("GEMINI_API_KEY is required when EMBEDDING_PROVIDER=gemini")
            from google import genai
            self.gemini_client = genai.Client(api_key=settings.gemini_api_key)
            self.embed_model = settings.gemini_embed_model
        else:
            if not settings.openai_api_key:
                raise ValueError("OPENAI_API_KEY is required when EMBEDDING_PROVIDER=openai")
            import openai
            self.openai_client = openai.OpenAI(api_key=settings.openai_api_key)
            self.embed_model = settings.openai_embed_model

    async def embed_texts(
        self, texts: List[str], task_type: str = "RETRIEVAL_DOCUMENT"
    ) -> List[List[float]]:
        """
        Generate embeddings for a list of texts.

        Args:
            texts: List of text strings to embed
            task_type: Gemini task type (RETRIEVAL_DOCUMENT for stored chunks,
                RETRIEVAL_QUERY for search queries). Ignored for OpenAI.

        Returns:
            List of embedding vectors (settings.embedding_dimensions each)
        """
        try:
            if self.provider == "gemini":
                embeddings = await self._embed_gemini(texts, task_type)
            else:
                response = await asyncio.to_thread(
                    self.openai_client.embeddings.create,
                    model=self.embed_model,
                    input=texts
                )
                embeddings = [item.embedding for item in response.data]

            logger.info(f"Generated embeddings for {len(texts)} texts via {self.provider}")
            return embeddings

        except Exception as e:
            logger.error(f"Failed to generate embeddings: {e}")
            raise

    async def _embed_gemini(self, texts: List[str], task_type: str) -> List[List[float]]:
        """Embed texts with Gemini, batching to respect the per-request limit."""
        from google.genai import types

        config = types.EmbedContentConfig(
            task_type=task_type,
            output_dimensionality=self.dimensions,
        )
        embeddings: List[List[float]] = []
        for i in range(0, len(texts), GEMINI_BATCH_SIZE):
            batch = texts[i:i + GEMINI_BATCH_SIZE]
            result = await self.gemini_client.aio.models.embed_content(
                model=self.embed_model,
                contents=batch,
                config=config,
            )
            embeddings.extend(e.values for e in result.embeddings)
        return embeddings

    async def embed_query(self, query: str) -> List[float]:
        """
        Generate embedding for a single query.

        Args:
            query: Query text to embed

        Returns:
            Embedding vector
        """
        embeddings = await self.embed_texts([query], task_type="RETRIEVAL_QUERY")
        return embeddings[0]


# Global service instance
embedding_service = EmbeddingService()
