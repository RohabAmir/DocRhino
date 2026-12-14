# Copyright 2024
# Directory: yt-rag/app/services/chat.py

"""
Chat completion service for generating RAG responses.
Supports both OpenAI and Anthropic with configurable models.
"""

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from typing import List, Dict, Any, Optional
import openai
import anthropic
from ..core.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()


def _retry_after_seconds(text: str) -> Optional[float]:
    """Pull the provider's suggested wait time out of a rate-limit error."""
    # Gemini: 'retryDelay': '6521s'
    m = re.search(r"retryDelay['\"]?\s*:\s*['\"](\d+(?:\.\d+)?)s", text)
    if m:
        return float(m.group(1))
    # Gemini message text: "Please retry in 1h48m41.54s"
    m = re.search(r"retry in ((?:\d+h)?(?:\d+m)?(?:\d+(?:\.\d+)?s)?)", text, re.IGNORECASE)
    if m and m.group(1):
        parts = re.findall(r"(\d+(?:\.\d+)?)([hms])", m.group(1))
        return sum(float(v) * {"h": 3600, "m": 60, "s": 1}[u] for v, u in parts) or None
    # OpenAI / Anthropic: "retry-after: 30" style
    m = re.search(r"retry[- ]after['\"]?\s*[:=]\s*['\"]?(\d+)", text, re.IGNORECASE)
    if m:
        return float(m.group(1))
    return None


def _format_local_time(moment: datetime) -> str:
    """Format a UTC time in the app's configured timezone, e.g. '1:00 PM PKT'."""
    try:
        tz = ZoneInfo(settings.app_timezone)
    except (ZoneInfoNotFoundError, ValueError):
        tz = timezone.utc
    local = moment.astimezone(tz)
    now = datetime.now(tz)
    time_str = local.strftime("%I:%M %p").lstrip("0") + f" {local.tzname()}"
    if local.date() == now.date():
        return time_str
    if local.date() == (now + timedelta(days=1)).date():
        return f"{time_str} tomorrow"
    return f"{time_str} on {local.strftime('%b')} {local.day}"


def describe_error(error: Exception) -> Dict[str, Any]:
    """
    Turn a provider/internal exception into something safe to show users.

    Returns {"type", "message", "retry_at"}; retry_at is an ISO-8601 UTC time
    (or None) so the UI can show the user their own local time.
    The full error is logged by the caller; users never see raw API payloads.
    """
    raw = str(error)
    text = raw.lower()

    if "429" in text or "resource_exhausted" in text or "rate limit" in text or "quota" in text:
        seconds = _retry_after_seconds(raw)
        if seconds is not None:
            retry_at = datetime.now(timezone.utc) + timedelta(seconds=seconds)
            # Round up to the next minute so "try after 1:00 PM" is never too early
            retry_at = (retry_at + timedelta(minutes=1)).replace(second=0, microsecond=0)
            return {
                "type": "rate_limit",
                "retry_at": retry_at.isoformat(),
                "message": ("You've reached the usage limit for now. "
                            f"Please try again after {_format_local_time(retry_at)}."),
            }
        return {
            "type": "rate_limit",
            "retry_at": None,
            "message": "You've reached the usage limit for now. Please try again later.",
        }
    if "401" in text or "403" in text or "api key" in text or "permission" in text:
        return {"type": "auth", "retry_at": None,
                "message": ("The assistant is temporarily unavailable. "
                            "Please try again later, or contact support if this continues.")}
    if "timeout" in text or "timed out" in text or "503" in text or "unavailable" in text or "overloaded" in text:
        return {"type": "unavailable", "retry_at": None,
                "message": "The assistant is taking longer than usual to respond. Please try again in a moment."}
    return {"type": "internal", "retry_at": None,
            "message": "Something went wrong while generating a response. Please try again."}


