"""A second PortLess for trying things out, next to the live one (TRACKER C34, docs/operations/TEST_SYSTEM.md).

``TEST_SYSTEM=true`` makes an installation one where nothing is real: partners answer from stubs
(``INTEGRATION_MODE=sandbox``) and no e-mail, message or paid search leaves it. It refuses to start
when it could touch the live one: the live database, or any real mailbox, bot or partner key.
Called before any settings are read (``app.py``).
"""
from __future__ import annotations

import os

from shared.integration_mode import configured

LIVE_DATABASES = ("portless", "portless_automation")
REAL_KEYS = (
    "GMAIL_SENDER_ADDRESS", "GMAIL_APP_PASSWORD", "IMAP_USER", "IMAP_PASSWORD", "HITL_TELEGRAM_BOT_TOKEN",
    "HITL_NOTIFY_WEBHOOK_URL", "WHATSAPP_ACCESS_TOKEN", "APIFY_TOKEN", "GOOGLE_DRIVE_REFRESH_TOKEN",
    "TAZAPAY_API_KEY", "ESCROW_COM_API_KEY", "STRIPE_SECRET_KEY", "PAYONEER_CLIENT_ID", "MAERSK_CONSUMER_KEY",
    "REDKIK_CLIENT_ID", "INSURER_DECLARATION_EMAIL", "QIMA_API_ACCESS_TOKEN", "QIMA_PASSWORD", "SGS_BOOKING_EMAIL",
    "BUREAU_VERITAS_BOOKING_EMAIL", "COGOPORT_API_KEY", "FREIGHTOS_API_KEY", "ICEGATE_API_KEY",
)
"""Each of these reaches a real person, moves real money or goods, or costs money per call."""

_OWN_DATABASE = "_MONGO_DB_NAME"


def on() -> bool:
    return os.getenv("TEST_SYSTEM", "").strip().lower() in ("1", "true", "yes", "on")


def problems() -> list[str]:
    """Why this installation must not run as a test system."""
    out = []
    name = os.getenv("MONGO_DB_NAME", "").strip().lower()
    if not name or name in LIVE_DATABASES:
        out.append("MONGO_DB_NAME must be a database of its own, for example portless_test")
    out += [f"{k} names the live database" for k, v in sorted(os.environ.items())
            if k.endswith(_OWN_DATABASE) and v.strip().lower() in LIVE_DATABASES]
    if os.getenv("ENV_PROFILE", "").strip().lower() == "production":
        out.append("ENV_PROFILE must not be production")
    if os.getenv("INTEGRATION_MODE", "sandbox").strip().lower() != "sandbox":
        out.append("INTEGRATION_MODE must be sandbox")
    out += [f"{k} is a real key and must be removed" for k in REAL_KEYS if configured(k)]
    return out


def prepare() -> None:
    """Refuse, or set what a test system needs. Nothing at all on every other installation."""
    if not on():
        return
    found = problems()
    if found:
        raise SystemExit("The test system does not start: " + "; ".join(found))
    os.environ["INTEGRATION_MODE"] = "sandbox"
    os.environ["APIFY_TOKEN_AUTODISCOVER"] = "false"
    os.environ["KNOWLEDGE_ENABLED"] = "false"  # its memory is shared with the live system
    for key in REAL_KEYS:  # a value of a local .env file must not come in later
        os.environ[key] = ""
