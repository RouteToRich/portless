"""The identity a GitHub Actions job shows our backend: GitHub's own signed token of this very workflow,
valid for a few minutes (the job needs ``permissions: id-token: write``). Nothing is stored.
See shared/auth/scheduler_token.py for what it opens. Standard library only."""
from __future__ import annotations

import json
import os
import urllib.request

AUDIENCE = "portless-scheduler"


def github_token() -> str:
    url = os.environ["ACTIONS_ID_TOKEN_REQUEST_URL"] + f"&audience={AUDIENCE}"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {os.environ['ACTIONS_ID_TOKEN_REQUEST_TOKEN']}"})
    with urllib.request.urlopen(req, timeout=30) as r:  # noqa: S310 - GitHub's own address
        return json.load(r)["value"]


def token_for_checks(given: str | None = None) -> str | None:
    """The token named by hand, else the job's own identity, else None (a run on a desk without one)."""
    if given:
        return given
    return github_token() if os.getenv("ACTIONS_ID_TOKEN_REQUEST_URL") else None
