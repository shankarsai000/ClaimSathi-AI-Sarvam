"""
Stateful Human-Like Conversational Claim Assistant & Cognitive Reasoning Engine.
Combines:
- Layer 0: Silence / non-speech guard so silent recordings never fire scripts.
- Single external LLM provider: Sarvam AI 105B (`sarvam-105b-conversations` / `sarvam-105b`)
  via Chat Completions V2 (`POST /v2/chat/completions`).
- Local Deterministic 4-Stage Cognitive & Emotional Engine: Sub-10ms rule-based
  reasoning when Sarvam is unconfigured/unavailable (no external fallback provider).
- Plain-text spoken output tailored for Sarvam Bulbul v4 Flash TTS.
"""

from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple

import httpx

from ..config import get_settings
from ..database import get_organisation_processing_mode
from ..models import ClaimField, ConversationalReasoningTrace, FieldConfidence
from ..observability import observe_stage_latency, record_cost_entry, record_provider_failure
from ..integrations.sarvam import (
    SarvamChat,
    SarvamNotConfiguredError,
    get_sarvam_config,
    is_valid_api_key,
)
from ..privacy import (
    IndiaResidencyViolationError,
    RedactionSession,
    assert_egress_allowed,
)
from ..prompts import DEFAULT_INTAKE_PROMPT_VERSION, load_intake_prompt, wrap_untrusted_utterance
from .llm_contract import (
    build_deterministic_slot_records,
    detect_prompt_injection,
    validate_and_ground_llm_slots,
)
from .speech import strip_audio_tags
from .transcription import (
    FIELD_QUESTIONS,
    _extract_universal_indian_registration,
    detect_conversation_language,
    extract_claim_fields,
    extract_group_a_motor_slots,
    extract_multimodal_slots,
    validate_and_normalize_field_answer,
)

logger = logging.getLogger("claimsathi.conversation")

FIELD_ORDER = [
    "policy_reference",
    "vehicle_type",
    "incident_location",
    "incident_date",
    "damage_description",
]

HIGH_IMPACT_CUES = [
    "truck", "lorry", "bus", "highway", "flyover", "fell", "fall", "gir gaya",
    "gir pada", "hurt", "injured", "injury", "hospital", "ambulance", "blood",
    "chot", "fracture", "head on", "head-on", "high speed", "fast", "airbag",
    "flipped", "overturned", "bura accident", "major accident", "bad accident",
    "crashed hard", "smashed", "బస్సు", "లారీ", "గాయం", "ಹೆದ್ದಾರಿ", "ಗಾಯ",
]

SAFETY_CONFIRMED_CUES = [
    "i am fine", "i'm fine", "i am okay", "i'm okay", "i am safe", "i'm safe",
    "no injury", "no injuries", "no one hurt", "nobody hurt", "unhurt", "all safe",
    "we are safe", "main theek", "hum theek", "sab theek", "surakshit",
    "kshemavaagiddini", "safe ga unnanu", "బాగున్నాను", "ಕ್ಷೇಮ",
]

FRUSTRATED_OR_CONFUSED_CUES = [
    "already told", "i just said", "how many times", "confused", "don't know",
    "do not know", "not sure", "pata nahi", "samajh nahi", "why are you asking",
]

_PURE_GREETING_RE = re.compile(
    r"^(?:hi+|hello+|hey+|hlo|namaste|namaskara|namaskar|namaskaram|nomoshkar|vanakkam|vanakam|salam|kem cho|sat sri akal|"
    r"good morning|good afternoon|good evening|good night|kaise ho|kya haal|"
    r"can you hear me|am i audible|are you there|anyone there|testing|test|mic test|mic check|"
    r"हलो|हेलो|हैलो|हाय|हॅलो|नमस्ते|नमस्कार|హలో|హాయ్|నమస్కారం|నమస్తే|ಹಲೋ|ಹಾಯ್|ನಮಸ್ಕಾರ|ನಮಸ್ತೆ|"
    r"ஹலோ|ஹாய்|வணக்கம்|ഹലോ|നമസ്കാരം|হ্যালো|নমস্কার|હેલો|નમસ્તે|ਹੈਲੋ|ਸਤਿ ਸ੍ਰੀ ਅਕਾਲ|السلام علیکم)"
    r"(?:\s+(?:claimsathi|claim sathi|ji|जी|bro|sir|maam|madam|there|bhai))?[\s?!.,।]*$",
    re.IGNORECASE,
)

_IGNORED_LLM_FIELD_VALUES = frozenset({
    "", "null", "none", "unknown", "n/a", "na", "not mentioned", "not provided",
    "unspecified", "ka-17-ea-4590", "ts-09-ea-4590", "ka-01-mj-2026",
})

_WORD_RE = re.compile(r"[\w\u0600-\u06FF\u0900-\u0DFF]")


def has_meaningful_words(text: Optional[str]) -> bool:
    """Check whether transcript/text contains at least one word or Indic character."""
    return bool(_WORD_RE.search((text or "").strip()))


def build_claim_fields_state(
    known_map: Dict[str, Optional[str]],
    resolved_lang: str = "en-IN",
) -> Tuple[List[ClaimField], List[str]]:
    """Build ClaimField objects and missing field keys from a field dictionary."""
    missing = [k for k in FIELD_ORDER if not known_map.get(k)]
    final_fields: List[ClaimField] = []
    for name in FIELD_ORDER:
        meta = FIELD_QUESTIONS[name]
        val = known_map.get(name)
        conf = FieldConfidence.HIGH if val else FieldConfidence.MISSING
        follow_up = (
            (meta.get("by_lang", {}).get(resolved_lang) or meta["question"])
            if not val
            else None
        )
        final_fields.append(
            ClaimField(
                name=name,
                label=meta["label"],
                value=val,
                confidence=conf,
                is_edited=False,
                follow_up_question=follow_up,
            )
        )
    return final_fields, missing


def _pick_variant(variants: List[str], history: List[Dict[str, str]]) -> str:
    """Choose a natural response phrasing not recently used in conversation history."""
    recent_texts = " ".join(
        (h.get("text") or "").lower()
        for h in history
        if h.get("sender") == "assistant"
    )
    for v in variants:
        snippet = v[:28].lower()
        if snippet not in recent_texts:
            return v
    return variants[len(history) % len(variants)]


def _is_conversational_question(text: str) -> bool:
    q_low = (text or "").strip().lower()
    if "?" in q_low:
        return True
    markers = [
        "why do you need", "what is", "what do you mean", "how long", "how much",
        "can i", "do i need", "explain", "meaning", "matlab kya", "kyu chahiye",
        "kya hai", "ಅಂದರೆ ಏನು", "ಯಾಕೆ ಬೇಕು", "అంటే ఏంటి", "ఎందుకు",
        "என்றால் என்ன", "ஏன்", "என்ன", "म्हणजे काय", "का पाहिजे", "काय आहे", "എന്താണ്",
    ]
    return any(m in q_low for m in markers)


def _is_pure_greeting_or_mic_check(text: str) -> bool:
    clean = (text or "").strip()
    if not clean:
        return False
    if _PURE_GREETING_RE.match(clean):
        return True
    low = clean.lower()
    mic_phrases = [
        "can you hear me", "am i audible", "are you there", "mic check", "mic test", "how are you",
        "meri aawaz aa rahi hai", "aawaz aa rahi", "kelistidya", "kelistideya",
        "vinipistunda", "vinapadutunda", "ketkiratha", "kekutha", "aawaz yete ka",
        "கேட்கிறதா", "ऐकू येतंय का", "వినిపిస్తుందా", "ಕೇಳಿಸುತ್ತಿದೆಯಾ", "आवाज आ रही है",
    ]
    return len(low.split()) <= 7 and any(p in low for p in mic_phrases)


_PRIOR_SAFETY_MARKERS = (
    "are you safe", "are you okay", "are you alright", "are you unhurt", "not hurt",
    "surakshit", "theek", "kshemavaagiddira", "safe ga", "safe-aa", "bathiramaaga",
    "surakshit aahat", "సురక్షిత", "సేఫ్", "ಕ್ಷೇಮ", "सुरक्षित", "பத்திரமாக",
)


def _has_prior_safety_empathy(history: List[Dict[str, str]]) -> bool:
    """Return True if the assistant has already checked on the user's personal safety earlier."""
    for h in history:
        if h.get("sender") == "assistant":
            txt = (h.get("text") or "").lower()
            if any(m in txt for m in _PRIOR_SAFETY_MARKERS):
                return True
    return False


