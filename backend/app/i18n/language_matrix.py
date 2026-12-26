"""Authoritative Language Capability Matrix & Strict Gate [S3.8][G-15][G-16].

No language may be offered to users (`enabled_for_users = True`) unless ALL of the following exist
and pass evaluation gates:
1. STT provider support
2. TTS voice support
3. Slot extraction & read-back templates
4. Localized DPDP privacy notice with version & SHA-256 hash
5. Complete dossier localization (`DOSSIER_I18N`) & frontend UI (`i18n.tsx`)
6. End-to-end eval gate pass
"""

from __future__ import annotations

import hashlib
from typing import Any, Dict, List, Optional

from fastapi import HTTPException

PRIVACY_NOTICE_VERSION = "dpdp-v1.0"

_PRIVACY_NOTICES: Dict[str, str] = {
    "en-IN": (
        "ClaimSathi AI Privacy Notice (dpdp-v1.0): We collect your voice recording, verbatim statement, "
        "claim details, and vehicle photos strictly to prepare and verify this motor insurance claim. "
        "Your original audio and statement are preserved with cryptographic integrity. "
        "You may withdraw consent at any time with one click; statutory audit logs remain retained as required by applicable Indian law."
    ),
    "hi-IN": (
        "क्लेमसाथी AI गोपनीयता सूचना (dpdp-v1.0): हम आपकी आवाज़ रिकॉर्डिंग, मूल बयान, क्लेम विवरण और वाहन की तस्वीरें "
        "केवल इस मोटर बीमा क्लेम को तैयार और सत्यापित करने के लिए एकत्र करते हैं। आपकी मूल ऑडियो और बयान क्रिप्टोग्राफ़िक "
        "सुरक्षा के साथ सहेजे जाते हैं। आप कभी भी एक क्लिक में सहमति वापस ले सकते हैं।"
    ),
    "kn-IN": (
        "ಕ್ಲೈಮ್‌ಸಾಥಿ AI ಗೌಪ್ಯತಾ ಸೂಚನೆ (dpdp-v1.0): ಈ ಮೋಟಾರ್ ವಿಮಾ ಕ್ಲೈಮ್ ಅನ್ನು ಸಿದ್ಧಪಡಿಸಲು ಮತ್ತು ಪರಿಶೀಲಿಸಲು ಮಾತ್ರ ನಾವು "
        "ನಿಮ್ಮ ಧ್ವನಿ ರೆಕಾರ್ಡಿಂಗ್, ಮೂಲ ಹೇಳಿಕೆ, ಕ್ಲೈಮ್ ವಿವರಗಳು ಮತ್ತು ವಾಹನದ ಫೋಟೋಗಳನ್ನು ಸಂಗ್ರಹಿಸುತ್ತೇವೆ. ನಿಮ್ಮ ಮೂಲ ಆಡಿಯೋ "
        "ಮತ್ತು ಹೇಳಿಕೆಯನ್ನು ಸುರಕ್ಷಿತವಾಗಿ ಸಂರಕ್ಷಿಸಲಾಗುತ್ತದೆ. ನೀವು ಯಾವುದೇ ಸಮಯದಲ್ಲಿ ಒಂದು ಕ್ಲಿಕ್‌ನಲ್ಲಿ ಸಮ್ಮತಿಯನ್ನು ಹಿಂಪಡೆಯಬಹುದು."
    ),
    "te-IN": (
        "క్లెయిమ్‌సాథీ AI గోప్యతా ప్రకటన (dpdp-v1.0): ఈ మోటార్ బీమా క్లెయిమ్‌ను సిద్ధం చేయడానికి మరియు ధృవీకరించడానికి మాత్రమే "
        "మేము మీ వాయిస్ రికార్డింగ్, అసలు వాంగ్మూలం, క్లెయిమ్ వివరాలు మరియు వాహన ఫోటోలను సేకరిస్తాము. మీరు ఎప్పుడైనా "
        "ఒక క్లిక్‌తో మీ సమ్మతిని ఉపసంహరించుకోవచ్చు."
    ),
    "ta-IN": (
        "கிளைம்சாத்தி AI தனியுரிமை அறிவிப்பு (dpdp-v1.0): இந்த மோட்டார் காப்பீட்டு கோரிக்கையைத் தயாரிக்கவும் சரிபார்க்கவும் மட்டுமே "
        "உங்கள் குரல் பதிவு, மூல வாக்குமூலம், கோரிக்கை விவரங்கள் மற்றும் வாகனப் புகைப்படங்களைச் சேகரிக்கிறோம். "
        "நீங்கள் எப்போது வேண்டுமானாலும் ஒரே கிளிக்கில் சம்மதத்தைத் திரும்பப் பெறலாம்."
    ),
}


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _build_entry(
    *,
    code: str,
    short_code: str,
    name: str,
    native_name: str,
    stt_provider: Optional[str],
    tts_voice: Optional[str],
    slots_supported: bool,
    dossier_i18n_complete: bool,
    eval_gate_passed: bool,
    disabled_reason: Optional[str] = None,
) -> Dict[str, Any]:
    notice_text = _PRIVACY_NOTICES.get(code)
    has_notice = notice_text is not None
    enabled = bool(
        stt_provider
        and tts_voice
        and slots_supported
        and has_notice
        and dossier_i18n_complete
        and eval_gate_passed
        and not disabled_reason
    )
    return {
        "code": code,
        "short_code": short_code,
        "name": name,
        "native_name": native_name,
        "stt_provider": stt_provider,
        "tts_voice": tts_voice,
        "slots_supported": slots_supported,
        "privacy_notice_version": PRIVACY_NOTICE_VERSION if has_notice else None,
        "privacy_notice_sha256": _sha256_text(notice_text) if notice_text else None,
        "dossier_i18n_complete": dossier_i18n_complete,
        "eval_gate_passed": eval_gate_passed,
        "enabled_for_users": enabled,
        "disabled_reason": None if enabled else (disabled_reason or "Incomplete end-to-end language readiness."),
    }


