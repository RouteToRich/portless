"""Post-deploy smoke test script (scripts/smoke_check.py) on a mocked backend."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import httpx

_spec = importlib.util.spec_from_file_location("smoke_check", Path(__file__).resolve().parents[1] / "scripts" / "smoke_check.py")
smoke = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(smoke)


def _backend(*, readiness=None, broken=(), seen=None):
    readiness = readiness or {"checks": [{"id": "mongo", "status": "ok"}]}

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append((request.url.path, request.headers.get("authorization")))
        path = request.url.path
        if any(path.startswith(b) for b in broken):
            return httpx.Response(500, json={"detail": "boom"})
        if path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if path == "/health/readiness":
            return httpx.Response(200, json=readiness)
        return httpx.Response(200, json=[])
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_a_healthy_backend_passes_and_sends_the_token():
    seen = []
    report = await smoke.run("https://api.x", "tok", client=_backend(seen=seen))
    assert report["ok"] and len(report["results"]) == 1 + len(smoke.MODULES) + 1 + len(smoke.READS)
    assert ("/health/readiness", "Bearer tok") in seen and ("/deals", "Bearer tok") in seen


async def test_a_readiness_fail_or_warning_fails_the_rollout(monkeypatch):
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    fail = {"checks": [{"id": "smtp", "status": "fail"}, {"id": "four_eyes", "status": "warn"}]}
    report = await smoke.run("https://api.x", "tok", client=_backend(readiness=fail))
    assert not report["ok"] and "fail: smtp" in next(r["detail"] for r in report["results"] if r["check"] == "readiness")
    warn = {"checks": [{"id": "four_eyes", "status": "warn"}]}
    assert not (await smoke.run("https://api.x", "tok", client=_backend(readiness=warn)))["ok"]
    assert (await smoke.run("https://api.x", "tok", allow_warn=True, client=_backend(readiness=warn)))["ok"]


async def test_settings_still_to_be_made_are_not_a_fault_of_the_new_version(monkeypatch):
    fail = {"profile": "staging", "checks": [{"id": "smtp", "status": "fail"}]}
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    report = await smoke.run("https://api.x", "tok", allow_warn=True, client=_backend(readiness=fail))
    said = next(r["detail"] for r in report["results"] if r["check"] == "readiness")
    assert report["ok"] and "fail: 1" in said and "smtp" not in said  # the log is public
    live = fail | {"profile": "production"}
    assert not (await smoke.run("https://api.x", "tok", allow_warn=True, client=_backend(readiness=live)))["ok"]


async def test_a_broken_module_fails():
    report = await smoke.run("https://api.x", "tok", client=_backend(broken=("/escrow-guard",)))
    failed = {r["check"] for r in report["results"] if not r["ok"]}
    assert failed == {"escrow-guard health", "read escrow ledgers"}


async def test_unreachable_backend():
    def down(request):
        raise httpx.ConnectError("refused", request=request)
    report = await smoke.run("https://api.x", None, client=httpx.AsyncClient(transport=httpx.MockTransport(down)))
    assert report["unreachable"] and not report["ok"]


async def test_a_failed_check_tells_and_a_late_deploy_is_a_failure(monkeypatch):
    told = []

    async def alert(text, *_a):
        told.append(text)

    async def fine(*_a, **_k):
        return {"ok": True, "unreachable": False, "results": [{"check": "health", "ok": True, "detail": ""}]}
    monkeypatch.setattr(smoke, "alert", alert)
    monkeypatch.setattr(smoke, "run", fine)
    assert (await smoke._all("https://api.x", None, True, None))["ok"] and not told
    report = await smoke._all("https://api.x", None, True, "commit abc is not live")
    assert not report["ok"] and "commit abc is not live" in told[0]


def test_waiting_for_the_pushed_commit():
    answers = iter([httpx.ConnectError("x"), httpx.Response(200, json={"status": "ok"}), httpx.Response(200, json={"commit": "abc"})])

    def get(url, timeout):
        a = next(answers)
        if isinstance(a, Exception):
            raise a
        return a
    assert smoke.wait_for("https://b/", "abc", get=get, sleep=lambda s: None) is None
    clock = iter([0.0, 9999.0]).__next__
    out = smoke.wait_for("https://b", "abcdefghij", get=lambda u, timeout: httpx.Response(200, json={"commit": "old"}), sleep=lambda s: None, clock=clock)
    assert "abcdefg is not live" in out and "running: old" in out


def test_exit_codes(monkeypatch):
    # main() runs the async check with asyncio.run; the test replaces that seam (never
    # asyncio.run inside the suite).
    for report, code in (({"ok": True, "unreachable": False}, 0), ({"ok": False, "unreachable": False}, 1),
                         ({"ok": False, "unreachable": True}, 2)):
        monkeypatch.setattr(smoke, "_execute", lambda *a, r=report: {**r, "results": []})
        assert smoke.main(["--base", "https://api.x"]) == code