def _analyze_cognitive_reasoning(
    current_text: str,
    history: List[Dict[str, str]],
    merged_fields: Dict[str, Optional[str]],
    newly_captured: Dict[str, str],
    missing_fields: List[str],
    is_first_turn: bool,
) -> ConversationalReasoningTrace:
    """
    Execute a 4-stage human-like cognitive & emotional reasoning pass:
    1. Emotional & personal safety triage
    2. Causal mechanics inference (how/why the accident occurred)
    3. Drivability & roadside risk assessment
    4. Physical plausibility & contradiction check
    """
    cur_low = (current_text or "").lower()
    all_user_text = " ".join(
        [(h.get("text") or "") for h in history if h.get("sender") == "user"] + [current_text]
    ).lower()

    # 1. Emotional & Safety Triage
    if any(c in cur_low for c in SAFETY_CONFIRMED_CUES):
        detected_emotion = "relieved_safe"
        empathy_cue = "Customer confirmed personal safety — expressing genuine relief & warmth"
        safety_check_status = "confirmed_safe"
        speech_rate = 0.98
        speech_pitch = 1.02
    elif any(c in cur_low for c in HIGH_IMPACT_CUES):
        detected_emotion = "distressed_high_impact"
        empathy_cue = "High-impact collision or injury risk — prioritizing human safety & calm reassurance"
        safety_check_status = "urgent_safety_inquiry"
        speech_rate = 0.93
        speech_pitch = 0.96
    elif any(c in cur_low for c in FRUSTRATED_OR_CONFUSED_CUES):
        detected_emotion = "frustrated_or_confused"
        empathy_cue = "Customer sounds stressed or uncertain — responding with patience & clear guidance"
        safety_check_status = "routine"
        speech_rate = 0.95
        speech_pitch = 0.98
    elif _is_pure_greeting_or_mic_check(current_text) and not newly_captured:
        detected_emotion = "warm_friendly"
        empathy_cue = "Friendly greeting or mic check — welcoming user naturally without assuming an accident"
        safety_check_status = "routine"
        speech_rate = 1.02
        speech_pitch = 1.03
    elif is_first_turn or "accident" in cur_low or "crashed" in cur_low or "hit" in cur_low:
        detected_emotion = "anxious_roadside"
        empathy_cue = "Roadside accident report — offering empathetic support & checking wellbeing"
        safety_check_status = "routine"
        speech_rate = 0.96
        speech_pitch = 0.99
    else:
        detected_emotion = "calm_informative"
        empathy_cue = "Attentive human listening — validating details & reasoning about claim completeness"
        safety_check_status = "routine"
        speech_rate = 1.0
        speech_pitch = 1.0

    # 2. Causal Inference (How / Why the accident happened)
    inferred_cause: Optional[str] = None
    rear_cues = ["from behind", "rear ended", "rear-ended", "hit from back", "back side hit", "piche se", "पीछे से", "వెనక నుండి", "ಹಿಂದಿನಿಂದ", "பின்னால்"]
    front_cues = ["head on", "head-on", "from front", "saamne se", "सामने से", "ముందు నుండి", "ಮುಂದಿನಿಂದ"]
    skid_cues = ["skid", "skidded", "slipped", "wet road", "rain", "gravel", "oil on road", "lost balance", "fisal", "फिसल", "స్కిడ్", "ಜಾರಿ"]
    parked_cues = ["parked", "standing", "parking", "khadi gaadi", "पार्क", "పార్కింగ్"]
    hazard_cues = ["pothole", "dog", "cattle", "cow", "animal", "divider", "pillar", "pole", "tree", "wall", "barricade", "गड्ढा"]
    collision_cues = ["hit by", "collided", "rammed", "auto", "car hit", "bike hit", "truck", "lorry", "bus", "signal", "turning", "takkar", "thok", "గుద్దింది", "ಡಿಕ್ಕಿ"]

    if any(c in all_user_text for c in rear_cues):
        inferred_cause = "Rear-end impact"
    elif any(c in all_user_text for c in skid_cues):
        inferred_cause = "Road skid / loss of traction"
    elif any(c in all_user_text for c in parked_cues):
        inferred_cause = "Struck while parked"
    elif any(c in all_user_text for c in hazard_cues):
        inferred_cause = "Road hazard / obstacle impact"
    elif any(c in all_user_text for c in front_cues):
        inferred_cause = "Frontal collision"
    elif any(c in all_user_text for c in collision_cues):
        inferred_cause = "Third-party vehicle collision"

    # 3. Drivability & Roadside Safety Reasoning
    damage_context = f"{all_user_text} {(merged_fields.get('damage_description') or '').lower()}"
    non_drivable_cues = [
        "axle", "radiator", "fork", "wheel bent", "wheel jammed", "engine",
        "chassis", "steering", "suspension", "can't ride", "cannot ride",
        "not drivable", "cannot drive", "towing", "oil leak", "coolant",
        "airbag", "handle bent", "front wheel",
    ]
    caution_cues = ["headlamp", "headlight", "windshield", "brake", "clutch", "tyre", "tire", "fender", "bumper"]
    minor_cues = ["scratch", "minor dent", "mirror", "indicator"]

    if any(c in damage_context for c in non_drivable_cues):
        drivability_assessment = "non_drivable_towing_recommended"
    elif any(c in damage_context for c in caution_cues):
        drivability_assessment = "caution_check_before_riding"
    elif any(c in damage_context for c in minor_cues):
        drivability_assessment = "likely_drivable"
    else:
        drivability_assessment = "unknown"

    # 4. Physical Plausibility & Contradiction Check
    front_part_cues = ["headlamp", "headlight", "front bumper", "bonnet", "front mudguard", "front fender", "front fork", "windshield", "radiator"]
    rear_part_cues = ["tail light", "taillight", "rear bumper", "dicky", "dickie", "boot", "back door", "tailgate"]

    has_rear_hit = any(c in all_user_text for c in rear_cues)
    has_front_hit = any(c in all_user_text for c in front_cues)
    has_front_damage = any(c in damage_context for c in front_part_cues)
    has_rear_damage = any(c in damage_context for c in rear_part_cues)

    plausibility_note = "Consistent narrative mechanics"
    causal_question_asked: Optional[str] = None

    if has_rear_hit and has_front_damage and not has_rear_damage:
        plausibility_note = "Rear impact reported with front-end damage — checking if vehicle was pushed forward into an obstacle"
        causal_question_asked = "Clarifying secondary forward impact after rear-end hit"
    elif has_front_hit and has_rear_damage and not has_front_damage:
        plausibility_note = "Frontal collision reported with rear-only damage — verifying impact direction for surveyor"
        causal_question_asked = "Clarifying impact mechanics between frontal hit and rear damage"
    elif drivability_assessment == "non_drivable_towing_recommended":
        plausibility_note = "Critical mechanical/structural damage detected — advising against riding/driving"
        causal_question_asked = "Advising roadside caution & checking if towing support is needed"
    elif merged_fields.get("damage_description") and not inferred_cause:
        plausibility_note = "Damaged parts identified; cause of loss (collision vs. skid vs. parked hit) can enrich surveyor dossier"
        causal_question_asked = "Asking how the impact occurred to establish cause of loss"

    # 5. Build Transparent Internal Thought Monologue
    captured_list = [f"{k}={v}" for k, v in newly_captured.items() if v]
    known_list = [k for k, v in merged_fields.items() if v]
    thought_parts: List[str] = []

    if detected_emotion == "warm_friendly":
        thought_parts.append("User greeted or checked audio without reporting an incident yet; responding warmly and inviting them to share whenever ready.")
    elif detected_emotion == "distressed_high_impact":
        thought_parts.append("The customer described a high-impact or potentially dangerous accident, so I must check on their personal safety first.")
    elif detected_emotion == "relieved_safe":
        thought_parts.append("The customer confirmed they are safe, so I should express genuine relief before continuing.")
    elif is_first_turn:
        thought_parts.append("This is the customer's initial accident report; I should respond with warmth and empathy.")

    if captured_list:
        thought_parts.append(f"Captured in this turn: {', '.join(captured_list)} (total known: {len(known_list)}/5 core fields).")
    if inferred_cause:
        thought_parts.append(f"Inferred cause of loss: {inferred_cause}.")
    if "Rear impact reported" in plausibility_note or "Frontal collision reported" in plausibility_note:
        thought_parts.append(f"Plausibility check: {plausibility_note}.")
    elif drivability_assessment == "non_drivable_towing_recommended":
        thought_parts.append("Damage suggests the vehicle may not be safe to drive/ride, so I should mention roadside safety/towing.")

    if detected_emotion != "warm_friendly":
        if missing_fields:
            thought_parts.append(f"Still needed: {', '.join(missing_fields)} — I will ask naturally without repeating any captured details.")
        else:
            thought_parts.append("All 5 core fields are complete; I can reassure the customer and guide them to Step 2 photo verification.")

    return ConversationalReasoningTrace(
        detected_emotion=detected_emotion,
        empathy_cue=empathy_cue,
        safety_check_status=safety_check_status,
        inferred_cause=inferred_cause,
        drivability_assessment=drivability_assessment,
        plausibility_note=plausibility_note,
        causal_question_asked=causal_question_asked,
        thought_process=" ".join(thought_parts),
        speech_rate=speech_rate,
        speech_pitch=speech_pitch,
        llm_provider="local-cognitive",
        detected_intent="greeting" if detected_emotion == "warm_friendly" else "claim_intake",
    )


def _format_greeting_reply(lang: str, history: List[Dict[str, str]]) -> str:
    """Warm, unscripted-feeling greeting when user simply says hello or checks microphone."""
    if lang.startswith("hi"):
        return _pick_variant([
            "Namaste! Haan, main aapko bilkul saaf sun sakta hoon. Aap kaise hain? Aaram se batayein, kya aap kisi gaadi ke claim ke liye baat kar rahe hain ya kuch poochna chahte hain?",
            "Hello ji! Aawaz bilkul clear aa rahi hai. Main ClaimSathi hoon — batayein main aaj aapki kis tarah madad kar sakta hoon?",
        ], history)
    if lang.startswith("kn"):
        return "Namaskara! Neevu maataaduvudu spashtavaagi kelisuttide. Naanu hege sahaya maadabahudu heli."
    if lang.startswith("te"):
        return "Namaskaram! Mee maata naaku clear ga vinipistondi. Cheppandi, nenu meeku ela sahayam cheyagalanu?"
    if lang.startswith("ta"):
        return "Vanakkam! Neenga pesuvathu thelivaaga kekkuthu. Sollunga, naan ungalukku eppadi udhava mudiyum?"
    if lang.startswith("mr"):
        return "Namaskar! Tumcha aawaz spashṭa yetoy. Tumhala claim sathi kashi madat karu shakto te sanga."
    return _pick_variant([
        "Hey there! Yes, I can hear you loud and clear. How can I help you today — would you like to walk me through what happened, or do you have a question first?",
        "Hello! I'm right here and listening clearly. Take your time — tell me what's going on or ask me anything.",
    ], history)


def _format_reasoning_insight(
    trace: ConversationalReasoningTrace,
    lang: str,
    missing: List[str],
    history: List[Dict[str, str]],
) -> str:
    """
    Generate an empathetic human reasoning reaction or causal follow-up when
    contradictions or critical drivability risks are spotted.
    """
    prior_assistant = " ".join(
        (h.get("text") or "").lower() for h in history if h.get("sender") == "assistant"
    )

    if "Rear impact reported" in trace.plausibility_note and "pushed" not in prior_assistant and "aage" not in prior_assistant:
        if lang.startswith("hi"):
            return "Ek choti si baat surveyor ke liye samajhna chahta hoon — kyunki takkar piche se lagi thi, kya uske jhatke se gaadi aage kisi cheez se takra gayi jisse aage ka hissa toot gaya?"
        if lang.startswith("kn"):
            return "Surveyor ge spashtavaagi tilisalu ondu prashne — hindininda dikki aadaga vaahana munde yavudadaru vastuvige taagi mundina bhaaga damage aayite?"
        if lang.startswith("te"):
            return "Surveyor ki clear ga undataniki oka chinna vishayam — venaka nundi guddinappudu vehicle mundu edaina tagili front damage ayyinda?"
        if lang.startswith("ta"):
            return "Surveyor ku thelivaaga puriya oru chinna kelvi — pinnaal irunthu idithathil vaganam munnaal ethilavathu mothi mun pakkam damage aanatha?"
        return "Just so I can explain the impact clearly to the surveyor — since you were hit from behind, did the force push your vehicle forward into something in front, causing the front damage?"

    if "Frontal collision reported" in trace.plausibility_note and "rear damage" not in prior_assistant:
        if lang.startswith("hi"):
            return "Surveyor ki report ke liye ek chota sa clarification — saamne ki takkar ke baad piche ke hisse mein nuksaan kaise aaya, kya piche se bhi kisi gaadi ne thoka?"
        return "Just to make sure the surveyor has the full story — since it was a frontal collision, did another vehicle also hit you from behind causing the rear damage?"

    if (
        trace.drivability_assessment == "non_drivable_towing_recommended"
        and "towing" not in prior_assistant
        and "safe to ride" not in prior_assistant
        and "chalana safe" not in prior_assistant
    ):
        if lang.startswith("hi"):
            return "Is damage ke saath gaadi chalana khatarnak ho sakta hai, isliye kripya isey wahin surakshit khada rakhein — hum claim mein towing support bhi note kar rahe hain."
        if lang.startswith("kn"):
            return "Ee damage jothe vaahana chalayisuvudu safe alla, dayavittu surakshitavaagi park maadi — naavu towing sahaya kooda note maadutteve."
        if lang.startswith("te"):
            return "Ee damage tho vehicle nadapadam safe kaadu, dayachesi safe ga park cheyandi — memu claim lo towing support kooda note chestamu."
        return "With that kind of damage, it might not be safe to ride or drive right now — please keep it parked safely, and I'll note that towing support may be needed."

    return ""


