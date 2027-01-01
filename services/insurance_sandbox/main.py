"""Insurance sandbox app: ``make insurance-sandbox`` (port 8017) or in process via ASGI. Not a real insurer."""
from __future__ import annotations

from fastapi import FastAPI

from . import redkik


def create_app() -> FastAPI:
    application = FastAPI(title="PortLess insurance sandbox",
                          description="Redkik quote / purchase / certificate simulation. Not a real insurer.")
    application.include_router(redkik.router, tags=["redkik"])

    @application.get("/health")
    async def health() -> dict[str, str]:
        return {"service": "insurance-sandbox", "status": "ok"}

    return application


app = create_app()


def reset() -> None:
    redkik.STATE.reset()
