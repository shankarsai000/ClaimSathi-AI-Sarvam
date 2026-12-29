"""Optional live end-to-end voice pipeline smoke test for Sarvam AI.

Requires `SARVAM_API_KEY` set in backend environment (incurs API usage).
Run manually with:
    python test_live_voice_pipeline.py
"""

import asyncio
import os
import sys

from app.integrations.sarvam import get_sarvam_config
from app.providers.speech import SarvamSpeechProvider
from app.providers.transcription import SarvamTranscriptionProvider, extract_claim_fields


async def run_live_pipeline() -> int:
    cfg = get_sarvam_config()
    if not cfg.is_configured:
        print("SKIPPED: SARVAM_API_KEY is not configured in environment.")
        return 0

    tts = SarvamSpeechProvider()
    stt = SarvamTranscriptionProvider()

    test_cases = [
        {
            "lang": "kn-IN",
            "text": "ನನ್ನ ಕಾರು ನಿನ್ನೆ ಬೆಂಗಳೂರು ಎಂ ಜಿ ರೋಡ್ ನಲ್ಲಿ ಅಪಘಾತವಾಗಿದೆ ಮತ್ತು ಮುಂದಿನ ಬಂಪರ್ ಜಖಂಗೊಂಡಿದೆ. ಪಾಲಿಸಿ ನಂಬರ್ ಕೆ ಎ 01 ಎಂ ಜೆ 4412.",
        },
        {
            "lang": "te-IN",
            "text": "నిన్న సాయంత్రం హైదరాబాద్ మాదాపూర్ వద్ద నా కార్ యాక్సిడెంట్ అయింది. ముందు బంపర్ పగిలిపోయింది. పాలసీ నంబర్ ఎం ఓ టి 2024 టి ఎస్ 98765.",
        },
        {
            "lang": "hi-IN",
            "text": "कल दोपहर को पुणे कोथरुड में मेरी कार का एक्सीडेंट हुआ, आगे का बम्पर टूट गया। पॉलिसी नंबर एम ओ टी 2026 एम एच 33901.",
        },
    ]

    print(f"Testing Live Sarvam AI Voice Pipeline (STT={cfg.stt_model}, TTS={cfg.tts_model})...")
    for tc in test_cases:
        print(f"\n=== Language: {tc['lang']} ===")
        audio_bytes = await tts.synthesize(text=tc["text"], language=tc["lang"])
        print(f"[SARVAM TTS OK] Generated {len(audio_bytes)} bytes WAV")

        stt_res = await stt.transcribe(audio_bytes=audio_bytes, language_code=tc["lang"])
        transcript = stt_res.get("transcript", "")
        print(f"[SARVAM STT OK] Language: {stt_res.get('detected_language')}")
        print(f"Transcript: \"{transcript}\"")

        extracted_fields, missing_fields = extract_claim_fields(transcript)
        for f in extracted_fields:
            print(f"  - {f.name}: \"{f.value}\" (confidence={f.confidence.value})")
        print(f"Missing fields count: {len(missing_fields)}")
    return 0


if __name__ == "__main__":
    if os.environ.get("RUN_SARVAM_LIVE") != "1":
        print("Set RUN_SARVAM_LIVE=1 and SARVAM_API_KEY to execute live Sarvam API checks.")
        sys.exit(0)
    sys.exit(asyncio.run(run_live_pipeline()))
