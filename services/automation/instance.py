"""One running copy of the app for scripts/real_db_checks.py: several of these share one real MongoDB.

Reads one JSON command per line and answers one JSON line. ``at`` (a time stamp) makes several copies
start the same thing at the same moment. Every call of an escrow or payout provider is also written to
the collection ``probe_calls``, so the parent can count what really went out, whichever copy sent it.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from typing import Any

_FLOW_SWITCHES = ("SUPPLIER_CONFIRMATION_REQUIRED", "PO_ACK_REQUIRED", "QC_READINESS_DATE_REQUIRED", "QC_FACILITY_ADDRESS_REQUIRED",
                  "NEGOTIATION_PACKING_REQUIRED", "SUPPLIER_BANK_VERIFICATION_REQUIRED", "REGISTRATIONS_REQUIRED", "COUNTRY_PROFILE_REQUIRED",
                  "QUESTION_AGENT_ENABLED", "FX_PEGS_ENABLED", "CONTAINER_SURVEY_REQUIRED")


def _count_provider_calls(col: Any) -> None:
    from shared.connectors.escrow import TazapayEscrowConnector
    from shared.connectors.payments import PayoneerConnector

    def wrap(cls: Any, name: str, label: str) -> None:
        real = getattr(cls, name)

        async def counted(self: Any, request: dict[str, Any]) -> Any:
            await col.insert_one({"call": label, "by": os.getpid(), **{
                k: request.get(k) for k in ("ext_ref", "payee_id", "amount", "tranche_id", "idempotency_key")}})
            await asyncio.sleep(0.05)  # a provider takes a moment: the window in which a second copy could slip through
            return await real(self, request)
        setattr(cls, name, counted)
    wrap(TazapayEscrowConnector, "release", "release")
    wrap(TazapayEscrowConnector, "refund", "refund")
    wrap(PayoneerConnector, "book", "payout")


class Copy:
    def __init__(self, client: Any, background: set[Any]) -> None:
        from .engine import PERSONAS
        self.client, self.background, self.personas = client, background, PERSONAS

    async def settle(self) -> None:
        me, quiet = asyncio.current_task(), 0
        while quiet < 3:
            await asyncio.sleep(0.02)
            quiet = 0 if [t for t in asyncio.all_tasks() if t is not me and t not in self.background and not t.done()] else quiet + 1

    async def http(self, cmd: dict[str, Any]) -> dict[str, Any]:
        began = time.perf_counter()
        r = await self.client.request(cmd.get("method", "GET"), cmd["path"], json=cmd.get("body"), headers=self.personas[cmd.get("persona", "staff")])
        ms = round((time.perf_counter() - began) * 1000)
        try:
            body = r.json()
        except ValueError:
            body = r.text[:300]
        return {"status": r.status_code, "ms": ms, "body": body if cmd.get("body_back", True) else None}

    async def many(self, cmd: dict[str, Any]) -> dict[str, Any]:
        """``times`` calls of the same address, ``width`` at once: the time each took."""
        gate = asyncio.Semaphore(cmd.get("width", 5))

        async def one() -> dict[str, Any]:
            async with gate:
                return await self.http({**cmd, "body_back": False})
        rows = await asyncio.gather(*(one() for _ in range(cmd["times"])))
        return {"statuses": sorted({r["status"] for r in rows}), "ms": sorted(r["ms"] for r in rows)}

    async def seed(self, cmd: dict[str, Any]) -> dict[str, Any]:
        from . import seed
        await seed.confirm_hs()
        # one after the other: the seed switches the continuations off for a moment, for the whole process
        return {"ids": [await seed.seed_deal(cmd["deal_status"], **(cmd.get("args") or {})) for _ in range(cmd.get("count", 1))]}

    async def gate(self, cmd: dict[str, Any]) -> dict[str, Any]:
        from services.hitl_approval.schemas import CreateApprovalRequest
        from services.hitl_approval.service import create_approval
        g = await create_approval(CreateApprovalRequest(**{"autonomy_level": "L0", "summary": "real database check", **cmd["request"]}))
        return {"approval_id": g.approval_id, "status": g.status, "required": g.required_approvals}

    async def audit(self, cmd: dict[str, Any]) -> dict[str, Any]:
        from shared import audit_log
        written = [await audit_log.record("check", f"copy-{os.getpid()}", str(i)) for i in range(cmd["times"])]
        return {"written": sum(1 for w in written if w)}

    async def lease(self, cmd: dict[str, Any]) -> dict[str, Any]:
        from shared import leader_lock
        return {"won": await leader_lock.acquire(cmd["name"], 60, holder=str(os.getpid()))}

    async def escrow_event(self, cmd: dict[str, Any]) -> dict[str, Any]:
        from services.escrow_guard.schemas import EscrowFundedWebhookPayload
        from services.escrow_guard.service import handle_escrow_funded_webhook
        from services.escrow_guard import service

        async def signed(*_: Any, **__: Any) -> bool:
            return True  # signatures have their own cases; here only the money counts
        service.signature_valid = signed  # type: ignore[assignment]
        outs = await asyncio.gather(*(handle_escrow_funded_webhook(EscrowFundedWebhookPayload(**cmd["payload"]), {}, b"{}")
                                      for _ in range(cmd.get("times", 1))), return_exceptions=True)
        return {"replayed": sum(1 for o in outs if isinstance(o, dict) and o.get("replayed")), "errors": [repr(o) for o in outs if isinstance(o, BaseException)]}

    async def die(self, cmd: dict[str, Any]) -> dict[str, Any]:
        """Approve a gate; the process is gone the moment its work begins (``where`` "start"), or right
        after the payout provider took the order and before its answer was saved ("provider")."""
        async def gone(*_: Any, **__: Any) -> None:
            os._exit(9)
        if cmd["where"] == "provider":
            from shared.connectors.payments import PayoneerConnector
            real = PayoneerConnector.book

            async def paid_then_gone(connector: Any, request: dict[str, Any]) -> None:
                await real(connector, request)
                os._exit(9)
            PayoneerConnector.book = paid_then_gone  # type: ignore[method-assign,assignment]
        else:
            from services.hitl_approval import service
            service.execute_callback = gone  # type: ignore[assignment]
        return await self.http({"method": "POST", "path": f"/hitl-approval/approvals/{cmd['approval_id']}/resolve",
                                "body": {"decision": "APPROVE", "resolved_by": "staff"}})

    async def recover(self, cmd: dict[str, Any]) -> dict[str, Any]:
        from datetime import datetime, timedelta, timezone

        from shared.orchestration import recovery
        return await recovery.sweep(datetime.now(timezone.utc) + timedelta(minutes=cmd.get("minutes_later", 0)))


async def _serve(run_id: str) -> None:
    import httpx

    import app as portless_app
    from . import steps  # noqa: F401 — the fixtures the seed needs
    from .safety import AUTOMATION_DB, assert_on_automation_database, without_startup_resume
    from .worker import _hook_mail_and_llm

    _hook_mail_and_llm([], [], {"real_recipients": [], "all_llm": False})
    without_startup_resume()
    for name in _FLOW_SWITCHES:
        os.environ[name] = "false"
    application = portless_app.app
    async with application.router.lifespan_context(application):
        assert_on_automation_database()
        from shared.mongo import get_client
        _count_provider_calls(get_client(os.environ["MONGO_URI"])[AUTOMATION_DB]["probe_calls"])
        background = set(asyncio.all_tasks())
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=application, raise_app_exceptions=False), base_url="http://copy", timeout=120) as client:
            copy = Copy(client, background)
            print(json.dumps({"ready": True, "pid": os.getpid()}), flush=True)
            loop = asyncio.get_running_loop()
            while line := await loop.run_in_executor(None, sys.stdin.readline):
                cmd = json.loads(line)
                if cmd["op"] == "stop":
                    break
                if cmd.get("at"):
                    await asyncio.sleep(max(0.0, cmd["at"] - time.time()))
                try:
                    out = await getattr(copy, cmd["op"])(cmd)
                    if cmd.get("settle", True):
                        await asyncio.wait_for(copy.settle(), 60)
                except Exception as exc:  # noqa: BLE001 — the parent judges it
                    out = {"error": f"{type(exc).__name__}: {exc}"[:500]}
                print("ANSWER " + json.dumps(out, default=str), flush=True)


def main() -> int:
    from .worker import prepare
    prepare(sys.argv[1])
    asyncio.run(_serve(sys.argv[1]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