def _answer_clarifying_question(
    user_text: str,
    missing: List[str],
    lang: str,
    history: List[Dict[str, str]],
    trace: Optional[ConversationalReasoningTrace] = None,
) -> str:
    """Respond empathetically and thoughtfully to a user's question without losing any already-captured slots."""
    q_low = user_text.lower()
    next_field = missing[0] if missing else None

    if "photo" in q_low or "image" in q_low or "upload" in q_low:
        if lang.startswith("hi"):
            return "Bilkul — jaise hi yeh basic baat-cheet poori hogi, agle step mein hum aapke vehicle damage ki photo AI se verify karke turant repair estimate nikalenge. Abhi bas bachi hui choti si detail bata dein."
        if lang.startswith("kn"):
            return "Khandita — mundina step nalli nimma vaahana damage photo AI inda check maadi repair estimate kodutteve. Eega baki iro vivara heliri."
        return "Great question — right after this quick chat, you'll upload a photo of the damage in Step 2 so our AI can inspect the parts and calculate an instant repair estimate."

    if any(k in q_low for k in ["policy", "number", "registration", "bike no", "vehicle no"]) or next_field == "policy_reference":
        if lang.startswith("hi"):
            return "Main samajh sakta hoon — humein aapki gaadi ka registration number ya policy number sirf isliye chahiye taaki aapka claim sahi vehicle cover se link ho sake. Dono mein se jo bhi yaad ho bata dein."
        if lang.startswith("kn"):
            return "Claim nimmanna vaahana cover jothe link maadakke registration number athava policy number beku. Nimma hatra yavudide dayavittu heli."
        return "I completely understand why you're asking — we only need your vehicle registration or policy number to link this incident to the right insurance cover. Whichever one you have handy works fine."

    follow = _ask_missing_naturally(missing, lang, history, trace) if missing else ""
    if lang.startswith("hi"):
        return f"Bilkul, main aapki har baat samajh kar madad karne ke liye hoon. {follow}".strip()
    return f"Of course — I'm right here to walk you through every step. {follow}".strip()


def _format_natural_ack(
    newly_captured: Dict[str, str],
    updated_fields: Dict[str, str],
    lang: str,
    is_first_turn: bool,
    history: List[Dict[str, str]],
    trace: Optional[ConversationalReasoningTrace] = None,
    newly_captured_model: Optional[str] = None,
) -> str:
    """Acknowledge what the user shared with genuine human emotion, safety awareness, and causal reflection."""
    parts: List[str] = []
    pol = newly_captured.get("policy_reference")
    veh = newly_captured.get("vehicle_type")
    loc = newly_captured.get("incident_location")
    dt = newly_captured.get("incident_date")
    dam = newly_captured.get("damage_description")

    emotion = trace.detected_emotion if trace else "calm_informative"
    cause = trace.inferred_cause if trace else None
    veh_label = newly_captured_model or ("two-wheeler" if veh == "bike" else (veh or "vehicle"))

    if lang.startswith("hi"):
        veh_word = newly_captured_model or ("bike" if veh == "bike" else "car" if veh == "car" else "gaadi")
        if newly_captured_model and not veh and not pol:
            parts.append(f"aapki {newly_captured_model}")
        elif veh and pol:
            parts.append(f"aapki {veh_word} ({pol})")
        elif pol:
            parts.append(f"number {pol}")
        elif veh:
            parts.append(f"aapki {veh_word}")
        if loc:
            parts.append(f"{loc} ki location")
        if dt:
            parts.append(f"{dt} ka samay")
        if dam and not parts:
            parts.append("damage ki jaankari")

        if emotion == "distressed_high_impact":
            empathy = _pick_variant([
                "Baap re, yeh sun kar sach mein chinta hui — sabse pehle batayein, aap bilkul theek aur surakshit toh hain na?",
                "Oh no, itni badi takkar ke baare mein sunkar bahut bura laga — ummeed hai aapko ya kisi aur ko chot nahi aayi hogi?",
            ], history)
            if parts:
                return f"{empathy} Aap bilkul ghabraiye mat, maine {', '.join(parts)} note kar liya hai."
            return f"{empathy} Main poori tarah aapke saath hoon aur claim darj karne mein madad karunga."

        if emotion == "relieved_safe":
            relief = "Shukar hai ki aap bilkul surakshit hain — gaadi toh repair ho jayegi, aapki salamaati sabse zaroori hai."
            if parts:
                return f"{relief} Maine {', '.join(parts)} bhi note kar liya hai."
            return relief

        if is_first_turn:
            empathy = _pick_variant([
                "Accident ke baare mein sunkar sach mein bura laga — aap bilkul theek aur surakshit toh hain na? Chinta mat kijiye, main aaram se poora claim sambhal lunga.",
                "Aapke hadse ke baare mein sunkar dukh hua — sabse pehle, kya aap safe hain? Ghabraiye mat, hum milkar baaki details step by step complete kar lenge.",
            ], history)
            if parts:
                return f"{empathy} Maine {', '.join(parts)} note kar liya hai."
            return empathy
        if updated_fields:
            upd_desc = ", ".join(f"{v}" for v in updated_fields.values())
            return f"Bilkul theek, maine woh update karke {upd_desc} note kar liya hai."
        if parts:
            lead = _pick_variant(["Main samajh gaya,", "Shukriya batane ke liye,", "Theek hai, maine"], history)
            if lead.endswith("maine"):
                return f"{lead} {', '.join(parts)} note kar liya hai."
            return f"{lead} maine {', '.join(parts)} note kar liya hai."
        return "Maine aapki baat dhyan se note kar li hai."

    if lang.startswith("kn"):
        veh_word = newly_captured_model or ("bike" if veh == "bike" else "car" if veh == "car" else "vaahana")
        if newly_captured_model and not veh and not pol:
            parts.append(f"nimma {newly_captured_model}")
        elif veh and pol:
            parts.append(f"nimma {veh_word} ({pol})")
        elif pol:
            parts.append(f"number {pol}")
        elif veh:
            parts.append(f"nimma {veh_word}")
        if loc:
            parts.append(f"{loc} sthala")
        if dt:
            parts.append(f"{dt} samaya")
        if dam and not parts:
            parts.append("damage vivara")

        if emotion == "distressed_high_impact":
            empathy = "Ayyo, idu keli tumba ghabari aayitu — modalu heli, neevu kshemavaagiddira, yaarigu gayavaagillava?"
            if parts:
                return f"{empathy} Chinte maadabedi, naanu {', '.join(parts)} note maadidini."
            return f"{empathy} Naanu nimma jothe iddene."

        if is_first_turn:
            empathy = _pick_variant([
                "Apaghaata bagge keli tumba bejaar aayitu — modalu neevu kshemavaagiddira heli? Chinte maadabedi, naanu ellaa step by step nodikolluttene.",
                "Ee ghatane bagge keli dukha aayitu, neevu surakshitavaagiddira? Ghabari aagabedi, naavu aaraamavaagi munde hogona.",
            ], history)
            if parts:
                return f"{empathy} Naanu {', '.join(parts)} note maadidini."
            return empathy
        if parts:
            lead = _pick_variant(["Arthavaayitu,", "Dhanyavaadagalu,"], history)
            return f"{lead} {', '.join(parts)} daakhalisidini."
        return "Nimma maahiti note maadidini."

    if lang.startswith("te"):
        veh_word = newly_captured_model or ("bike" if veh == "bike" else "car" if veh == "car" else "vehicle")
        if newly_captured_model and not veh and not pol:
            parts.append(f"mee {newly_captured_model}")
        elif veh and pol:
            parts.append(f"mee {veh_word} ({pol})")
        elif pol:
            parts.append(f"number {pol}")
        elif veh:
            parts.append(f"mee {veh_word}")
        if loc:
            parts.append(f"{loc} area")
        if dt:
            parts.append(f"{dt}")
        if dam and not parts:
            parts.append("damage vivaralu")

        if emotion == "distressed_high_impact":
            empathy = "Ayyo, idi vintunte chala bhayamga undi — munduga meeru safe ga unnara, evariki debba tagalaledu kada?"
            if parts:
                return f"{empathy} Kangaru padakandi, nenu {', '.join(parts)} note chesanu."
            return f"{empathy} Nenu meeku sahayam chestanu."

        if is_first_turn:
            empathy = _pick_variant([
                "Accident gurinchi vini chala badha vesindi — munduga meeru safe ga unnara? Kangaru padakandi, nenu anni details mellaga teesukuni help chestanu.",
                "Ee incident gurinchi vini manasu baledu — meeru kshemanga unnaru kada? Em tension padakandi, manam step by step munduku veldam.",
            ], history)
            if parts:
                return f"{empathy} Nenu {', '.join(parts)} note chesanu."
            return empathy
        if parts:
            return f"Arthamaindi, {', '.join(parts)} note chesanu."
        return "Mee vivaralu note chesanu."

    if lang.startswith("ta"):
        if pol:
            parts.append(f"number {pol}")
        if loc:
            parts.append(f"{loc}")
        if dt:
            parts.append(f"{dt}")
        if emotion == "distressed_high_impact":
            if parts:
                return f"Ayyo, idhai ketka romba kavalaiyaaga irukku — muthalil neenga bathiramaaga irukkeengala? {', '.join(parts)} note pannitten."
            return "Ayyo, idhai ketka romba kavalaiyaaga irukku — muthalil neenga bathiramaaga irukkeengala?"
        if is_first_turn:
            empathy = _pick_variant([
                "Ungal vipathu pathi kettu romba varuthamaaga irukku — muthalil neenga bathiramaaga irukkeengala? Kavalappadatheenga, naan porumaiyaaga ellathaiyum paathukuren.",
                "Indha sambavam pathi kettu manasu kashtamaaga irukku — neenga safe-aa irukkeengala? Bayappadatheenga, meethi details-a step by step mudichidalam.",
            ], history)
            if parts:
                return f"{empathy} {', '.join(parts)} note pannitten."
            return empathy
        if parts:
            return f"Purinjathu, {', '.join(parts)} note pannitten."
        return "Ungal thagavalai note pannitten."

    if lang.startswith("mr"):
        veh_word = "bike" if veh == "bike" else "car" if veh == "car" else "vahan"
        if veh and pol:
            parts.append(f"tumchi {veh_word} ({pol})")
        elif pol:
            parts.append(f"number {pol}")
        elif veh:
            parts.append(f"tumchi {veh_word}")
        if loc:
            parts.append(f"{loc}")
        if dt:
            parts.append(f"{dt}")
        if dam and not parts:
            parts.append("nuksanachi mahiti")
        if is_first_turn:
            empathy = _pick_variant([
                "Tumchya apghatabaddal aikun khup vait vatle — pahilyanda tumhi surakshit aahat ka te sanga? Kalji karu naka, apan aramat pudhchi prakriya purna karu.",
                "Ya ghatnebaddal aikun dukh jhale — tumhi theek aahat na? Ghabaru naka, mi purna madat karin.",
            ], history)
            if parts:
                return f"{empathy} Mi {', '.join(parts)} nondavle aahe."
            return empathy
        if parts:
            return f"Samajle, mi {', '.join(parts)} nondavle aahe."
        return "Tumchi mahiti nondavli aahe."

    # Default natural Indian English
    if newly_captured_model and not veh and not pol:
        parts.append(f"your {newly_captured_model}")
    elif veh and pol:
        parts.append(f"your {veh_label} ({pol})")
    elif pol:
        parts.append(f"the registration/policy {pol}")
    elif veh:
        parts.append(f"your {veh_label}")
    if loc:
        parts.append(f"the location ({loc})")
    if dt:
        parts.append(f"the time ({dt})")
    if dam and not parts:
        parts.append("what happened to the vehicle")

    if emotion == "distressed_high_impact":
        empathy = _pick_variant([
            "Oh goodness, that sounds like a really scary impact — first of all, are you okay and in a safe spot right now?",
            "I'm so sorry you just went through such a jarring collision — before anything else, are you hurt or did anyone need medical attention?",
        ], history)
        if parts:
            return f"{empathy} Take a breath — I've already got {', '.join(parts)} noted down."
        return f"{empathy} Please don't stress about the paperwork; I'll walk you through this gently."

    if emotion == "relieved_safe":
        relief = "Thank goodness you're safe — a vehicle can always be repaired, your wellbeing is what matters most."
        if parts:
            return f"{relief} I've also noted {', '.join(parts)}."
        return relief

    if is_first_turn:
        empathy = _pick_variant([
            "I'm really sorry to hear that — first of all, are you safe and okay? Don't worry at all, take your time and we'll take care of this together.",
            "Oh no, I'm so sorry you just went through an accident — are you safe right now? Please don't stress, we'll handle everything calmly step by step.",
        ], history)
        if parts:
            return f"{empathy} I've got {', '.join(parts)} down."
        return empathy

    if updated_fields:
        upd = ", ".join(updated_fields.values())
        return f"No problem at all — I've updated that to {upd} for you."

    if parts:
        if cause and dam:
            lead = _pick_variant([
                f"I can see how a {cause.lower()} would cause that — I've noted",
                "That makes complete sense — I've recorded",
                "Got it, I can picture how that happened — noted",
            ], history)
        else:
            lead = _pick_variant([
                "Got it, I've noted",
                "Thanks for sharing that — I've added",
                "Understood, I've recorded",
            ], history)
        return f"{lead} {', '.join(parts)}."
    return "I hear you — thanks for explaining that."