class ChatService:
    """Service for chat completions supporting multiple AI providers."""
    
    def __init__(self):
        """Initialize chat clients based on configuration."""
        self.provider = settings.ai_provider
        
        if self.provider == "openai":
            self.client = openai.OpenAI(api_key=settings.openai_api_key)
            self.model = settings.openai_chat_model
        elif self.provider == "anthropic":
            self.client = anthropic.Anthropic(api_key=settings.anthropic_api_key)
            self.model = settings.anthropic_chat_model
        elif self.provider == "gemini":
            if not settings.gemini_api_key:
                raise ValueError("GEMINI_API_KEY is required when AI_PROVIDER=gemini")
            from google import genai
            from google.genai import types
            # Fail fast instead of letting the SDK retry an overloaded model for ~45 s;
            # generate_answer() falls back to a lighter model instead.
            self.client = genai.Client(api_key=settings.gemini_api_key, http_options=types.HttpOptions(
                timeout=settings.chat_timeout_seconds * 1000, retry_options=types.HttpRetryOptions(attempts=1)))
            self.model = settings.gemini_chat_model
        else:
            raise ValueError(f"Unsupported AI provider: {self.provider}")
        
        logger.info(f"Initialized chat service with {self.provider} ({self.model})")
    
    @staticmethod
    def _gemini_thinking(types, model: str):
        if model.startswith("gemini-2.5"):
            return types.ThinkingConfig(thinking_budget=512)
        if model.startswith("gemini-2"):
            return None
        return types.ThinkingConfig(thinking_level="low")

    async def _gemini_call(self, model: str, system_prompt: str, user_prompt: str) -> str:
        from google.genai import types
        response = await self.client.aio.models.generate_content(
            model=model,
            contents=user_prompt,
            config=types.GenerateContentConfig(
                system_instruction=system_prompt,
                temperature=settings.temperature,
                # Grounded Q&A over retrieved passages needs little reasoning;
                # low thinking cuts answer latency several-fold.
                thinking_config=self._gemini_thinking(types, model),
            ),
        )
        return response.text

    async def _gemini_answer(self, system_prompt: str, user_prompt: str) -> str:
        fallback = settings.gemini_fallback_chat_model
        try:
            return await self._gemini_call(self.model, system_prompt, user_prompt)
        except Exception as e:
            transient = any(k in str(e) for k in ("503", "504", "UNAVAILABLE", "DEADLINE", "overloaded", "high demand")) \
                or isinstance(e, (asyncio.TimeoutError, TimeoutError)) or "timed out" in str(e).lower()
            # Gemini quotas are per model, so the fallback may still have some left.
            quota = any(k in str(e) for k in ("429", "RESOURCE_EXHAUSTED"))
            if not fallback or fallback == self.model or not (transient or quota):
                raise
            logger.warning("Chat model %s unavailable (%s); falling back to %s", self.model, str(e)[:120], fallback)
            return await self._gemini_call(fallback, system_prompt, user_prompt)

    async def generate_answer(self, query: str, context_blocks: List[Dict[str, Any]]) -> str:
        """
        Generate RAG answer using context blocks.
        
        Args:
            query: User's question
            context_blocks: Retrieved chunks with metadata
            
        Returns:
            Generated answer with citations
        """
        # Build context string with citations
        context_parts = []
        for block in context_blocks:
            chunk_id = block.get('chunk_id', 'unknown')
            source = block.get('source', '')
            text = block.get('text', '')
            context_parts.append(f"[{chunk_id}] (source: {source})\n{text}")

        context = "\n\n---\n\n".join(context_parts)

        system_prompt = """You are DocRhino, an assistant that answers questions using a team's own documents.

IMPORTANT RULES:
1. Answer ONLY from the provided context passages. Do not use outside knowledge for factual claims.
2. Cite every claim with the passage id in square brackets exactly as given, e.g. [3f9a1c2e#12]. Put the citation right after the sentence it supports; use several when needed.
3. If the context does not contain the answer, say so plainly and suggest what the user could upload or ask instead. Never invent facts or citations.
4. For greetings or small talk, reply briefly and naturally without citations.
5. Be concise but complete. Use short paragraphs or bullet lists; quote exact figures, names and dates from the context."""

        user_prompt = f"""Context passages:

{context}

Question: {query}

Answer using only the passages above, with [passage id] citations."""

        try:
            if self.provider == "openai":
                response = await asyncio.to_thread(
                    self.client.chat.completions.create,
                    model=self.model,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt}
                    ],
                    temperature=settings.temperature,
                    max_tokens=1000
                )
                answer = response.choices[0].message.content
                
            elif self.provider == "anthropic":
                # Current Claude models reject sampling params (temperature etc.)
                # and always think; thinking tokens count toward max_tokens.
                response = await asyncio.to_thread(
                    self.client.messages.create,
                    model=self.model,
                    max_tokens=16000,
                    output_config={"effort": "low"},
                    system=system_prompt,
                    messages=[{"role": "user", "content": user_prompt}],
                )
                if response.stop_reason == "refusal":
                    logger.warning(f"Claude declined the request: {response.stop_details}")
                    return "I'm sorry, I can't help with that request."
                # Thinking blocks may come first; take the text blocks only
                answer = "".join(b.text for b in response.content if b.type == "text")

            elif self.provider == "gemini":
                answer = await self._gemini_answer(system_prompt, user_prompt)
            
            logger.info(f"Generated answer using {self.provider}")
            return answer or "I couldn't generate an answer."
            
        except Exception as e:
            logger.error(f"Failed to generate answer: {e}")
            raise


# Global service instance
chat_service = ChatService()
