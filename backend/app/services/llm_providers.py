"""LLM providers behind one small interface.

gemini_service builds prompts, validates replies and handles retries; a provider
only turns (system, prompt, schema) into raw JSON text. Swapping providers, or
running without a real one, doesn't touch any prompt or business logic.
"""
import itertools
import json
import logging
import threading
import time
import types
import zlib
from typing import Protocol, Union, get_args, get_origin

from pydantic import BaseModel

from app.config import settings

logger = logging.getLogger("nexhire.llm")

REQUEST_TIMEOUT_MS = 30_000


class LLMUnavailable(Exception):
    """The provider could not produce a valid response."""


class LLMQuotaExceeded(LLMUnavailable):
    """The provider's daily quota is used up, so retrying now cannot succeed."""


class LLMProvider(Protocol):
    name: str

    def generate_json(self, system: str, prompt: str, schema: type[BaseModel], temperature: float) -> str:
        """Return the model's raw reply, which should be JSON matching `schema`."""
        ...


class GeminiProvider:
    name = "gemini"

    def __init__(self, api_key: str, model: str):
        self.api_key = api_key
        self.model = model
        self._client = None
        self._lock = threading.Lock()

    def _get_client(self):
        if not self.api_key:
            raise LLMUnavailable("GEMINI_API_KEY is not configured")
        with self._lock:
            if self._client is None:
                from google import genai
                from google.genai import types

                self._client = genai.Client(
                    api_key=self.api_key,
                    # Structured JSON output is only available on the v1beta API.
                    http_options=types.HttpOptions(api_version="v1beta", timeout=REQUEST_TIMEOUT_MS),
                )
        return self._client

    def generate_json(self, system: str, prompt: str, schema: type[BaseModel], temperature: float) -> str:
        from google.genai import types

        response = self._get_client().models.generate_content(
            model=self.model,
            contents=prompt,
            config=types.GenerateContentConfig(
                system_instruction=system,
                temperature=temperature,
                response_mime_type="application/json",
                response_schema=schema,
            ),
        )
        return response.text or ""


class FakeProvider:
    """Schema-valid canned replies after a fixed delay. Never use in production.

    Replies are built from the schema itself, so new or changed schemas work
    without updating this class. Scores vary with the prompt (deterministically),
    so dashboards and load tests see realistic spread.
    """

    name = "fake"

    def __init__(self, latency_ms: int = 0):
        self.latency_ms = max(0, latency_ms)
        self._counter = itertools.count(1)
        self._lock = threading.Lock()

    def generate_json(self, system: str, prompt: str, schema: type[BaseModel], temperature: float) -> str:
        if self.latency_ms:
            time.sleep(self.latency_ms / 1000)
        seed = zlib.crc32(prompt.encode())
        return json.dumps(self._build(schema, seed))

    def _next_number(self) -> int:
        with self._lock:
            return next(self._counter)

    def _build(self, model: type[BaseModel], seed: int) -> dict:
        return {name: self._value(name, field.annotation, seed) for name, field in model.model_fields.items()}

    def _value(self, name: str, annotation, seed: int):
        origin = get_origin(annotation)
        if origin in (Union, types.UnionType):  # Optional[X] or X | None: use X.
            annotation = next(a for a in get_args(annotation) if a is not type(None))
            origin = get_origin(annotation)
        if origin is list:
            (item,) = get_args(annotation)
            if isinstance(item, type) and issubclass(item, BaseModel):
                return [self._build(item, seed)]
            if name == "weak_topics":
                return ["caching"] if seed % 2 else []
            return [f"Fake {name.replace('_', ' ').rstrip('s')} point"]
        if isinstance(annotation, type) and issubclass(annotation, BaseModel):
            return self._build(annotation, seed)
        if annotation is int:
            return 5 + seed % 5  # 5-9
        if annotation is float:
            return float(5 + seed % 5)
        if annotation is bool:
            return bool(seed % 2)
        if "question" in name:
            # Unique, so the "don't repeat a question" checks behave as with a real model.
            return f"[fake] Practice question #{self._next_number()}: explain a trade-off you made recently."
        if name == "feedback":
            return "Fake feedback: the structure is clear; add a concrete example and discuss trade-offs."
        return f"Fake {name.replace('_', ' ')}"


_provider: LLMProvider | None = None
_provider_lock = threading.Lock()


def build_provider(name: str) -> LLMProvider:
    if name == "fake":
        logger.warning("llm_provider=fake: AI replies are canned. Never use this in production.")
        return FakeProvider(settings.fake_llm_latency_ms)
    return GeminiProvider(settings.gemini_api_key, settings.gemini_model)


def get_provider() -> LLMProvider:
    global _provider
    with _provider_lock:
        if _provider is None:
            _provider = build_provider(settings.llm_provider)
    return _provider
