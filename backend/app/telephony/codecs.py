"""Pure-Python ITU-T G.711 (mu-law / A-law) 8 kHz Telephony Codecs & Resampler [S5.2][G-16].

Zero dependency on deprecated/removed `audioop`; runs identically across Python 3.11–3.14+.
Supports Exotel / Ozonetel / Twilio India 8 kHz media streams (mu-law, A-law, linear PCM16).
"""

from __future__ import annotations

import io
import math
import random
import struct
import wave
from typing import Tuple

TELEPHONY_SAMPLE_RATE_HZ = 8000
_ULAW_BIAS = 0x84
_ULAW_CLIP = 32635
_ALAW_CLIP = 32635


def _linear_to_mulaw_sample(sample: int) -> int:
    sign = 0x80 if sample < 0 else 0x00
    if sample < 0:
        sample = -sample
    if sample > _ULAW_CLIP:
        sample = _ULAW_CLIP
    sample += _ULAW_BIAS

    exponent = 7
    mask = 0x4000
    while (sample & mask) == 0 and exponent > 0:
        exponent -= 1
        mask >>= 1

    mantissa = (sample >> (exponent + 3)) & 0x0F
    return (~(sign | (exponent << 4) | mantissa)) & 0xFF


def _mulaw_to_linear_sample(u_val: int) -> int:
    u_val = (~u_val) & 0xFF
    sign = u_val & 0x80
    exponent = (u_val >> 4) & 0x07
    mantissa = u_val & 0x0F
    sample = ((mantissa << 3) + _ULAW_BIAS) << exponent
    sample -= _ULAW_BIAS
    return -sample if sign else sample


def _linear_to_alaw_sample(sample: int) -> int:
    mask = 0xD5
    if sample < 0:
        sample = -sample - 1
        if sample < 0:
            sample = 0
        mask = 0x55
    if sample > _ALAW_CLIP:
        sample = _ALAW_CLIP

    if sample >= 256:
        exponent = 7
        exp_mask = 0x4000
        while (sample & exp_mask) == 0 and exponent > 1:
            exponent -= 1
            exp_mask >>= 1
        mantissa = (sample >> (exponent + 3)) & 0x0F
        aval = (exponent << 4) | mantissa
    else:
        aval = sample >> 4
    return (aval ^ mask) & 0xFF


def _alaw_to_linear_sample(a_val: int) -> int:
    a_val = (a_val ^ 0x55) & 0xFF
    sign = a_val & 0x80
    exponent = (a_val >> 4) & 0x07
    mantissa = a_val & 0x0F
    if exponent == 0:
        sample = (mantissa << 4) + 8
    else:
        sample = ((mantissa << 4) + 0x108) << (exponent - 1)
    return sample if sign else -sample


# Precompute 256-entry lookup tables for fast decode
_ULAW_DECODE_LUT = tuple(_mulaw_to_linear_sample(i) for i in range(256))
_ALAW_DECODE_LUT = tuple(_alaw_to_linear_sample(i) for i in range(256))


def mulaw_to_pcm16(data: bytes) -> bytes:
    """Decode 8-bit ITU-T G.711 mu-law bytes into signed 16-bit LE linear PCM."""
    if not data:
        return b""
    samples = [_ULAW_DECODE_LUT[b] for b in data]
    return struct.pack(f"<{len(samples)}h", *samples)


def pcm16_to_mulaw(pcm16: bytes) -> bytes:
    """Encode signed 16-bit LE linear PCM bytes into 8-bit ITU-T G.711 mu-law."""
    usable = len(pcm16) - (len(pcm16) % 2)
    if usable <= 0:
        return b""
    samples = struct.unpack(f"<{usable // 2}h", pcm16[:usable])
    return bytes(_linear_to_mulaw_sample(s) for s in samples)


def alaw_to_pcm16(data: bytes) -> bytes:
    """Decode 8-bit ITU-T G.711 A-law bytes into signed 16-bit LE linear PCM."""
    if not data:
        return b""
    samples = [_ALAW_DECODE_LUT[b] for b in data]
    return struct.pack(f"<{len(samples)}h", *samples)


def pcm16_to_alaw(pcm16: bytes) -> bytes:
    """Encode signed 16-bit LE linear PCM bytes into 8-bit ITU-T G.711 A-law."""
    usable = len(pcm16) - (len(pcm16) % 2)
    if usable <= 0:
        return b""
    samples = struct.unpack(f"<{usable // 2}h", pcm16[:usable])
    return bytes(_linear_to_alaw_sample(s) for s in samples)


def decode_telephony_frame(payload: bytes, codec: str) -> bytes:
    """Decode incoming telephony media bytes (`mulaw` | `alaw` | `pcm16`) into 8 kHz PCM16."""
    norm = (codec or "mulaw").strip().lower()
    if norm in ("mulaw", "ulaw", "pcmu"):
        return mulaw_to_pcm16(payload)
    if norm in ("alaw", "pcma"):
        return alaw_to_pcm16(payload)
    if norm in ("pcm16", "linear16", "l16"):
        usable = len(payload) - (len(payload) % 2)
        return payload[:usable]
    raise ValueError(f"Unsupported telephony codec '{codec}'. Allowed: mulaw, alaw, pcm16.")