LANGUAGE_CAPABILITY_MATRIX: List[Dict[str, Any]] = [
    _build_entry(
        code="en-IN",
        short_code="en",
        name="English (India)",
        native_name="English",
        stt_provider="sarvam-saaras-v4",
        tts_voice="sanchita_en_insurance",
        slots_supported=True,
        dossier_i18n_complete=True,
        eval_gate_passed=True,
    ),
    _build_entry(
        code="hi-IN",
        short_code="hi",
        name="Hindi / Hinglish",
        native_name="हिन्दी",
        stt_provider="sarvam-saaras-v4",
        tts_voice="aparna_hi_customer",
        slots_supported=True,
        dossier_i18n_complete=True,
        eval_gate_passed=True,
    ),
    _build_entry(
        code="kn-IN",
        short_code="kn",
        name="Kannada",
        native_name="ಕನ್ನಡ",
        stt_provider="sarvam-saaras-v4",
        tts_voice="chaitra_kn_conversation",
        slots_supported=True,
        dossier_i18n_complete=True,
        eval_gate_passed=True,
    ),
    _build_entry(
        code="te-IN",
        short_code="te",
        name="Telugu",
        native_name="తెలుగు",
        stt_provider="sarvam-saaras-v4",
        tts_voice="kavitha_te_conversation",
        slots_supported=True,
        dossier_i18n_complete=True,
        eval_gate_passed=True,
    ),
    _build_entry(
        code="ta-IN",
        short_code="ta",
        name="Tamil",
        native_name="தமிழ்",
        stt_provider="sarvam-saaras-v4",
        tts_voice="gokul_ta_narration",
        slots_supported=True,
        dossier_i18n_complete=True,
        eval_gate_passed=True,
    ),
    _build_entry(
        code="mr-IN",
        short_code="mr",
        name="Marathi",
        native_name="मराठी",
        stt_provider="sarvam-saaras-v4",
        tts_voice=None,
        slots_supported=False,
        dossier_i18n_complete=False,
        eval_gate_passed=False,
        disabled_reason="Pending localized privacy notice, complete DOSSIER_I18N, frontend UI, and eval gate pass.",
    ),
    _build_entry(
        code="bn-IN",
        short_code="bn",
        name="Bengali",
        native_name="বাংলা",
        stt_provider="sarvam-saaras-v4",
        tts_voice=None,
        slots_supported=False,
        dossier_i18n_complete=False,
        eval_gate_passed=False,
        disabled_reason="Pending localized privacy notice, complete DOSSIER_I18N, frontend UI, and eval gate pass.",
    ),
    _build_entry(
        code="gu-IN",
        short_code="gu",
        name="Gujarati",
        native_name="ગુજરાતી",
        stt_provider="sarvam-saaras-v4",
        tts_voice=None,
        slots_supported=False,
        dossier_i18n_complete=False,
        eval_gate_passed=False,
        disabled_reason="Pending localized privacy notice, complete DOSSIER_I18N, frontend UI, and eval gate pass.",
    ),
    _build_entry(
        code="ml-IN",
        short_code="ml",
        name="Malayalam",
        native_name="മലയാളം",
        stt_provider="sarvam-saaras-v4",
        tts_voice=None,
        slots_supported=False,
        dossier_i18n_complete=False,
        eval_gate_passed=False,
        disabled_reason="Pending localized privacy notice, complete DOSSIER_I18N, frontend UI, and eval gate pass.",
    ),
    _build_entry(
        code="pa-IN",
        short_code="pa",
        name="Punjabi",
        native_name="ਪੰਜਾਬੀ",
        stt_provider="sarvam-saaras-v4",
        tts_voice=None,
        slots_supported=False,
        dossier_i18n_complete=False,
        eval_gate_passed=False,
        disabled_reason="Pending localized privacy notice, complete DOSSIER_I18N, frontend UI, and eval gate pass.",
    ),
    _build_entry(
        code="ur-IN",
        short_code="ur",
        name="Urdu",
        native_name="اردو",
        stt_provider=None,
        tts_voice=None,
        slots_supported=False,
        dossier_i18n_complete=False,
        eval_gate_passed=False,
        disabled_reason="Not enabled: pending verified Indian STT/TTS parity, localized privacy notice, dossier RTL support, and eval gate pass.",
    ),
]

