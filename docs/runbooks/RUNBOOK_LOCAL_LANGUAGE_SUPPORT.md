# Local-Language Support & Escalation Runbook (`S5.5`)

## 1. Supported Production Languages (Capability-Gated)
Exactly **5** languages are enabled across STT, TTS, read-back confirmation, and localized dossier rendering:
- `en-IN` (English — India)
- `hi-IN` (Hindi)
- `kn-IN` (Kannada)
- `te-IN` (Telugu)
- `ta-IN` (Tamil)

Disabled languages (such as `ur-IN`) are blocked cleanly (`HTTP 400` / WebSocket `4400`) until passing Slot F1 `>= 0.95` and read-back exact match `>= 0.98`.

## 2. Escalation Flow for Regional-Language Callers
1. **Read-Back Mismatch (> 2 correction turns):** Switch caller to assisted desk callback (`desk_review` queue), preserving the original WORM audio recording (`original_audio_s3_key`) as the authoritative statement.
2. **8 kHz Roadside Noise:** Trigger SMS/WhatsApp single-use live-capture link (`POST /api/v1/telephony/inbound` handoff) so the claimant can confirm details visually on screen.
3. **Garage / Agent Assistance:** Partner `filer` staff may file on behalf of the claimant using `/workspace` (`on_behalf_claims`) with customer OTP consent.
4. **Regression Detected:** Disable the affected language flag in `backend/app/i18n.py`, log root cause in `docs/pilot/SHADOW_PILOT_REPORT.md`, add failing phrase to `eval/datasets/voice/manifest.jsonl`, and re-run `eval/run_eval.py --mode full --slice telephony_8khz`.