def encode_telephony_frame(pcm16: bytes, codec: str) -> bytes:
    """Encode 8 kHz signed 16-bit LE PCM bytes to outbound telephony codec bytes."""
    norm = (codec or "mulaw").strip().lower()
    if norm in ("mulaw", "ulaw", "pcmu"):
        return pcm16_to_mulaw(pcm16)
    if norm in ("alaw", "pcma"):
        return pcm16_to_alaw(pcm16)
    if norm in ("pcm16", "linear16", "l16"):
        usable = len(pcm16) - (len(pcm16) % 2)
        return pcm16[:usable]
    raise ValueError(f"Unsupported telephony codec '{codec}'. Allowed: mulaw, alaw, pcm16.")


def resample_pcm16(pcm16: bytes, src_rate: int, dst_rate: int) -> bytes:
    """Deterministic linear resampler for mono signed 16-bit LE PCM (e.g. 16/24 kHz <-> 8 kHz)."""
    usable = len(pcm16) - (len(pcm16) % 2)
    if usable <= 0 or src_rate <= 0 or dst_rate <= 0:
        return b""
    if src_rate == dst_rate:
        return pcm16[:usable]
    src_samples = struct.unpack(f"<{usable // 2}h", pcm16[:usable])
    n_src = len(src_samples)
    n_dst = max(1, int(round(n_src * (float(dst_rate) / float(src_rate)))))
    if n_src == 1:
        return struct.pack(f"<{n_dst}h", *([src_samples[0]] * n_dst))

    out: list[int] = []
    ratio = float(n_src - 1) / float(max(1, n_dst - 1))
    for i in range(n_dst):
        pos = i * ratio
        idx = int(pos)
        frac = pos - idx
        if idx >= n_src - 1:
            val = float(src_samples[-1])
        else:
            val = src_samples[idx] * (1.0 - frac) + src_samples[idx + 1] * frac
        out.append(max(-32768, min(32767, int(round(val)))))
    return struct.pack(f"<{len(out)}h", *out)


def pcm16_8khz_to_wav_bytes(pcm16: bytes, sample_rate: int = TELEPHONY_SAMPLE_RATE_HZ) -> bytes:
    """Wrap mono signed 16-bit LE PCM bytes into a standard RIFF WAV container."""
    usable = len(pcm16) - (len(pcm16) % 2)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(sample_rate))
        wf.writeframes(pcm16[:usable])
    return buf.getvalue()


def wav_bytes_to_pcm16_8khz(wav_bytes: bytes) -> Tuple[bytes, int]:
    """Decode WAV bytes (mono/stereo 16-bit PCM) into mono 8 kHz PCM16 bytes."""
    if not wav_bytes:
        return b"", TELEPHONY_SAMPLE_RATE_HZ
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            src_rate = wf.getframerate()
            frames = wf.readframes(wf.getnframes())
    except Exception:
        return b"", TELEPHONY_SAMPLE_RATE_HZ

    if sampwidth != 2 or not frames:
        return b"", TELEPHONY_SAMPLE_RATE_HZ

    if channels > 1:
        total_samples = len(frames) // 2
        vals = struct.unpack(f"<{total_samples}h", frames[: total_samples * 2])
        mono_vals = [
            int(sum(vals[i : i + channels]) / channels)
            for i in range(0, total_samples - (total_samples % channels), channels)
        ]
        frames = struct.pack(f"<{len(mono_vals)}h", *mono_vals)

    pcm_8k = resample_pcm16(frames, src_rate, TELEPHONY_SAMPLE_RATE_HZ)
    return pcm_8k, TELEPHONY_SAMPLE_RATE_HZ


def simulate_8khz_telephone_wav(
    duration_s: float = 1.0,
    *,
    seed: int = 42,
    ambient_noise_level: float = 0.08,
    base_freq_hz: float = 185.0,
) -> bytes:
    """Generate a reproducible 8 kHz G.711 mu-law round-tripped telephone WAV fixture.

    Models narrowband 300–3400 Hz speech harmonics with roadside ambient engine noise
    quantized through ITU-T G.711 mu-law (codec-accurate 8 kHz telephone audio).
    """
    rng = random.Random(seed)  # nosec B311
    n_samples = max(800, int(round(duration_s * TELEPHONY_SAMPLE_RATE_HZ)))
    samples: list[int] = []
    for i in range(n_samples):
        t = i / float(TELEPHONY_SAMPLE_RATE_HZ)
        # Voice-band syllabic envelope (300–3400 Hz narrowband telephone harmonics)
        envelope = 0.55 + 0.45 * math.sin(2.0 * math.pi * 3.5 * t)
        voice = (
            0.45 * math.sin(2.0 * math.pi * (base_freq_hz * 2.0) * t)
            + 0.30 * math.sin(2.0 * math.pi * (base_freq_hz * 4.0) * t)
            + 0.15 * math.sin(2.0 * math.pi * (base_freq_hz * 7.0) * t)
        ) * envelope
        # Roadside low-frequency engine rumble + broadband telephone hiss
        roadside = ambient_noise_level * (
            0.6 * math.sin(2.0 * math.pi * 320.0 * t) + rng.uniform(-1.0, 1.0)
        )
        val = max(-0.98, min(0.98, 0.55 * voice + roadside))
        samples.append(int(round(val * 32767.0)))

    pcm16 = struct.pack(f"<{len(samples)}h", *samples)
    # Round-trip through real G.711 mu-law quantization
    ulaw = pcm16_to_mulaw(pcm16)
    pcm16_quantized = mulaw_to_pcm16(ulaw)
    return pcm16_8khz_to_wav_bytes(pcm16_quantized, sample_rate=TELEPHONY_SAMPLE_RATE_HZ)
