"""Synchronous gateway for the explicitly registered local oMLX service."""

import asyncio
import json
from datetime import datetime, timezone
from time import monotonic
from typing import TypeVar
from uuid import uuid4

import httpx
from pydantic import BaseModel, ValidationError

from .agents import LLMError
from .llm_ledger import LLMLedger, Usage

OMLX_ENDPOINT = "http://127.0.0.1:8001/v1"
REGISTERED_ENDPOINTS = frozenset({OMLX_ENDPOINT})
MAX_RESPONSE_BYTES = 256 * 1024
Schema = TypeVar("Schema", bound=BaseModel)


class OpenAICompatibleProvider:
    def __init__(self, ledger: LLMLedger, *, model: str, endpoint: str = OMLX_ENDPOINT,
                 api_key: str | None = None, timeout: float = 90, retries: int = 1,
                 role: str | None = None, role_budget: int | None = None, thinking: bool = False):
        if endpoint not in REGISTERED_ENDPOINTS:
            raise ValueError("Endpoint is not registered")
        if not model.strip() or not 0 < timeout <= 600 or not 0 <= retries <= 2:
            raise ValueError("Invalid LLM configuration")
        self.ledger = ledger
        self.model = model
        self.endpoint = endpoint
        self._api_key = api_key
        self.timeout = timeout
        self.retries = retries
        self.role = role
        self.role_budget = role_budget
        self.thinking = thinking

    async def _send(self, payload: dict, timeout: float) -> bytes:
        if self.endpoint not in REGISTERED_ENDPOINTS:
            raise LLMError("unregistered_endpoint")
        limits = httpx.Timeout(timeout, connect=min(timeout, 3), write=min(timeout, 5))
        headers = {"Authorization": f"Bearer {self._api_key}"} if self._api_key else {}
        async with httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=limits) as client:
            # Streaming HTTP reads bound the body size. The model response itself is non-streaming.
            async with client.stream("POST", self.endpoint + "/chat/completions",
                                     headers=headers, json=payload) as response:
                status = response.status_code
                if 300 <= status < 400:
                    raise LLMError("redirect")
                if status in {401, 403}:
                    raise LLMError("authentication")
                if status in {404, 422}:
                    raise LLMError("model_unavailable")
                if status in {408, 504}:
                    raise LLMError("timeout")
                if status in {429, 502, 503}:
                    raise LLMError("service_unavailable")
                if status >= 400:
                    raise LLMError("http_error")
                body = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=8192):
                    body.extend(chunk)
                    if len(body) > MAX_RESPONSE_BYTES:
                        raise LLMError("response_too_large")
                return bytes(body)

    async def _exchange(self, payload: dict, timeout: float) -> bytes:
        try:
            return await asyncio.wait_for(self._send(payload, timeout), timeout)
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise LLMError("timeout") from exc
        except httpx.RequestError as exc:
            raise LLMError("service_unavailable") from exc

    def generate(self, *, task_id: str, deadline: datetime, prompt: str, context: str,
                 schema: type[Schema], max_tokens: int) -> Schema:
        if max_tokens <= 0:
            raise ValueError("max_tokens must be positive")
        request_id = uuid4().hex
        correction = ""
        for attempt in range(1, self.retries + 2):
            time_left = (deadline - datetime.now(timezone.utc)).total_seconds()
            if time_left <= 0:
                raise LLMError("timeout")
            # Admission headroom for the text and provider chat template. This is not a token count.
            system = prompt + correction
            headroom = len(system.encode()) + len(context.encode()) + 512
            reservation = self.ledger.reserve(task_id, request_id, attempt, self.model, headroom + max_tokens,
                                              role=self.role, role_budget=self.role_budget)
            if reservation is None:
                raise LLMError("budget_exhausted")
            attempt_id, reserved = reservation
            usage = None
            outcome = "interrupted"
            start = monotonic()
            latency = None
            try:
                payload = {
                    "model": self.model,
                    "messages": [{"role": "system", "content": system}, {"role": "user", "content": context}],
                    "response_format": {"type": "json_object"},
                    "max_tokens": max_tokens,
                    "temperature": 0,
                    "stream": False,
                    "chat_template_kwargs": {"enable_thinking": self.thinking},
                }
                time_left = (deadline - datetime.now(timezone.utc)).total_seconds()
                if time_left <= 0:
                    raise LLMError("timeout")
                data = asyncio.run(self._exchange(payload, min(time_left, self.timeout)))
                latency = monotonic() - start
                envelope = self._decode(data)
                usage = self._usage(envelope)
                if usage is not None and (usage.total_tokens > reserved
                                          or usage.completion_tokens > max_tokens):
                    raise LLMError("budget_overrun")
                result = self._parse(envelope, schema)
                outcome = "ok" if usage is not None else "ok_usage_unknown"
                return result
            except LLMError as exc:
                outcome = exc.code
                if not exc.retryable or usage is None or attempt > self.retries:
                    raise
                correction = (
                    "\nYour previous response failed validation. Correct these schema errors: "
                    + (exc.detail or exc.code) + ". Return one JSON object only."
                )
            finally:
                self.ledger.finish(attempt_id, outcome, latency if latency is not None else monotonic() - start, usage)
        raise AssertionError("Unreachable retry state")

    @staticmethod
    def _decode(data: bytes) -> dict:
        try:
            envelope = json.loads(data)
            if not isinstance(envelope, dict):
                raise ValueError("Expected object")
            return envelope
        except (ValueError, RecursionError) as exc:
            raise LLMError("invalid_json") from exc

    @staticmethod
    def _usage(envelope: dict) -> Usage | None:
        raw = envelope.get("usage")
        if not isinstance(raw, dict):
            return None
        try:
            return Usage.model_validate({key: raw.get(key) for key in Usage.model_fields})
        except ValidationError:
            return None

    @staticmethod
    def _parse(envelope: dict, schema: type[Schema]) -> Schema:
        try:
            choice = envelope["choices"][0]
            message = choice["message"]
            if choice["finish_reason"] != "stop" or message["role"] != "assistant" or message.get("refusal"):
                raise ValueError("Incomplete response")
            content = message["content"]
            if not isinstance(content, str):
                raise ValueError("Expected text content")
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise LLMError("invalid_schema", retryable=True, detail="Invalid or incomplete chat message") from exc
        try:
            return schema.model_validate_json(content, strict=True)
        except ValidationError as exc:
            code = "invalid_json" if any(item["type"] == "json_invalid" for item in exc.errors()) else "invalid_schema"
            problems = exc.errors(include_url=False, include_context=False, include_input=False)
            # Use only schema-declared types and field names, never untrusted error input.
            types = ", ".join(sorted({item["type"] for item in problems}))
            raise LLMError(code, retryable=True, detail=types) from exc