def _ask_missing_naturally(
    missing: List[str],
    lang: str,
    history: List[Dict[str, str]],
    trace: Optional[ConversationalReasoningTrace] = None,
) -> str:
    """
    Ask concisely, empathetically, and with causal curiosity ('how/why' the damage happened)
    only for fields genuinely missing.
    """
    cause = trace.inferred_cause if trace else None

    if not missing:
        if lang.startswith("hi"):
            if not cause:
                return "Mere paas saari 5 zaroori details aa gayi hain! Agar aap chahein toh bata sakte hain ki yeh takkar kaise hui, ya seedhe Step 2 par jaakar damage ki photo upload kar dein."
            return _pick_variant([
                "Mere paas saari zaroori jaankari aa gayi hai. Ab aap Step 2 par jaakar damaged gaadi ki photo upload kar sakte hain taaki main turant estimate nikaal sakoon.",
                "Sabhi details bilkul saaf note ho gayi hain! Kripya ab Step 2 mein jaayein aur damage ki photo upload karein.",
            ], history)
        if lang.startswith("kn"):
            return "Ella mukhya maahiti sikkirodrinda eega Step 2 ge hogi damage photo upload maadi."
        if lang.startswith("te"):
            return "Anni mukhyamaina vivaralu vachayi. Ippudu Step 2 ki velli damage photo upload cheyandi."
        if lang.startswith("ta"):
            return "Ella mukkiya thagavalum kidaithuvittathu. Ippo Step 2 ku poi damage photo upload pannunga."
        if not cause:
            return "That covers all the core details we need! Feel free to mention how the impact happened if another vehicle or skid was involved, or head straight to Step 2 so our AI can inspect the damage photo."
        return _pick_variant([
            "You've given me a very clear picture of what happened! Whenever you're ready, move to Step 2 to upload or capture a photo of the damage for an instant repair estimate.",
            "Great, we have the full story and all details locked in. Head over to Step 2 whenever you're ready so our AI can verify the damage photo.",
        ], history)

    mset = set(missing)

    if mset == {"incident_location", "damage_description"}:
        if lang.startswith("hi"):
            return "Kya aap bata sakte hain ki yeh hadsa kis jagah par hua, aur takkar kaise lagi tatha gaadi mein kya nuksaan aaya?"
        if lang.startswith("kn"):
            return "Ee apaghaata yaava sthaladalli, hegayitu mattu vaahanakke yenu damage aagide endu helabahude?"
        if lang.startswith("te"):
            return "Ee accident ekkada, ela jarigindi mariyu vehicle ki em damage aindo cheppagalara?"
        return _pick_variant([
            "Could you tell me where this happened, how the impact occurred, and which parts were damaged?",
            "Where did the accident take place, and how did the vehicle get damaged?",
        ], history)

    if "incident_location" in mset and "incident_date" in mset and len(missing) >= 2 and missing[0] in ("incident_location", "incident_date"):
        if lang.startswith("hi"):
            return "Kya aap bata sakte hain ki yeh hadsa kis jagah aur kab hua tha?"
        if lang.startswith("kn"):
            return "Ee apaghaata yava sthaladalli mattu yaavaga nadeyitu endu helabahude?"
        if lang.startswith("te"):
            return "Ee accident ekkada mattu eppudu jarigindo cheppagalara?"
        return _pick_variant([
            "Could you tell me roughly where and when the accident happened?",
            "Where did this happen, and what date or time was it?",
        ], history)

    first_missing = missing[0]
    if lang.startswith("hi"):
        q_map = {
            "policy_reference": [
                "Claim ko aapki gaadi se jodne ke liye kripya apna vehicle number ya policy number bata dein?",
                "Aapki gaadi ka number ya insurance policy number kya hai?",
            ],
            "vehicle_type": [
                "Yeh kis tarah ki gaadi hai — two-wheeler (bike/scooter) ya four-wheeler (car)?",
                "Kya is hadse mein aapki bike/scooter thi ya car?",
            ],
            "incident_location": [
                "Yeh hadsa kis area, sadak ya shehar ke paas hua tha?",
                "Accident exact kis jagah ke paas hua?",
            ],
            "incident_date": [
                "Yeh accident kis tareekh ya kis waqt hua tha?",
                "Hadsa kab hua tha — din ya samay bata sakein?",
            ],
            "damage_description": [
                "Yeh takkar kaise lagi — kya kisi gaadi ne thoka ya skid hui — aur kis hisse mein nuksaan aaya hai?",
                "Kripya thoda batayein ki accident kaise hua aur gaadi ke kaunse parts damage hue hain?",
            ],
        }
        return _pick_variant(q_map.get(first_missing, ["Kripya bachi hui jaankari share karein."]), history)

    if lang.startswith("kn"):
        q_map = {
            "policy_reference": ["Nimma vaahana registration number athava policy number helabahude?"],
            "vehicle_type": ["Idu bike, scooter, athava car aa?"],
            "incident_location": ["Apaghaata yaava area athava ooralli nadeyitu?"],
            "incident_date": ["Ee apaghaata yaava dinanka athava samayakke nadeyitu?"],
            "damage_description": ["Apaghaata hege nadeyitu mattu vaahanada yaava bhaagadalli damage aagide?"],
        }
        return _pick_variant(q_map.get(first_missing, ["Dayavittu baki maahiti tilisi."]), history)

    if lang.startswith("te"):
        q_map = {
            "policy_reference": ["Mee vehicle registration number leda policy number cheppagalara?"],
            "vehicle_type": ["Idi bike, scooter, leda car aa?"],
            "incident_location": ["Accident ee area leda city lo jarigindi?"],
            "incident_date": ["Ee accident eppudu jarigindo date leda time cheptara?"],
            "damage_description": ["Accident ela jarigindi mariyu vehicle ki ekkada em damage aindo cheppagalara?"],
        }
        return _pick_variant(q_map.get(first_missing, ["Dayachesi migilina vivaralu cheppandi."]), history)

    if lang.startswith("ta"):
        q_map = {
            "policy_reference": ["Ungal vehicle registration number allathu policy number sollunga?"],
            "vehicle_type": ["Ithu bike, scooter, allathu car aa?"],
            "incident_location": ["Vipathu entha idathil allathu ooril nadanthathu?"],
            "incident_date": ["Vipathu eppo nadanthathu — thethi allathu neram sollunga?"],
            "damage_description": ["Vipathu eppadi nadanthathu matrum vaganathukku enna setham yerpattullathu?"],
        }
        return _pick_variant(q_map.get(first_missing, ["Meethi thagavalai sollunga."]), history)

    if lang.startswith("mr"):
        q_map = {
            "policy_reference": ["Tumchya vahanacha registration number kinva policy number sanga?"],
            "vehicle_type": ["Hi bike, scooter aahe ki car aahe?"],
            "incident_location": ["Apghat konatya thikani kinva shaharat jhala?"],
            "incident_date": ["Apghat kadhi jhala — tarikh kinva vel sanga?"],
            "damage_description": ["Apghat kasa jhala ani vahanache kay nuksan jhale?"],
        }
        return _pick_variant(q_map.get(first_missing, ["Krupaya urvarit mahiti sanga."]), history)

    q_map_en = {
        "policy_reference": [
            "So I can link this to your cover, could you share your vehicle registration or policy number?",
            "What is the registration number on your vehicle, or your policy number?",
        ],
        "vehicle_type": [
            "Was this a two-wheeler like a bike or scooter, or a car?",
            "Could you confirm what kind of vehicle you were driving or riding?",
        ],
        "incident_location": [
            "Which area, road, or city did the accident happen in?",
            "Where exactly did this take place?",
        ],
        "incident_date": [
            "When did the accident happen — roughly what date or time?",
            "Could you let me know the date or time of the incident?",
        ],
        "damage_description": [
            "How did the impact happen — did another vehicle hit you or did it skid — and which parts were damaged?",
            "Could you walk me through how the accident occurred and what parts of the vehicle took the damage?",
        ],
    }
    return _pick_variant(q_map_en.get(first_missing, ["Could you share the remaining detail?"]), history)


