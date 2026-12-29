"""Opt-in live Sarvam AI integration tests.

Skipped automatically unless BOTH `SARVAM_API_KEY` is configured AND `RUN_SARVAM_LIVE=1`.
"""

from __future__ import annotations

import os

import pytest

from app.integrations.sarvam import (
    SarvamBulbulTTS,
    SarvamChat,
    get_sarvam_config,
)

pytestmark = pytest.mark.sarvam_live


def _require_live_key() -> None:
    if os.environ.get("RUN_SARVAM_LIVE") != "1":
        pytest.skip("Set RUN_SARVAM_LIVE=1 to run live Sarvam API tests (consumes credits).")
    if not get_sarvam_config().is_configured:
        pytest.skip("SARVAM_API_KEY is not configured.")


@pytest.mark.asyncio
async def test_live_sarvam_tts_smoke():
    _require_live_key()
    tts = SarvamBulbulTTS()
    res = await tts.synthesize("Hello from ClaimSathi AI.", language_code="en-IN", sample_rate_hz=8000)
    assert len(res.audio_bytes) > 100


@pytest.mark.asyncio
async def test_live_sarvam_chat_v2_json_smoke():
    _require_live_key()
    chat = SarvamChat()
    res = await chat.complete_json(
        system_prompt="Respond strictly as JSON with key 'status' set to 'ok'.",
        user_prompt="ping",
        max_tokens=64,
    )
    assert isinstance(res.parsed_json, dict)