_MATRIX_BY_CODE: Dict[str, Dict[str, Any]] = {row["code"]: row for row in LANGUAGE_CAPABILITY_MATRIX}
_SHORT_TO_FULL: Dict[str, str] = {
    row["short_code"]: row["code"] for row in LANGUAGE_CAPABILITY_MATRIX
}
_ALIAS_MAP: Dict[str, str] = {
    "hinglish": "hi-IN",
    "kanglish": "kn-IN",
    "tenglish": "te-IN",
    "tanglish": "ta-IN",
    "english": "en-IN",
    "hindi": "hi-IN",
    "kannada": "kn-IN",
    "telugu": "te-IN",
    "tamil": "ta-IN",
    "urdu": "ur-IN",
    "marathi": "mr-IN",
    "bengali": "bn-IN",
    "gujarati": "gu-IN",
    "malayalam": "ml-IN",
    "punjabi": "pa-IN",
}


def normalize_language_code(lang: Optional[str]) -> str:
    raw = (lang or "").strip()
    if not raw:
        return "en-IN"
    low = raw.lower()
    if low == "indic-auto":
        return "indic-auto"
    if low in _ALIAS_MAP:
        return _ALIAS_MAP[low]
    if low in _SHORT_TO_FULL:
        return _SHORT_TO_FULL[low]
    parts = low.replace("_", "-").split("-")
    if len(parts) >= 2:
        cand = f"{parts[0]}-{parts[1].upper()}"
        if cand in _MATRIX_BY_CODE:
            return cand
        if parts[0] in _SHORT_TO_FULL:
            return _SHORT_TO_FULL[parts[0]]
    return raw


def get_language_entry(lang: Optional[str]) -> Optional[Dict[str, Any]]:
    norm = normalize_language_code(lang)
    if norm == "indic-auto":
        return None
    return _MATRIX_BY_CODE.get(norm)


def get_language_matrix(*, enabled_only: bool = False) -> List[Dict[str, Any]]:
    if enabled_only:
        return [dict(row) for row in LANGUAGE_CAPABILITY_MATRIX if row["enabled_for_users"]]
    return [dict(row) for row in LANGUAGE_CAPABILITY_MATRIX]


def is_language_enabled(lang: Optional[str], *, allow_auto: bool = True) -> bool:
    if not lang:
        return True
    norm = normalize_language_code(lang)
    if norm == "indic-auto":
        return allow_auto
    entry = _MATRIX_BY_CODE.get(norm)
    return bool(entry and entry["enabled_for_users"])


def assert_language_enabled(lang: Optional[str], *, allow_auto: bool = True) -> str:
    norm = normalize_language_code(lang)
    if norm == "indic-auto":
        if allow_auto:
            return "indic-auto"
        raise HTTPException(
            status_code=400,
            detail="Explicit enabled language code is required (e.g. en-IN, hi-IN, kn-IN, te-IN, ta-IN).",
        )
    entry = _MATRIX_BY_CODE.get(norm)
    if not entry:
        enabled_codes = ", ".join(r["code"] for r in LANGUAGE_CAPABILITY_MATRIX if r["enabled_for_users"])
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported language '{lang}'. Enabled languages: {enabled_codes}.",
        )
    if not entry["enabled_for_users"]:
        enabled_codes = ", ".join(r["code"] for r in LANGUAGE_CAPABILITY_MATRIX if r["enabled_for_users"])
        raise HTTPException(
            status_code=400,
            detail=(
                f"Language '{entry['code']}' ({entry['name']}) is currently disabled: "
                f"{entry['disabled_reason']} Enabled languages: {enabled_codes}."
            ),
        )
    return entry["code"]


def get_privacy_notice(lang: Optional[str]) -> Dict[str, str]:
    norm = assert_language_enabled(lang or "en-IN", allow_auto=False)
    text = _PRIVACY_NOTICES[norm]
    return {
        "language": norm,
        "privacy_notice_version": PRIVACY_NOTICE_VERSION,
        "text": text,
        "sha256": _sha256_text(text),
    }