def _tune_prosody_speech_text(
    reply_text: str,
    trace: ConversationalReasoningTrace,
    is_complete: bool = False,
) -> str:
    """Return clean plain-text spoken output (no markup tags) suitable for Bulbul v4 Flash TTS."""
    del trace, is_complete
    return strip_audio_tags(reply_text)


_GENERIC_VEHICLE_WORDS = frozenset({
    "bandi", "బండి", "gaadi", "gadi", "गाड़ी", "गाडी", "ಗಾಡಿ", "vandi", "வண்டி",
    "vehicle", "motor vehicle", "ambiguous", "car or bike", "bike or car",
    "unclear", "two or four wheeler", "వాహనం", "ವಾಹನ", "வாகனம்", "वाहन",
})

_GENERIC_DAMAGE_PLACEHOLDERS = frozenset({
    "vehicle accident damage reported", "accident", "accident happened",
    "damage reported", "not specified", "unknown",
})


def _sanitize_llm_extracted_fields(raw_extracted: Any) -> Dict[str, str]:
    """Validate LLM-extracted field values and drop empty or hallucinated placeholders."""
    if not isinstance(raw_extracted, dict):
        return {}
    cleaned: Dict[str, str] = {}
    for key in FIELD_ORDER:
        val = raw_extracted.get(key)
        if not isinstance(val, str):
            continue
        s = val.strip()
        low = s.lower()
        if not s or low in _IGNORED_LLM_FIELD_VALUES:
            continue
        if key == "policy_reference":
            norm_plate = _extract_universal_indian_registration(s)
            s = norm_plate or s.upper()
        elif key == "vehicle_type":
            if low in _GENERIC_VEHICLE_WORDS or ("bike" in low and "car" in low):
                continue
            bike_markers = (
                "bike", "motorcycle", "scooter", "two", "2w", "scooty", "activa",
                "బైక్", "బైకు", "స్కూటర్", "ಬೈಕ್", "ಬೈಕು", "ಸ್ಕೂಟರ್",
                "बाइक", "बाईक", "स्कूटर", "स्कूटी", "दुचाकी",
                "பைக்", "ஸ்கூட்டர்", "ബൈക്ക്", "বাইক", "બાઇક", "ਬਾਈਕ",
            )
            car_markers = (
                "car", "sedan", "suv", "hatchback", "four", "4w",
                "కార్", "కారు", "ಕಾರ್", "ಕಾರು", "कार", "चारचाकी",
                "கார்", "കാർ", "কার", "કાર", "ਕਾਰ",
            )
            if any(w in low or w in s for w in bike_markers):
                s = "bike"
            elif any(w in low or w in s for w in car_markers):
                s = "car"
            elif "truck" in low or "lorry" in low:
                s = "truck"
            elif "auto" in low or "rickshaw" in low:
                s = "auto_rickshaw"
            elif "bus" in low:
                s = "bus"
            else:
                continue
        elif key == "damage_description":
            if low in _GENERIC_DAMAGE_PLACEHOLDERS:
                continue
        cleaned[key] = s
    return cleaned


def _looks_like_json_or_code(text: Optional[str]) -> bool:
    """Reject leaked JSON objects, truncated LLM JSON buffers, or schema keys from spoken/displayed text."""
    t = (text or "").strip()
    if not t:
        return True
    if t.startswith("{") or t.startswith("[") or t.startswith("```"):
        return True
    schema_markers = ('"extracted_fields"', '"thought_process"', '"reply_text"', '"speech_text"', '"intent":', '"insurance_sector"')
    return any(m in t for m in schema_markers)


def _parse_llm_json_response(raw_out: str) -> Optional[Dict[str, Any]]:
    """Parse structured JSON returned by Sarvam 105B, tolerating markdown code fences."""
    if not raw_out:
        return None
    text = raw_out.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE | re.DOTALL).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return None
    try:
        parsed = json.loads(text[start : end + 1])
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


COMPACT_FINETUNED_SYSTEM_PROMPT = (
    "You are ClaimSathi AI, an empathetic Indian Motor Insurance (Two-Wheeler & Four-Wheeler) claims voice companion. "
    "Respond strictly in JSON with intent, insurance_sector ('motor'|'general'), detected_emotion, safety_check_status, "
    "thought_process, extracted_fields, reply_text (clean plain spoken text), "
    "and speech_text (clean plain spoken text for Sarvam Bulbul v4 Flash TTS)."
)


def _build_llm_prompts(
    user_message: str,
    prev_known: Dict[str, Optional[str]],
    deterministic_extracted: Dict[str, str],
    lang: str,
    history: List[Dict[str, str]],
    known_make_model: Optional[str] = None,
    redaction_session: Optional[RedactionSession] = None,
    prompt_version: str = DEFAULT_INTAKE_PROMPT_VERSION,
) -> Tuple[str, List[Dict[str, str]], str, str]:
    """Build versioned zero-shot & compact prompts with PII redaction and `<claimant_utterance>` isolation."""
    prompt_spec = load_intake_prompt(prompt_version)
    redactor = redaction_session or RedactionSession()

    captured_so_far = {**{k: v for k, v in prev_known.items() if v}, **deterministic_extracted}
    if known_make_model:
        captured_so_far["vehicle_make_model"] = known_make_model
    still_needed = [k for k in FIELD_ORDER if not captured_so_far.get(k)]
    safety_already_checked = bool(any(prev_known.values()) or _has_prior_safety_empathy(history))

    # Redact already_captured identifiers BEFORE embedding into system/compact prompts
    redacted_captured = redactor.redact_value(captured_so_far)

    compact_prompt = prompt_spec.render_compact_prompt(
        lang=lang,
        already_captured=redacted_captured,
        still_missing=still_needed,
    )
    system_prompt = prompt_spec.render_system_prompt(
        lang=lang,
        safety_already_checked=safety_already_checked,
        already_captured=redacted_captured,
        still_missing=still_needed,
    )

    turns: List[Dict[str, str]] = []
    for h in history[-8:]:
        txt = (h.get("text") or "").strip()
        if txt:
            sender = "assistant" if h.get("sender") == "assistant" else "user"
            red_hist = redactor.redact_text(txt).redacted_text
            turns.append(
                {
                    "sender": sender,
                    "text": wrap_untrusted_utterance(red_hist, prompt_spec) if sender == "user" else red_hist,
                }
            )
    red_msg = redactor.redact_text(user_message, record_primary=True).redacted_text
    turns.append({"sender": "user", "text": wrap_untrusted_utterance(red_msg, prompt_spec)})
    return system_prompt, turns, compact_prompt, prompt_spec.prompt_version


async def _call_sarvam_reasoning(
    system_prompt: str,
    turns: List[Dict[str, str]],
    *,
    processing_mode: Optional[str] = None,
    sarvam_client: Optional[Any] = None,
) -> Optional[Tuple[Dict[str, Any], str]]:
    """Single external LLM call via Sarvam AI Chat Completions V2 (`sarvam-105b-conversations`)."""
    cfg = get_sarvam_config()
    if sarvam_client is None and not cfg.is_configured:
        return None

    messages: List[Dict[str, Any]] = [{"role": "system", "content": system_prompt}] + [
        {"role": "assistant" if t["sender"] == "assistant" else "user", "content": t["text"]}
        for t in turns
    ]
    chat = SarvamChat(client=sarvam_client, config=cfg)
    try:
        res = await chat.complete(
            messages=messages,
            model=cfg.conversation_model,
            conversational=True,
            temperature=0.35,
            max_tokens=900,
            response_format={"type": "json_object"},
            processing_mode=processing_mode,
        )
    except IndiaResidencyViolationError:
        raise
    except SarvamNotConfiguredError:
        return None
    except Exception as exc:
        logger.warning("Sarvam 105B reasoning failed (%s); continuing with deterministic logic.", type(exc).__name__)
        record_provider_failure("llm_slots", "sarvam", type(exc).__name__)
        return None

    parsed = res.parsed_json or _parse_llm_json_response(res.content)
    if parsed and parsed.get("reply_text") and not _looks_like_json_or_code(str(parsed["reply_text"])):
        return parsed, f"sarvam:{res.model}"
    logger.warning("Sarvam 105B returned incomplete or non-JSON reply; continuing with deterministic logic.")
    return None


