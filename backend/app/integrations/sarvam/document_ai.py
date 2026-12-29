"""Sarvam Document AI adapter (`/doc-ai/v1/job/parse` and `/doc-ai/v1/job/extract`)."""

from __future__ import annotations

import json
import logging
from typing import Any, Dict, Optional

from ...privacy.egress_guard import assert_egress_allowed
from .client import get_sarvam_client
from .config import SarvamConfig, get_sarvam_config
from .errors import SarvamInvalidRequestError, SarvamNotConfiguredError
from .retry import with_retry
from .schemas import (
    DOC_AI_TERMINAL_STATES,
    SarvamDocAIJobRef,
    SarvamDocAIResults,
    SarvamDocAIStatusResponse,
)

logger = logging.getLogger("claimsathi.integrations.sarvam.doc_ai")


class SarvamDocumentAI:
    """Job-based async wrapper over `client.doc_ai.{parse,extract,get_status,get_results}`.

    All outputs are strictly derived interpretations (`verified=False`) and NEVER overwrite
    original uploaded evidence or WORM objects.
    """

    def __init__(self, *, client: Any = None, config: Optional[SarvamConfig] = None) -> None:
        self._injected_client = client
        self._config = config

    def _cfg(self) -> SarvamConfig:
        return self._config or get_sarvam_config()

    def _ensure_enabled(self) -> SarvamConfig:
        cfg = self._cfg()
        if not cfg.enabled or not cfg.document_ai_enabled:
            raise SarvamNotConfiguredError(
                "Sarvam Document AI is disabled (SARVAM_DOCUMENT_AI_ENABLED=false).",
                code="doc_ai_disabled",
            )
        return cfg

    def _client(self, *, processing_mode: Optional[str] = None) -> Any:
        if self._injected_client is not None:
            return self._injected_client
        return get_sarvam_client(processing_mode=processing_mode, config=self._cfg())

    async def submit_parse(
        self,
        *,
        file_bytes: bytes,
        filename: str,
        content_type: str = "application/pdf",
        language: str = "en-IN",
        output_format: str = "json",
        idempotency_key: Optional[str] = None,
        processing_mode: Optional[str] = None,
    ) -> SarvamDocAIJobRef:
        """Submit a Document AI parse job (`POST /doc-ai/v1/job/parse`)."""
        if not file_bytes:
            raise SarvamInvalidRequestError("Cannot submit empty document to Sarvam Document AI.")
        cfg = self._ensure_enabled()
        assert_egress_allowed(f"{cfg.api_base_url}/doc-ai/v1/job/parse", processing_mode=processing_mode)
        client = self._client(processing_mode=processing_mode)

        safe_fmt = output_format if output_format in ("json", "md", "html") else "json"

        async def _call() -> Any:
            kwargs: Dict[str, Any] = {
                "file": [(filename, file_bytes, content_type)],
                "language": language,
                "output_format": safe_fmt,
            }
            if idempotency_key:
                kwargs["idempotency_key"] = idempotency_key
            return await client.doc_ai.parse(**kwargs)

        resp = await with_retry("doc_ai_parse", _call, max_retries=cfg.max_retries)
        return SarvamDocAIJobRef(
            job_id=str(resp.job_id),
            status=str(getattr(resp, "status", "accepted") or "accepted").lower(),
            operation="parse",
            run_id=getattr(resp, "run_id", None),
            idempotency_key=idempotency_key,
        )

    async def submit_extract(
        self,
        *,
        file_bytes: bytes,
        filename: str,
        extraction_schema: Dict[str, Any],
        content_type: str = "application/pdf",
        language: str = "en-IN",
        output_format: str = "json",
        instructions: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        processing_mode: Optional[str] = None,
    ) -> SarvamDocAIJobRef:
        """Submit a Document AI structured extraction job (`POST /doc-ai/v1/job/extract`)."""
        if not file_bytes:
            raise SarvamInvalidRequestError("Cannot submit empty document to Sarvam Document AI.")
        cfg = self._ensure_enabled()
        assert_egress_allowed(f"{cfg.api_base_url}/doc-ai/v1/job/extract", processing_mode=processing_mode)
        client = self._client(processing_mode=processing_mode)

        schema_json = json.dumps(extraction_schema, ensure_ascii=False)
        safe_fmt = output_format if output_format in ("json", "csv", "xlsx") else "json"

        async def _call() -> Any:
            kwargs: Dict[str, Any] = {
                "file": [(filename, file_bytes, content_type)],
                "schema": schema_json,
                "language": language,
                "output_format": safe_fmt,
            }
            if instructions:
                kwargs["instructions"] = instructions
            if idempotency_key:
                kwargs["idempotency_key"] = idempotency_key
            return await client.doc_ai.extract(**kwargs)

        resp = await with_retry("doc_ai_extract", _call, max_retries=cfg.max_retries)
        return SarvamDocAIJobRef(
            job_id=str(resp.job_id),
            status=str(getattr(resp, "status", "accepted") or "accepted").lower(),
            operation="extract",
            run_id=getattr(resp, "run_id", None),
            idempotency_key=idempotency_key,
        )

    async def get_status(
        self,
        job_id: str,
        *,
        processing_mode: Optional[str] = None,
    ) -> SarvamDocAIStatusResponse:
        """Fetch job status (`GET /doc-ai/v1/job/{job_id}/status`)."""
        cfg = self._ensure_enabled()
        assert_egress_allowed(f"{cfg.api_base_url}/doc-ai/v1/job/{job_id}/status", processing_mode=processing_mode)
        client = self._client(processing_mode=processing_mode)

        resp = await with_retry(
            "doc_ai_get_status",
            lambda: client.doc_ai.get_status(job_id),
            max_retries=cfg.max_retries,
        )
        status_val = str(getattr(resp, "status", "pending") or "pending").lower()
        err = getattr(resp, "error", None)
        err_msg = None
        if err is not None:
            err_msg = str(getattr(err, "message", None) or err)[:300]
        raw_usage = getattr(resp, "usage", None)
        usage = raw_usage.model_dump() if hasattr(raw_usage, "model_dump") else (dict(raw_usage) if isinstance(raw_usage, dict) else None)
        return SarvamDocAIStatusResponse(
            job_id=str(getattr(resp, "job_id", job_id)),
            status=status_val,
            is_terminal=status_val in DOC_AI_TERMINAL_STATES,
            phase=getattr(resp, "phase", None),
            progress=getattr(resp, "progress", None),
            results_url=getattr(resp, "results_url", None),
            error_message=err_msg,
            usage=usage,
        )

    async def get_results(
        self,
        job_id: str,
        *,
        result_format: str = "json",
        include_sources: bool = True,
        processing_mode: Optional[str] = None,
    ) -> SarvamDocAIResults:
        """Fetch finished Document AI results (`GET /doc-ai/v1/job/{job_id}/results`)."""
        cfg = self._ensure_enabled()
        assert_egress_allowed(f"{cfg.api_base_url}/doc-ai/v1/job/{job_id}/results", processing_mode=processing_mode)
        client = self._client(processing_mode=processing_mode)

        async def _call() -> Any:
            kwargs: Dict[str, Any] = {"format": result_format}
            if include_sources:
                kwargs["include"] = "sources"
            return await client.doc_ai.get_results(job_id, **kwargs)

        resp = await with_retry("doc_ai_get_results", _call, max_retries=cfg.max_retries)
        status_val = str(getattr(resp, "status", "completed") or "completed").lower()
        raw_result = getattr(resp, "result", None)
        if hasattr(raw_result, "model_dump"):
            extracted = raw_result.model_dump()
        elif isinstance(raw_result, dict):
            extracted = dict(raw_result)
        else:
            extracted = {"raw": raw_result} if raw_result is not None else {}

        return SarvamDocAIResults(
            job_id=str(getattr(resp, "job_id", job_id)),
            status=status_val,
            result_type=getattr(resp, "type", None),
            extracted=extracted,
            source_map=getattr(resp, "source_map", None),
            annotations=getattr(resp, "annotations", None),
            verified=False,
        )
