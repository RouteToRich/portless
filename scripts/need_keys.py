"""Fail a GitHub job whose keys are not set: a check that checks nothing must be red, not green.

    python3 scripts/need_keys.py MONGO_URI LLM_GATEWAY_URL [--nice HITL_TELEGRAM_BOT_TOKEN]

Names after ``--nice`` only give a warning. Values are never printed.
"""
from __future__ import annotations

import os
import sys


def missing(names: list[str]) -> list[str]:
    return [n for n in names if not os.getenv(n, "").strip()]


def main(argv: list[str]) -> int:
    cut = argv.index("--nice") if "--nice" in argv else len(argv)
    need, nice = missing(argv[:cut]), missing(argv[cut + 1:])
    where = "GitHub repository Settings, Secrets and variables, Actions (TRACKER.md, Y05)"
    if nice:
        print(f"::warning::not set: {', '.join(nice)} - no Telegram message is sent. Set them in {where}.")
    if need:
        print(f"::error::this check cannot run without {', '.join(need)}. Set them in {where}.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