async def _run_reasoning_llm(
    user_message: str,
    prev_known: Dict[str, Optional[str]],
    deterministic_extracted: Dict[str, str],
    lang: str,
    history: List[Dict[str, str]],
    known_make_model: Optional[str] = None,
    *,
    redaction_session: Optional[RedactionSession] = None,
    processing_mode: Optional[str] = None,
    http_transport: Optional[httpx.AsyncBaseTransport] = None,
    sarvam_client: Optional[Any] = None,
) -> Optional[Tuple[Dict[str, Any], str, str]]:
    """Execute conversational reasoning exclusively via Sarvam AI 105B Chat Completions V2.

    Enforces PII redaction, versioned prompt isolation (`<claimant_utterance>`), and fail-closed
    `india_only` egress guard. Never falls back to any other hosted or local LLM provider.
    When Sarvam is unconfigured or unavailable, returns `None` so deterministic rules proceed.
    """
    del http_transport  # ResidencyTransport is bound inside get_sarvam_client
    cfg = get_sarvam_config()
    system_prompt, turns, _compact_prompt, prompt_version = _build_llm_prompts(
        user_message=user_message,
        prev_known=prev_known,
        deterministic_extracted=deterministic_extracted,
        lang=lang,
        history=history,
        known_make_model=known_make_model,
        redaction_session=redaction_session,
    )

    if get_settings().is_india_only_active(processing_mode) and (cfg.is_configured or sarvam_client is not None):
        assert_egress_allowed(f"{cfg.api_base_url}/v2/chat/completions", processing_mode=processing_mode)

    res = await _call_sarvam_reasoning(
        system_prompt,
        turns,
        processing_mode=processing_mode,
        sarvam_client=sarvam_client,
    )
    if res:
        return res[0], res[1], prompt_version
    return None


def _sanitize_motor_slots_dict(
    raw_slots: Any,
    resolved_vehicle_type: Optional[str] = None,
) -> Dict[str, Any]:
    """Validate Group A motor slots from LLM or previous turn and enforce 2W vs 4W scoping."""
    if not isinstance(raw_slots, dict):
        return {}
    allowed_loss = {"own_damage_accident", "theft", "fire_natural_calamity", "third_party"}
    allowed_rel = {"owner", "paid_driver", "relative_or_friend"}
    allowed_usage = {"private_social_domestic", "commercial_hire_reward"}
    out: Dict[str, Any] = {}
    for k in (
        "claimed_registration", "loss_type", "incident_time", "driver_was_owner",
        "driver_name", "driver_relationship", "vehicle_usage_type",
        "pillion_rider_present", "occupants_count", "injury_or_third_party_flag",
        "police_fir_lodged_flag", "inspection_location",
    ):
        v = raw_slots.get(k)
        if v is None:
            continue
        if isinstance(v, str) and (not v.strip() or v.strip().lower() in _IGNORED_LLM_FIELD_VALUES):
            continue
        if k == "loss_type" and v not in allowed_loss:
            continue
        if k == "driver_relationship" and v not in allowed_rel:
            continue
        if k == "vehicle_usage_type" and v not in allowed_usage:
            continue
        if k == "occupants_count":
            try:
                v = int(v)
            except Exception:
                continue
        if k in ("driver_was_owner", "pillion_rider_present", "injury_or_third_party_flag", "police_fir_lodged_flag"):
            if isinstance(v, str):
                v = v.strip().lower() in ("true", "yes", "1")
            else:
                v = bool(v)
        out[k] = v.strip() if isinstance(v, str) else v

    if resolved_vehicle_type == "two_wheeler":
        out.pop("occupants_count", None)
    elif resolved_vehicle_type == "four_wheeler":
        out.pop("pillion_rider_present", None)
    return out


_YES_MARKERS = (
    "yes", "yeah", "yep", "correct", "confirmed", "confirm", "that is right", "right",
    "looks good", "all good", "ok", "okay", "sahi", "sahi hai", "haan", "han", "ha",
    "ji haan", "theek hai", "हाँ", "सही", "ठीक", "जी हाँ", "ಹೌದು", "ಸರಿ", "ಅದೇ",
    "అవును", "సరి", "సరైనది", "ஆம்", "சரி", "உறுதி",
)
_NO_MARKERS = (
    "no", "nope", "wrong", "incorrect", "change", "edit", "fix", "update", "not right",
    "nahi", "nahin", "galat", "badlo", "नहीं", "गलत", "बदलो", "ಇಲ್ಲ", "ತಪ್ಪು", "ಬದಲಿಸಿ",
    "కాదు", "తప్పు", "మార్చు", "இல்லை", "தவறு", "மாற்று",
)
_POLICY_TOKEN_RE = re.compile(r"\b(?:TEST[-_]?POL|POL)[-_]?[A-Z0-9]+(?:[-_][A-Z0-9]+)*\b", re.IGNORECASE)
_DATE_TOKEN_RE = re.compile(
    r"\b(?:\d{4}-\d{2}-\d{2}|\d{1,2}\s+(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*(?:\s+\d{4})?|yesterday|today|कल|ನಿನ್ನೆ|నిన్న|நேற்று)\b",
    re.IGNORECASE,
)


def build_readback_prompt(fields_map: Dict[str, Optional[str]], lang: str = "en-IN") -> str:
    """Build native-language read-back prompt covering registration, policy, date & location."""
    reg = fields_map.get("claimed_registration") or fields_map.get("vehicle_registration") or "not provided"
    pol = fields_map.get("policy_reference") or "not provided"
    dt = fields_map.get("incident_date") or "not provided"
    loc = fields_map.get("incident_location") or "not provided"
    code = (lang or "en-IN").split("-")[0].lower()

    if code == "hi":
        return (
            f"कृपया अपने विवरण की पुष्टि करें: पंजीकरण {reg}, पॉलिसी {pol}, तारीख {dt}, स्थान {loc}। "
            "क्या ये विवरण सही हैं? हाँ या नहीं कहें।"
        )
    if code == "kn":
        return (
            f"ದಯವಿಟ್ಟು ನಿಮ್ಮ ವಿವರಗಳನ್ನು ದೃಢೀಕರಿಸಿ: ನೋಂದಣಿ {reg}, ಪಾಲಿಸಿ {pol}, ದಿನಾಂಕ {dt}, ಸ್ಥಳ {loc}. "
            "ಇವು ಸರಿಯಾಗಿವೆಯೇ? ಹೌದು ಅಥವಾ ಇಲ್ಲ ಎಂದು ಹೇಳಿ."
        )
    if code == "te":
        return (
            f"దయచేసి మీ వివరాలను నిర్ధారించండి: రిజిస్ట్రేషన్ {reg}, పాలసీ {pol}, తేదీ {dt}, ప్రదేశం {loc}. "
            "ఇవి సరైనవేనా? అవును లేదా కాదు అని చెప్పండి."
        )
    if code == "ta":
        return (
            f"தயவுசெய்து உங்கள் விவரங்களை உறுதிப்படுத்தவும்: பதிவு எண் {reg}, பாலிசி {pol}, தேதி {dt}, இடம் {loc}. "
            "இவை சரியானவையா? ஆம் அல்லது இல்லை என்று சொல்லுங்கள்."
        )
    return (
        f"Please confirm your details: registration {reg}, policy {pol}, date {dt}, location {loc}. "
        "Are these details correct? Please say Yes to confirm or No with the correction."
    )


def parse_readback_response(
    utterance: str,
    current_fields: Optional[Dict[str, Optional[str]]] = None,
    lang: str = "en-IN",
) -> Dict[str, Any]:
    """Parse claimant confirmation or slot correction during read-back confirmation [S3.8]."""
    raw = (utterance or "").strip()
    low = raw.lower()
    corrected: Dict[str, str] = {}

    # Detect explicit corrected values first
    plate_hit = _extract_universal_indian_registration(raw)
    if plate_hit:
        corrected["claimed_registration"] = plate_hit

    pol_match = _POLICY_TOKEN_RE.search(raw)
    if pol_match:
        corrected["policy_reference"] = pol_match.group(0).upper().replace("_", "-")

    date_match = _DATE_TOKEN_RE.search(raw)
    if date_match:
        d_raw = date_match.group(0).strip()
        if d_raw.lower() in ("yesterday", "कल", "ನಿನ್ನೆ", "నిన్న", "நேற்று"):
            corrected["incident_date"] = "Yesterday"
        elif d_raw.lower() == "today":
            corrected["incident_date"] = "Today"
        else:
            corrected["incident_date"] = d_raw

    # Extract location hint when user explicitly says "location is X" or "place X"
    loc_match = re.search(r"\b(?:location|place|city|स्थान|ಸ್ಥಳ|ప్రదేశం|இடம்)\s*(?:is|:|to)?\s*([A-Za-z0-9 ,\-]{3,60})", raw, re.IGNORECASE)
    if loc_match:
        corrected["incident_location"] = loc_match.group(1).strip(" .,।")

    if corrected:
        return {
            "action": "corrected",
            "corrected_fields": corrected,
            "cleared_fields": [],
            "next_state": "awaiting_readback_confirmation",
        }

    is_negative = any(re.search(rf"(?<!\w){re.escape(m)}(?!\w)", low) if m.isascii() else (m in raw) for m in _NO_MARKERS)
    is_affirmative = any(re.search(rf"(?<!\w){re.escape(m)}(?!\w)", low) if m.isascii() else (m in raw) for m in _YES_MARKERS)

    if is_negative:
        cleared: List[str] = []
        if any(w in low for w in ("reg", "plate", "number", "gaadi", "गाड़ी", "ನಂಬರ್", "నంబర్", "எண்")):
            cleared.append("claimed_registration")
        if any(w in low for w in ("policy", "पॉलिसी", "ಪಾಲಿಸಿ", "పాలసీ", "பாலிசி")):
            cleared.append("policy_reference")
        if any(w in low for w in ("date", "tarikh", "तारीख", "ದಿನಾಂಕ", "తేదీ", "தேதி")):
            cleared.append("incident_date")
        if any(w in low for w in ("loc", "place", "city", "स्थान", "ಸ್ಥಳ", "ప్రదేశం", "இடம்")):
            cleared.append("incident_location")
        if not cleared:
            cleared = ["incident_date"]
        return {
            "action": "clear_and_reprompt",
            "corrected_fields": {},
            "cleared_fields": cleared,
            "next_state": "correcting_slot",
        }

    if is_affirmative:
        return {
            "action": "confirmed",
            "corrected_fields": {},
            "cleared_fields": [],
            "next_state": "confirmed",
        }

    return {
        "action": "clarify",
        "corrected_fields": {},
        "cleared_fields": [],
        "next_state": "awaiting_readback_confirmation",
    }


