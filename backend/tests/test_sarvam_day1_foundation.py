"""Offline unit tests for ClaimSathi AI (Sarvam Edition) — Day 1 Foundation."""

from __future__ import annotations

import logging

import httpx
import pytest

from app.config import get_settings
from app.integrations.sarvam import (
    SarvamConfig,
    SarvamInvalidRequestError,
    SarvamNotConfiguredError,
    SarvamUnavailableError,
    get_sarvam_client,
    is_valid_api_key,
    map_exception,
    sarvam_health,
    to_http_exception,
    with_retry,
)
from app.main import app
from app.privacy import (
    IndiaResidencyViolationError,
    create_residency_async_client,
    is_host_allowlisted,
)


def _make_config(**overrides) -> SarvamConfig:
    defaults = dict(
        api_key="sk_test_sarvam_valid_key_123456",
        enabled=True,
        api_base_url="https://api.sarvam.ai",
        stt_ws_url="wss://api.sarvam.ai/speech-to-text-realtime/ws",
        stt_model="saaras:v4",
        tts_model="bulbul:v4-flash",
        llm_model="sarvam-105b",
        conversation_model="sarvam-105b-conversations",
        speech_sample_rate=8000,
        timeout_seconds=10.0,
        max_retries=2,
        document_ai_enabled=True,
        tts_speakers={
            "en-IN": "sanchita_en_insurance",
            "hi-IN": "aparna_hi_customer",
            "kn-IN": "chaitra_kn_conversation",
            "te-IN": "kavitha_te_conversation",
            "ta-IN": "gokul_ta_narration",
        },
    )
    defaults.update(overrides)
    return SarvamConfig(**defaults)


def test_api_key_validation() -> None:
    assert not is_valid_api_key(None)
    assert not is_valid_api_key("")
    assert not is_valid_api_key("short")
    assert not is_valid_api_key("your_sarvam_api_key_here")
    assert not is_valid_api_key("placeholder_value_12345")
    assert is_valid_api_key("sk_sarvam_live_abcdefgh1234")


def test_client_raises_when_missing_key() -> None:
    with pytest.raises(SarvamNotConfiguredError):
        get_sarvam_client(config=_make_config(api_key=None))


def test_client_raises_when_disabled() -> None:
    with pytest.raises(SarvamNotConfiguredError):
        get_sarvam_client(config=_make_config(enabled=False))


def test_secret_not_leaked_in_errors_or_logs(caplog: pytest.LogCaptureFixture) -> None:
    secret = "sk_super_secret_sarvam_99887766"
    with caplog.at_level(logging.WARNING):
        err = map_exception(RuntimeError(f"boom {secret}"), operation="health")
        http_exc = to_http_exception(RuntimeError(f"boom {secret}"), operation="health")
    assert secret not in str(err)
    assert secret not in str(http_exc.detail)
    assert secret not in caplog.text


def test_sarvam_health_reports_capabilities_without_network(monkeypatch: pytest.MonkeyPatch) -> None:
    s = get_settings()
    monkeypatch.setattr(s, "sarvam_api_key", None)
    monkeypatch.setattr(s, "sarvam_enabled", True)
    h = sarvam_health()
    assert h["provider"] == "sarvam"
    assert h["configured"] is False
    assert h["stt"]["model"] == "saaras:v4"
    assert h["tts"]["model"] == "bulbul:v4-flash"
    assert h["llm"]["model"] == "sarvam-105b"
    assert set(h["languages"]) == {"en-IN", "hi-IN", "kn-IN", "te-IN", "ta-IN"}


@pytest.mark.asyncio
async def test_root_and_health_endpoints(monkeypatch: pytest.MonkeyPatch) -> None:
    s = get_settings()
    monkeypatch.setattr(s, "sarvam_api_key", None)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        root_resp = await client.get("/")
        assert root_resp.status_code == 200
        assert root_resp.json()["build_stage"] == "day-1-foundation"
        assert root_resp.json()["status"] == "building"

        health_resp = await client.get("/api/health")
        assert health_resp.status_code == 200
        body = health_resp.json()
        assert body["status"] == "healthy"
        assert body["ai_provider"] == "sarvam"
        assert body["sarvam_stt_model"] == "saaras:v4"
        assert body["sarvam_tts_model"] == "bulbul:v4-flash"
        assert body["sarvam_llm_model"] == "sarvam-105b"


@pytest.mark.asyncio
async def test_residency_transport_allows_sarvam_and_blocks_unlisted_hosts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = get_settings()
    monkeypatch.setattr(s, "india_only_mode", True)
    allowlist = s.get_effective_india_endpoint_allowlist()
    assert is_host_allowlisted("api.sarvam.ai", allowlist)
    assert not is_host_allowlisted("unlisted-host.example.invalid", allowlist)

    calls: list[str] = []

    def _mock_inner(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, json={"ok": True})

    async with create_residency_async_client(
        inner_transport=httpx.MockTransport(_mock_inner)
    ) as client:
        ok = await client.post("https://api.sarvam.ai/v2/chat/completions", json={"ping": True})
        assert ok.status_code == 200

        with pytest.raises(IndiaResidencyViolationError):
            await client.post("https://unlisted-host.example.invalid/v1/chat", json={"ping": True})

    assert calls == ["https://api.sarvam.ai/v2/chat/completions"]


@pytest.mark.asyncio
async def test_with_retry_retries_transient_errors_and_stops_on_bad_request() -> None:
    attempts = 0

    async def _flaky() -> str:
        nonlocal attempts
        attempts += 1
        if attempts < 2:
            raise SarvamUnavailableError("temporary 503")
        return "ok"

    assert await with_retry("flaky_op", _flaky, max_retries=2, base_delay_seconds=0.01) == "ok"
    assert attempts == 2

    bad_attempts = 0

    async def _bad_request() -> str:
        nonlocal bad_attempts
        bad_attempts += 1
        raise SarvamInvalidRequestError("invalid payload")

    with pytest.raises(SarvamInvalidRequestError):
        await with_retry("bad_op", _bad_request, max_retries=2, base_delay_seconds=0.01)
    assert bad_attempts == 1
