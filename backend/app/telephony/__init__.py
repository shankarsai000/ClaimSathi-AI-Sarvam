"""8 kHz Inbound Telephony Streaming Bridge & Notification Adapters [S5.2][G-16]."""

from .codecs import (
    TELEPHONY_SAMPLE_RATE_HZ,
    alaw_to_pcm16,
    mulaw_to_pcm16,
    pcm16_8khz_to_wav_bytes,
    pcm16_to_alaw,
    pcm16_to_mulaw,
    resample_pcm16,
    simulate_8khz_telephone_wav,
    wav_bytes_to_pcm16_8khz,
)
from .notifications import TelephonyNotificationAdapter

__all__ = [
    "TELEPHONY_SAMPLE_RATE_HZ",
    "TelephonyNotificationAdapter",
    "alaw_to_pcm16",
    "mulaw_to_pcm16",
    "pcm16_8khz_to_wav_bytes",
    "pcm16_to_alaw",
    "pcm16_to_mulaw",
    "resample_pcm16",
    "simulate_8khz_telephone_wav",
    "wav_bytes_to_pcm16_8khz",
]