async def process_conversational_turn(
    message: str,
    language: Optional[str] = "indic-auto",
    known_fields: Optional[Dict[str, Optional[str]]] = None,
    history: Optional[List[Dict[str, str]]] = None,
    expected_field: Optional[str] = None,
    known_motor_slots: Optional[Dict[str, Any]] = None,
    *,
    processing_mode: Optional[str] = None,
    organisation_id: Optional[str] = None,
    http_transport: Optional[httpx.AsyncBaseTransport] = None,
    readback_state: Optional[str] = None,
    claim_id: Optional[str] = None,
    actor_id: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Stateful cognitive & emotional conversational processor:
    0. Guards against silence / non-speech input so empty recordings never trigger scripts.
    1. Preserves all previously known fields (`known_fields`).
    2. Extracts newly mentioned fields deterministically + fuses LLM-understood slots.
    3. Prioritizes Sarvam AI 105B reasoning (`sarvam-105b-conversations`),
       falling back cleanly to the 4-stage local deterministic cognitive & emotional engine.
    4. Returns clean `reply_text`, plain-text `assistant_speech_text` for Bulbul v4 Flash,
       and rich `reasoning_trace`.
    """
    raw_text = (message or "").strip()
    history = history or []
    prev_known: Dict[str, Optional[str]] = {
        k: (known_fields.get(k) or None) if known_fields else None
        for k in FIELD_ORDER
    }

    # Layer 0: Silence / noise-only guard
    if not has_meaningful_words(raw_text):
        final_fields, missing = build_claim_fields_state(prev_known, language or "en-IN")
        return {
            "transcript": raw_text,
            "detected_language": language if (language and language != "indic-auto") else "en-IN",
            "assistant_language": language if (language and language != "indic-auto") else "en-IN",
            "reply_text": "",
            "assistant_dialogue": "",
            "assistant_speech_text": "",
            "fields": final_fields,
            "missing_fields": missing,
            "known_fields": prev_known,
            "newly_captured": {},
            "claimed_vehicle_type": None,
            "vehicle_make_model": None,
            "vehicle_registration": prev_known.get("policy_reference"),
            "damage_keywords": [],
            "incident_description": prev_known.get("damage_description"),
            "is_complete": len(missing) == 0,
            "no_speech_detected": True,
            "reasoning_trace": ConversationalReasoningTrace(
                detected_emotion="calm_informative",
                empathy_cue="Waiting for audible speech",
                thought_process="No spoken words were detected in the audio or text input.",
                llm_provider="layer0-silence-gate",
                detected_intent="silence_or_noise",
            ),
        }

    is_first_turn = not any(prev_known.values()) and not _has_prior_safety_empathy(history)
    resolved_lang = detect_conversation_language(raw_text, language)
    prev_make_model = None
    if isinstance(known_motor_slots, dict) and known_motor_slots.get("vehicle_make_model"):
        prev_make_model = str(known_motor_slots["vehicle_make_model"]).strip() or None
    elif isinstance(known_fields, dict) and known_fields.get("vehicle_make_model"):
        prev_make_model = str(known_fields["vehicle_make_model"]).strip() or None

    # Check pure greeting / mic check before any spurious slot match can override it
    routed_fallback: Dict[str, str] = {}
    det_make_model: Optional[str] = None
    if _is_pure_greeting_or_mic_check(raw_text):
        turn_extracted = {}
        slots = {"claimed_vehicle_type": None, "vehicle_make_model": None, "vehicle_registration": None, "damage_keywords": [], "incident_description": None, "detected_language": resolved_lang}
        pure_greeting = True
        asked_question = False
    else:
        extracted_fields, _ = extract_claim_fields(raw_text)
        slots = extract_multimodal_slots(raw_text, language_hint=resolved_lang)
        det_make_model = slots.get("vehicle_make_model")

        # 1. Deterministic NLU extraction from this turn
        turn_extracted = {}
        for f in extracted_fields:
            if f.confidence != FieldConfidence.MISSING and f.value:
                turn_extracted[f.name] = f.value

        if "policy_reference" not in turn_extracted and slots.get("vehicle_registration"):
            turn_extracted["policy_reference"] = slots["vehicle_registration"]
        if "vehicle_type" not in turn_extracted and slots.get("claimed_vehicle_type"):
            turn_extracted["vehicle_type"] = "bike" if slots["claimed_vehicle_type"] == "two_wheeler" else "car"
        if "vehicle_type" not in turn_extracted and det_make_model:
            from ..evidence.cost_estimator import infer_vehicle_type_from_make_model
            inferred_vt = infer_vehicle_type_from_make_model(det_make_model)
            if inferred_vt:
                turn_extracted["vehicle_type"] = inferred_vt

        # Compute missing before short-answer routing
        tentative_merged = dict(prev_known)
        for k, v in turn_extracted.items():
            if v:
                tentative_merged[k] = v
        tentative_missing = [k for k in FIELD_ORDER if not tentative_merged.get(k)]

        asked_question = _is_conversational_question(raw_text)
        pure_greeting = False

        # Route standalone field answers only when NOT a pure greeting, question, or pure model-declaration turn
        if not asked_question and not turn_extracted and not det_make_model and tentative_missing:
            target = expected_field if (expected_field and not prev_known.get(expected_field)) else tentative_missing[0]
            val_res = validate_and_normalize_field_answer(target, raw_text, language=resolved_lang)
            if val_res.get("routed_fields"):
                for rk, rv in val_res["routed_fields"].items():
                    if rv:
                        routed_fallback[rk] = rv
            if val_res.get("is_valid_for_target") and val_res.get("english_value"):
                routed_fallback[target] = val_res["english_value"]

    # 2. Try Real Conversational LLM Brain with Local PII Redaction, Grounded Contract & Residency Guard
    effective_processing_mode = processing_mode
    if effective_processing_mode is None and organisation_id:
        effective_processing_mode = await get_organisation_processing_mode(organisation_id)

    redaction_session = RedactionSession()
    primary_redaction = redaction_session.redact_text(raw_text, record_primary=True)
    prompt_injection_flagged = detect_prompt_injection(raw_text)

    llm_started = time.perf_counter()
    try:
        llm_result = await _run_reasoning_llm(
            user_message=raw_text,
            prev_known=prev_known,
            deterministic_extracted=turn_extracted,
            lang=resolved_lang,
            history=history,
            known_make_model=det_make_model or prev_make_model,
            redaction_session=redaction_session,
            processing_mode=effective_processing_mode,
            http_transport=http_transport,
        )
        observe_stage_latency("llm_slots", time.perf_counter() - llm_started, status="ok" if llm_result else "local_fallback")
    except Exception as exc:
        observe_stage_latency("llm_slots", time.perf_counter() - llm_started, status="error")
        record_provider_failure("llm_slots", "reasoning_llm", type(exc).__name__)
        raise

    if llm_result:
        _est_tokens = max(1, (len(primary_redaction.redacted_text) + len(str(llm_result[0]))) // 4)
        await record_cost_entry(
            organisation_id=organisation_id or "ORG-DEFAULT",
            claim_id=None,
            stage="llm_slots",
            provider=str(llm_result[1]),
            model=str(llm_result[1]),
            units=float(_est_tokens),
        )

    llm_make_model: Optional[str] = None
    active_prompt_version = DEFAULT_INTAKE_PROMPT_VERSION
    grounded_slot_records: List[Dict[str, Any]] = []
    discarded_slot_count = 0
    grounded_llm_motor_slots: Dict[str, Any] = {}

    if llm_result:
        llm_payload, llm_provider_name, active_prompt_version = llm_result
        llm_intent = str(llm_payload.get("intent") or "").strip().lower()
        grounded_res = validate_and_ground_llm_slots(
            llm_payload,
            original_text=raw_text,
            redacted_text=primary_redaction.redacted_text,
            provider_tag=llm_provider_name,
            prompt_version=active_prompt_version,
            redaction_session=redaction_session,
        )
        prompt_injection_flagged = prompt_injection_flagged or grounded_res.injection_detected
        discarded_slot_count = len(grounded_res.discarded_slots)
        grounded_slot_records.extend(rec.model_dump(mode="json") for rec in grounded_res.accepted_slots)
        grounded_llm_motor_slots = grounded_res.accepted_motor_slots

        llm_extracted = _sanitize_llm_extracted_fields(grounded_res.accepted_core_fields)
        raw_llm_mm = grounded_res.accepted_core_fields.get("vehicle_make_model")
        if isinstance(raw_llm_mm, str) and raw_llm_mm.strip() and raw_llm_mm.strip().lower() not in _IGNORED_LLM_FIELD_VALUES:
            from ..evidence.cost_estimator import extract_vehicle_make_model, resolve_make_model_tier
            llm_mm_cand = extract_vehicle_make_model(raw_llm_mm.strip()) or resolve_make_model_tier(raw_llm_mm.strip()).get("vehicle_make_model")
            if llm_mm_cand and llm_mm_cand != "Standard Category Baseline":
                llm_make_model = llm_mm_cand
        # Fuse grounded LLM-extracted slots cleanly
        for lk, lv in llm_extracted.items():
            if not lv:
                continue
            if lk not in turn_extracted:
                turn_extracted[lk] = lv
            elif lk == "policy_reference" and "-" in lv and "-" not in (turn_extracted.get(lk) or ""):
                turn_extracted[lk] = lv
        # Drop speculative standalone routing if LLM recognized greeting/chat/question/unclear with no claim fields
        if llm_intent not in ("greeting", "question", "casual_chat", "unclear") or llm_extracted:
            for rk, rv in routed_fallback.items():
                if rk not in turn_extracted and rv:
                    turn_extracted[rk] = rv
    else:
        llm_payload = None
        llm_provider_name = "local-cognitive"
        for rk, rv in routed_fallback.items():
            if rk not in turn_extracted and rv:
                turn_extracted[rk] = rv

    resolved_make_model = det_make_model or llm_make_model or prev_make_model
    newly_captured_model = (
        resolved_make_model
        if (det_make_model or llm_make_model) and resolved_make_model and resolved_make_model != prev_make_model
        else None
    )
    if resolved_make_model and not turn_extracted.get("vehicle_type") and not prev_known.get("vehicle_type"):
        from ..evidence.cost_estimator import infer_vehicle_type_from_make_model
        inferred_vt = infer_vehicle_type_from_make_model(resolved_make_model)
        if inferred_vt:
            turn_extracted["vehicle_type"] = inferred_vt

    # 3. Merge into final state: NEVER lose previous fields; track what was new vs updated
    merged: Dict[str, Optional[str]] = dict(prev_known)
    newly_captured: Dict[str, str] = {}
    updated_existing: Dict[str, str] = {}

    for k, val in turn_extracted.items():
        if not val:
            continue
        old_val = prev_known.get(k)
        if not old_val:
            newly_captured[k] = val
            merged[k] = val
        elif old_val != val:
            updated_existing[k] = val
            merged[k] = val

    final_fields, missing = build_claim_fields_state(merged, resolved_lang)
    is_complete = len(missing) == 0

    # 4. Build cognitive trace & compose clean plain-text reply + speech script for Bulbul v4 Flash
    baseline_trace = _analyze_cognitive_reasoning(
        current_text=raw_text,
        history=history,
        merged_fields=merged,
        newly_captured=newly_captured,
        missing_fields=missing,
        is_first_turn=is_first_turn,
    )

    if llm_payload and not _looks_like_json_or_code(str(llm_payload.get("reply_text") or "")):
        raw_reply = re.sub(
            r"[*_#`]",
            "",
            redaction_session.restore_text(str(llm_payload.get("reply_text") or "").strip()),
        )
        reply_text = strip_audio_tags(raw_reply)

        resolved_emotion = str(llm_payload.get("detected_emotion") or baseline_trace.detected_emotion)
        if resolved_emotion == "calm_informative" and baseline_trace.detected_emotion in ("anxious_roadside", "distressed_high_impact", "relieved_safe"):
            resolved_emotion = baseline_trace.detected_emotion

        raw_rate = float(llm_payload.get("speech_rate") or 0.0)
        if raw_rate == 0.0 or (raw_rate == 1.0 and resolved_emotion in ("distressed_high_impact", "anxious_roadside", "frustrated_or_confused")):
            raw_rate = baseline_trace.speech_rate
        raw_pitch = float(llm_payload.get("speech_pitch") or 0.0)
        if raw_pitch == 0.0 or (raw_pitch == 1.0 and resolved_emotion in ("distressed_high_impact", "anxious_roadside", "frustrated_or_confused")):
            raw_pitch = baseline_trace.speech_pitch

        reasoning_trace = ConversationalReasoningTrace(
            detected_emotion=resolved_emotion,
            empathy_cue=str(llm_payload.get("empathy_cue") or baseline_trace.empathy_cue),
            safety_check_status=str(llm_payload.get("safety_check_status") or baseline_trace.safety_check_status),
            inferred_cause=llm_payload.get("inferred_cause") or baseline_trace.inferred_cause,
            drivability_assessment=str(llm_payload.get("drivability_assessment") or baseline_trace.drivability_assessment),
            plausibility_note=str(llm_payload.get("plausibility_note") or baseline_trace.plausibility_note),
            causal_question_asked=baseline_trace.causal_question_asked,
            thought_process=str(llm_payload.get("thought_process") or baseline_trace.thought_process),
            speech_rate=max(0.85, min(1.15, raw_rate)),
            speech_pitch=max(0.90, min(1.10, raw_pitch)),
            llm_provider=llm_provider_name,
            detected_intent=str(llm_payload.get("intent") or baseline_trace.detected_intent),
            insurance_sector=str(llm_payload.get("insurance_sector") or "motor"),
            applied_audio_tags=[],
            applied_gnani_tags=[],
            prompt_version=active_prompt_version,
            prompt_injection_detected=prompt_injection_flagged,
            discarded_slot_count=discarded_slot_count,
        )

        raw_speech = re.sub(
            r"[*_#`]",
            "",
            redaction_session.restore_text(str(llm_payload.get("speech_text") or raw_reply).strip()),
        )
        if _looks_like_json_or_code(raw_speech):
            raw_speech = raw_reply
        speech_text = strip_audio_tags(raw_speech) or reply_text
    else:
        reasoning_trace = baseline_trace.model_copy(
            update={
                "prompt_version": active_prompt_version,
                "prompt_injection_detected": prompt_injection_flagged,
                "discarded_slot_count": discarded_slot_count,
                "applied_audio_tags": [],
                "applied_gnani_tags": [],
            }
        )
        if pure_greeting:
            reply_text = _format_greeting_reply(resolved_lang, history)
        elif asked_question and not newly_captured and not updated_existing:
            reply_text = _answer_clarifying_question(raw_text, missing, resolved_lang, history, reasoning_trace)
        else:
            ack_part = _format_natural_ack(
                newly_captured=newly_captured,
                updated_fields=updated_existing,
                lang=resolved_lang,
                is_first_turn=is_first_turn,
                history=history,
                trace=reasoning_trace,
                newly_captured_model=newly_captured_model,
            )
            insight_part = _format_reasoning_insight(
                trace=reasoning_trace,
                lang=resolved_lang,
                missing=missing,
                history=history,
            )
            ask_part = _ask_missing_naturally(missing, resolved_lang, history, reasoning_trace)
            pieces = [p for p in (ack_part, insight_part, ask_part) if p]
            reply_text = " ".join(pieces).strip()

        reply_text = strip_audio_tags(reply_text)
        speech_text = _tune_prosody_speech_text(reply_text, reasoning_trace, is_complete=is_complete)

    if merged.get("vehicle_type"):
        vt_low = merged["vehicle_type"].lower()
        resolved_vtype = "two_wheeler" if vt_low in ("bike", "motorcycle", "scooter") else "four_wheeler"
    else:
        resolved_vtype = slots.get("claimed_vehicle_type")

    merged_motor_slots: Dict[str, Any] = {}
    if isinstance(known_motor_slots, dict):
        merged_motor_slots.update(_sanitize_motor_slots_dict(known_motor_slots, resolved_vtype))
    if not _is_pure_greeting_or_mic_check(raw_text):
        det_motor = extract_group_a_motor_slots(raw_text, resolved_vehicle_type=resolved_vtype)
        merged_motor_slots.update(_sanitize_motor_slots_dict(det_motor, resolved_vtype))
        if grounded_llm_motor_slots:
            llm_motor = _sanitize_motor_slots_dict(grounded_llm_motor_slots, resolved_vtype)
            for mk, mv in llm_motor.items():
                if mk not in merged_motor_slots:
                    merged_motor_slots[mk] = mv

    # Attach grounded provenance records for any locally extracted slots not already recorded by LLM
    recorded_fields = {r["field_name"] for r in grounded_slot_records}
    local_slot_candidates = {k: v for k, v in turn_extracted.items() if k not in recorded_fields and v}
    if det_make_model and "vehicle_make_model" not in recorded_fields:
        local_slot_candidates["vehicle_make_model"] = det_make_model
    det_records = build_deterministic_slot_records(
        local_slot_candidates,
        original_text=raw_text,
        prompt_version=active_prompt_version,
        redaction_session=redaction_session,
    )
    grounded_slot_records.extend(rec.model_dump(mode="json") for rec in det_records)

    reg_val = (
        merged_motor_slots.get("claimed_registration")
        or slots.get("vehicle_registration")
        or merged.get("policy_reference")
    )
    if reg_val and not merged_motor_slots.get("claimed_registration"):
        norm_p = _extract_universal_indian_registration(str(reg_val))
        if norm_p:
            merged_motor_slots["claimed_registration"] = norm_p

    if resolved_make_model and not merged_motor_slots.get("vehicle_make_model"):
        merged_motor_slots["vehicle_make_model"] = resolved_make_model

    if resolved_vtype == "two_wheeler":
        merged_motor_slots.pop("occupants_count", None)
    elif resolved_vtype == "four_wheeler":
        merged_motor_slots.pop("pillion_rider_present", None)

    # S3.8: Voice Read-Back Confirmation Machine
    out_readback_state = readback_state or "collecting"
    readback_prompt: Optional[str] = None
    statement_confirmed = False
    statement_ledger_seq: Optional[int] = None
    readback_fields_snapshot: Dict[str, Optional[str]] = {
        "claimed_registration": merged_motor_slots.get("claimed_registration") or slots.get("vehicle_registration"),
        "policy_reference": merged.get("policy_reference"),
        "incident_date": merged.get("incident_date"),
        "incident_location": merged.get("incident_location"),
    }

    if readback_state == "awaiting_readback_confirmation":
        rb = parse_readback_response(raw_text, readback_fields_snapshot, lang=resolved_lang)
        if rb["action"] == "confirmed":
            out_readback_state = "confirmed"
            statement_confirmed = True
            if claim_id:
                try:
                    from ..ledger import append_ledger_event

                    entry = await append_ledger_event(
                        organisation_id=organisation_id or "ORG-DEFAULT",
                        claim_id=claim_id,
                        event_type="statement_confirmed",
                        actor_id=actor_id or "claimant",
                        payload={
                            "native_language": resolved_lang,
                            "confirmed_fields": readback_fields_snapshot,
                            "confirmation_utterance": raw_text,
                        },
                    )
                    statement_ledger_seq = int(entry["seq"])
                except Exception:
                    statement_ledger_seq = None
        elif rb["action"] == "corrected":
            for ck, cv in rb["corrected_fields"].items():
                if ck == "claimed_registration":
                    merged_motor_slots["claimed_registration"] = cv
                    readback_fields_snapshot["claimed_registration"] = cv
                else:
                    merged[ck] = cv
                    readback_fields_snapshot[ck] = cv
            out_readback_state = "awaiting_readback_confirmation"
            readback_prompt = build_readback_prompt(readback_fields_snapshot, resolved_lang)
        elif rb["action"] == "clear_and_reprompt":
            for clr in rb["cleared_fields"]:
                if clr == "claimed_registration":
                    merged_motor_slots.pop("claimed_registration", None)
                    readback_fields_snapshot["claimed_registration"] = None
                else:
                    merged[clr] = None
                    readback_fields_snapshot[clr] = None
            out_readback_state = "correcting_slot"
            readback_prompt = build_readback_prompt(readback_fields_snapshot, resolved_lang)
        else:
            out_readback_state = "awaiting_readback_confirmation"
            readback_prompt = build_readback_prompt(readback_fields_snapshot, resolved_lang)
    elif is_complete and out_readback_state != "confirmed":
        out_readback_state = "awaiting_readback_confirmation"
        readback_prompt = build_readback_prompt(readback_fields_snapshot, resolved_lang)

    return {
        "transcript": raw_text,
        "detected_language": slots.get("detected_language") or resolved_lang,
        "assistant_language": resolved_lang,
        "reply_text": reply_text,
        "assistant_dialogue": reply_text,
        "assistant_speech_text": speech_text,
        "fields": final_fields,
        "missing_fields": missing,
        "known_fields": merged,
        "newly_captured": newly_captured,
        "claimed_vehicle_type": resolved_vtype,
        "vehicle_make_model": resolved_make_model,
        "vehicle_registration": merged.get("policy_reference") or slots.get("vehicle_registration"),
        "claimed_registration": merged_motor_slots.get("claimed_registration"),
        "motor_slots": merged_motor_slots,
        "damage_keywords": slots.get("damage_keywords", []),
        "incident_description": merged.get("damage_description"),
        "is_complete": is_complete,
        "no_speech_detected": False,
        "reasoning_trace": reasoning_trace,
        "prompt_version": active_prompt_version,
        "extracted_slot_records": grounded_slot_records,
        "readback_state": out_readback_state,
        "readback_prompt": readback_prompt,
        "readback_fields": readback_fields_snapshot,
        "statement_confirmed": statement_confirmed,
        "statement_ledger_seq": statement_ledger_seq,
    }
