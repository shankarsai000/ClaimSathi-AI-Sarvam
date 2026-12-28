"""Sarvam 105B Chat Completions V2 adapter with structured JSON & tool calling."""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional, Sequence, Type

from pydantic import BaseModel, ValidationError

from ...privacy.egress_guard import assert_egress_allowed
from .client import get_sarvam_client
from .config import SarvamConfig, get_sarvam_config
from .errors import SarvamInvalidResponseError
from .retry import with_retry
from .schemas import SarvamChatResult, SarvamToolCall

logger = logging.getLogger("claimsathi.integrations.sarvam.llm")


def _extract_json_object(raw_text: str) -> Optional[Dict[str, Any]]:
    cleaned = (raw_text or "").strip()
    if not cleaned:
        return None
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`").strip()
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:].strip()
    try:
        parsed = json.loads(cleaned)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end > start:
            try:
                parsed = json.loads(cleaned[start : end + 1])
                return parsed if isinstance(parsed, dict) else None
            except Exception:
                return None
    return None


def _parse_tool_calls(message: Any) -> List[SarvamToolCall]:
    raw_calls = getattr(message, "tool_calls", None) or []
    calls: List[SarvamToolCall] = []
    for tc in raw_calls:
        fn = getattr(tc, "function", None)
        name = str(getattr(fn, "name", "") or "")
        raw_args = getattr(fn, "arguments", None)
        args: Dict[str, Any] = {}
        if isinstance(raw_args, str) and raw_args.strip():
            try:
                parsed = json.loads(raw_args)
                if isinstance(parsed, dict):
                    args = parsed
            except Exception:
                args = {}
        elif isinstance(raw_args, dict):
            args = dict(raw_args)
        if name:
            calls.append(
                SarvamToolCall(
                    id=str(getattr(tc, "id", "") or name),
                    name=name,
                    arguments=args,
                )
            )
    return calls


class SarvamChat:
    """Adapter for Sarvam AI Chat Completions V2 (`POST /v2/chat/completions`).

    Never falls back to any other hosted or local LLM provider.
    """

    def __init__(self, *, client: Any = None, config: Optional[SarvamConfig] = None) -> None:
        self._injected_client = client
        self._config = config

    def _cfg(self) -> SarvamConfig:
        return self._config or get_sarvam_config()

    def _client(self, *, processing_mode: Optional[str] = None) -> Any:
        if self._injected_client is not None:
            return self._injected_client
        return get_sarvam_client(processing_mode=processing_mode, config=self._cfg())

    async def complete(
        self,
        *,
        messages: Sequence[Dict[str, Any]],
        model: Optional[str] = None,
        conversational: bool = False,
        temperature: float = 0.2,
        max_tokens: int = 800,
        response_format: Optional[Dict[str, Any]] = None,
        tools: Optional[Sequence[Dict[str, Any]]] = None,
        tool_choice: Optional[str] = None,
        processing_mode: Optional[str] = None,
    ) -> SarvamChatResult:
        """Invoke Chat Completions V2 with bounded tokens, timeouts, and retries."""
        cfg = self._cfg()
        eff_model = (model or (cfg.conversation_model if conversational else cfg.llm_model)).strip()
        assert_egress_allowed(f"{cfg.api_base_url}/v2/chat/completions", processing_mode=processing_mode)
        client = self._client(processing_mode=processing_mode)

        async def _call() -> Any:
            kwargs: Dict[str, Any] = {
                "model": eff_model,
                "messages": list(messages),
                "temperature": temperature,
                "max_tokens": max(1, min(4096, int(max_tokens))),
            }
            if response_format is not None:
                kwargs["response_format"] = response_format
            if tools:
                kwargs["tools"] = list(tools)
                kwargs["tool_choice"] = tool_choice or "auto"
            return await client.chat.completions_v2(**kwargs)

        resp = await with_retry("chat_completions_v2", _call, max_retries=cfg.max_retries)
        choices = getattr(resp, "choices", None) or []
        if not choices:
            raise SarvamInvalidResponseError("Sarvam Chat V2 returned empty choices list.")
        first = choices[0]
        message = getattr(first, "message", None)
        if message is None:
            raise SarvamInvalidResponseError("Sarvam Chat V2 choice missing message object.")

        content = str(getattr(message, "content", "") or "").strip()
        tool_calls = _parse_tool_calls(message)
        usage = getattr(resp, "usage", None)
        total_tokens = getattr(usage, "total_tokens", None) if usage is not None else None
        finish_reason = getattr(first, "finish_reason", None)
        return SarvamChatResult(
            content=content,
            model=eff_model,
            parsed_json=_extract_json_object(content),
            tool_calls=tool_calls,
            finish_reason=str(finish_reason) if finish_reason else None,
            usage_total_tokens=int(total_tokens) if isinstance(total_tokens, int) else None,
        )

    async def complete_json(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        schema_name: str = "structured_response",
        json_schema: Optional[Dict[str, Any]] = None,
        validator: Optional[Type[BaseModel]] = None,
        conversational: bool = False,
        temperature: float = 0.2,
        max_tokens: int = 800,
        processing_mode: Optional[str] = None,
    ) -> SarvamChatResult:
        """Request strict structured JSON from Chat Completions V2 and validate it."""
        if json_schema is not None:
            resp_fmt: Dict[str, Any] = {
                "type": "json_schema",
                "json_schema": {
                    "name": schema_name,
                    "strict": True,
                    "schema": json_schema,
                },
            }
        else:
            resp_fmt = {"type": "json_object"}

        result = await self.complete(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            conversational=conversational,
            temperature=temperature,
            max_tokens=max_tokens,
            response_format=resp_fmt,
            processing_mode=processing_mode,
        )
        if result.parsed_json is None:
            raise SarvamInvalidResponseError("Sarvam Chat V2 did not return valid JSON object.")
        if validator is not None:
            try:
                validator.model_validate(result.parsed_json)
            except ValidationError as exc:
                raise SarvamInvalidResponseError(
                    f"Sarvam Chat V2 JSON failed schema validation ({exc.error_count()} errors)."
                ) from None
        return result

    async def tool_call(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        tools: Sequence[Dict[str, Any]],
        tool_choice: str = "auto",
        max_tokens: int = 512,
        processing_mode: Optional[str] = None,
    ) -> List[SarvamToolCall]:
        """Return model-proposed tool calls ONLY. Execution is strictly backend-gated via tools.py."""
        result = await self.complete(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            conversational=True,
            tools=tools,
            tool_choice=tool_choice,
            max_tokens=max_tokens,
            processing_mode=processing_mode,
        )
        return result.tool_calls
