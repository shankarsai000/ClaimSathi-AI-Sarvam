"""ClaimSathi AI (Sarvam Edition) — Day 1 FastAPI bootstrap."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .config import get_settings
from .routes import health

settings = get_settings()

app = FastAPI(
    title="ClaimSathi AI (Sarvam Edition)",
    description=(
        "Multilingual motor insurance claims & evidence integrity platform powered exclusively "
        "by Sarvam AI (Day 1 of 5 progressive hackathon build)."
    ),
    version="0.1.0-day1",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(health.router, prefix="/api")


@app.get("/", tags=["Status"])
async def root_status():
    return {
        "service": "ClaimSathi AI (Sarvam Edition)",
        "build_stage": "day-1-foundation",
        "status": "building",
        "ai_provider": "sarvam",
    }
