"""Several copies of the app on one real MongoDB, as on the deployed app: what only then can go wrong.

    docker run -d -p 27101:27017 mongo:7        # throw-away
    python -X utf8 scripts/real_db_checks.py mongodb://127.0.0.1:27101 [--copies 4] [--deals 300]

Two people on one approval, the same payment asked from every copy at once, a provider that reports the
same payment many times, a copy that dies in the middle of a payment, the database gone during an approval,
hundreds of deals, and a restore from a dump. Every call of the escrow and payout provider (stubs) is
counted, so "paid once" is counted, not believed. The database is emptied first: only a server on this
computer is accepted. Exit 0 when every check holds.
"""
from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from queue import Empty, Queue
from typing import Any
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from catalogue_tests import assert_local, empty  # noqa: E402

ANSWER_SECONDS = 180
FOUR_EYES_USD = 24_000
"""Above every payout of the test deals (18,000), below a refund of the whole order (25,000)."""
LISTS = ("/deals?limit=100", "/deals/board/money", "/deals/prospects/desk", "/hitl-approval/approvals?status=PENDING",
         "/hitl-approval/daily-list", "/escrow-guard/ledgers")
LIST_LIMIT_MS = 8_000
"""A list with hundreds of deals, asked by every copy at once on one shared computer."""


def multiply(db: Any, deal: dict[str, Any], times: int) -> None:
    """The records of one test deal copied under new names: hundreds of deals in a second."""
    names = [str(deal[k]) for k in ("D", "uid", "N") if deal.get(k)]
    own = ("approval_id", "email_id", "payout_id", "document_id", "exception_id")

    def renamed(value: Any, mark: str) -> Any:
        if isinstance(value, str):
            for name in names:
                value = value.replace(name, f"{name}{mark}")
            return value
        if isinstance(value, dict):
            return {k: renamed(v, mark) for k, v in value.items()}
        return [renamed(v, mark) for v in value] if isinstance(value, list) else value
    for name in db.list_collection_names():
        if name in ("event_outbox", "audit_log", "watcher_locks", "stored_files"):
            continue
        rows = list(db[name].find({"deal_id": deal["D"]}, {"_id": 0}))
        copies = [{**renamed(r, f"-{n}"), **{k: f"{r[k]}-{n}" for k in own if r.get(k)}} for n in range(times) for r in rows]
        if copies:
            db[name].insert_many(copies)


class Line:
    """The network between the app and its database: a plain TCP relay that can be cut."""

    def __init__(self, uri: str) -> None:
        import socket
        self._target = (urlparse(uri).hostname or "127.0.0.1", urlparse(uri).port or 27017)
        self._open: set[Any] = set()
        self.is_cut = False
        self._server = socket.create_server(("127.0.0.1", 0))
        self.uri = f"mongodb://127.0.0.1:{self._server.getsockname()[1]}/?directConnection=true"
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        import socket
        while True:
            try:
                near, _ = self._server.accept()
            except OSError:
                return
            if self.is_cut:
                near.close()
                continue
            try:
                far = socket.create_connection(self._target)
            except OSError:
                near.close()
                continue
            for s in (near, far):
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self._open.add(s)
            for a, b in ((near, far), (far, near)):
                threading.Thread(target=self._pump, args=(a, b), daemon=True).start()

    def _pump(self, source: Any, sink: Any) -> None:
        try:
            while data := source.recv(65536):
                sink.sendall(data)
        except OSError:
            pass
        for s in (source, sink):
            self._open.discard(s)
            s.close()

    def cut(self) -> None:
        import socket
        self.is_cut = True
        for s in list(self._open):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def mend(self) -> None:
        self.is_cut = False


class Copy:
    """One process with the whole app in it (services/automation/instance.py)."""

    def __init__(self, n: int, env: dict[str, str]) -> None:
        self.name = f"copy-{n}"
        self._p = subprocess.Popen([sys.executable, "-X", "utf8", "-m", "services.automation.instance", f"real-db-{n}"], cwd=ROOT, env=env,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace")
        self._lines: Queue[str | None] = Queue()
        self._last: list[str] = []
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        for line in self._p.stdout or ():
            self._lines.put(line)
        self._lines.put(None)

    def _wait(self, prefix: str) -> dict[str, Any]:
        end = time.time() + ANSWER_SECONDS
        while True:
            try:
                line = self._lines.get(timeout=max(0.1, end - time.time()))
            except Empty:
                raise RuntimeError(f"{self.name} did not answer in {ANSWER_SECONDS} s: {''.join(self._last)[-800:]}") from None
            if line is None:
                return {"gone": True, "said": "".join(self._last)[-1500:]}
            if line.startswith(prefix):
                return dict(json.loads(line[len(prefix):] if prefix != "{" else line))
            self._last = [*self._last[-30:], line]

    def ready(self) -> Copy:
        first = self._wait("{")
        if not first.get("ready"):
            raise RuntimeError(f"{self.name} did not start: {first.get('said')}")
        return self

    def ask(self, op: str, **cmd: Any) -> dict[str, Any]:
        try:
            print(json.dumps({"op": op, **cmd}), file=self._p.stdin, flush=True)
        except OSError:
            return {"gone": True}
        return self._wait("ANSWER ")

    def stop(self) -> None:
        if self._p.poll() is None:
            self._p.kill()
        self._p.wait()


class Checks:
    def __init__(self, copies: list[Copy], db: Any, line: Line, deals: int) -> None:
        self.copies, self.db, self.line, self.deals = copies, db, line, deals

    # -- help -----------------------------------------------------------------------------------
    def together(self, asks: list[tuple[Copy, str, dict[str, Any]]]) -> list[dict[str, Any]]:
        """All at the same moment, each on its own copy."""
        at = time.time() + 0.3
        with ThreadPoolExecutor(len(asks)) as pool:
            return list(pool.map(lambda a: a[0].ask(a[1], at=at, **a[2]), asks))

    def seed(self, status: str, **args: Any) -> dict[str, Any]:
        out = self.copies[0].ask("seed", deal_status=status, args=args)
        if "ids" not in out:
            raise AssertionError(f"no test deal: {out}")
        return dict(out["ids"][0])

    def gate(self, action: str, deal: dict[str, Any], usd: float, payload: dict[str, Any]) -> str:
        out = self.copies[0].ask("gate", request={"action": action, "deal_id": deal["D"], "financial_impact_usd": usd, "callback_payload": payload})
        if out.get("status") != "PENDING":
            raise AssertionError(f"no gate: {out}")
        return str(out["approval_id"])

    def payout_gate(self, deal: dict[str, Any], usd: float) -> str:
        return self.gate("RELEASE_SUPPLIER_PAYOUT", deal, usd, {
            "deal_id": deal["D"], "payee_id": f"SUP-{deal['uid']}", "amount": usd, "total_owed": 20_000, "idempotency_key": f"pay-{deal['uid']}-{usd}"})

    @staticmethod
    def approve(gate: str, persona: str = "staff") -> dict[str, Any]:
        return {"method": "POST", "path": f"/hitl-approval/approvals/{gate}/resolve", "persona": persona,
                "body": {"decision": "APPROVE", "resolved_by": persona}}

    def approve_everywhere(self, gate: str) -> list[int]:
        return sorted(r.get("status", 0) for r in self.together([(c, "http", self.approve(gate)) for c in self.copies]))

    def calls(self, name: str, **where: Any) -> int:
        return int(self.db["probe_calls"].count_documents({"call": name, **where}))

    def hold(self, deal: dict[str, Any]) -> dict[str, Any]:
        return dict(self.db["escrow_holds"].find_one({"deal_id": deal["D"]}) or {})

    # -- the checks: each returns what it saw, or raises AssertionError ------------------------------
    def funding_reported_many_times(self) -> str:
        """The provider reports one payment ten times, on every copy at once: booked once, one purchase order to approve."""
        deal = self.seed("ESCROW_PENDING")
        payload = {"ext_ref": deal["ESC_REF"], "status": "FUNDED", "amount": 25_000, "currency": "USD", "event_id": "evt-1"}
        outs = self.together([(c, "escrow_event", {"payload": payload, "times": 3}) for c in self.copies])
        assert not any(o.get("error") or o.get("errors") for o in outs), outs
        hold, status = self.hold(deal), (self.db["deals"].find_one({"deal_id": deal["D"]}) or {}).get("status")
        assert (hold["status"], hold["funded_amount"], status) == ("FUNDED", 25_000, "ESCROW_FUNDED"), (hold["status"], hold["funded_amount"], status)
        gates = list(self.db["approvals"].find({"deal_id": deal["D"], "action": "ISSUE_PO"}))
        assert len(gates) == 1, f"{len(gates)} purchase order approvals"
        mails = self.db["email_history"].count_documents({"deal_id": deal["D"], "notice_kind": {"$regex": "payment_received"}})
        assert mails <= 1, f"{mails} payment e-mails"
        self.funded, self.po_gate = deal, gates[0]["approval_id"]
        return f"{3 * len(self.copies)} reports, booked once"

    def one_approval_pressed_everywhere(self) -> str:
        """The purchase order approved on every copy at the same moment: one order, everybody else is told it is decided."""
        codes = self.approve_everywhere(self.po_gate)
        assert codes == [200] + [409] * (len(self.copies) - 1), codes
        orders = self.db["purchase_orders"].count_documents({"deal_id": self.funded["D"]})
        assert orders == 1, f"{orders} purchase orders: {self.db['approvals'].find_one({'approval_id': self.po_gate}).get('callback_error')}"
        return f"answers {codes}, 1 order"

    def two_signatures(self) -> str:
        """A payment above the four-eyes limit: one person on two copies is one signature; two people pay once."""
        deal = self.seed("DISPUTE", released=[], disputed=True)
        gate = self.gate("REFUND_ESCROW", deal, 25_000, {"escrow_id": deal["ESC"], "reason": "check"})
        a, b = self.copies[0], self.copies[1]
        first = sorted(r["status"] for r in self.together([(a, "http", self.approve(gate)), (b, "http", self.approve(gate))]))
        assert self.calls("refund", ext_ref=deal["ESC_REF"]) == 0, "one person alone moved the money"
        second = [r["status"] for r in self.together([(a, "http", self.approve(gate, "staff2")), (b, "http", self.approve(gate, "staff2"))])]
        assert self.calls("refund", ext_ref=deal["ESC_REF"]) == 1, f"{self.calls('refund', ext_ref=deal['ESC_REF'])} refunds, answers {first} {second}"
        assert self.hold(deal)["refunded_total"] == 25_000
        gate2 = self.db["approvals"].find_one({"approval_id": gate}) or {}
        assert len(gate2.get("approvals") or []) == 2, gate2.get("approvals")
        both = self.seed("DISPUTE", released=[], disputed=True)
        gate = self.gate("REFUND_ESCROW", both, 25_000, {"escrow_id": both["ESC"], "reason": "check"})
        self.together([(a, "http", self.approve(gate)), (b, "http", self.approve(gate, "staff2"))])
        got = self.db["approvals"].find_one({"approval_id": gate}) or {}
        signed = {s.get("by") or s.get("user_id") or str(s) for s in got.get("approvals") or []}
        assert self.calls("refund", ext_ref=both["ESC_REF"]) == (1 if got["status"] == "APPROVED" else 0) and signed, got.get("approvals")
        return f"one person twice {first}: nothing sent; second person: sent once"

    def one_payout_everywhere(self) -> str:
        deal = self.seed("CLEARED", released=["T1", "T2", "T3"])
        gate = self.payout_gate(deal, 18_000)
        codes = self.approve_everywhere(gate)
        sent = self.calls("payout", payee_id=f"SUP-{deal['uid']}")
        assert codes.count(200) == 1 and sent == 1, (codes, sent)
        return f"answers {codes}, sent once"

    def different_payouts_at_once(self) -> str:
        """One payment asked for in four different approvals: together never more than the supplier may have."""
        deal = self.seed("CLEARED", released=["T1", "T2", "T3"])
        gates = [self.payout_gate(deal, 9_000.0 + n) for n in range(len(self.copies))]
        self.together([(c, "http", self.approve(g)) for c, g in zip(self.copies, gates, strict=True)])
        paid = sum(p["amount"] for p in self.db["payouts"].find({"deal_id": deal["D"], "status": {"$in": ["REQUESTED", "PROCESSING", "COMPLETED"]}}))
        sent = sum(p["amount"] for p in self.db["probe_calls"].find({"call": "payout", "payee_id": f"SUP-{deal['uid']}"}))
        assert 0 < sent <= 18_000 and paid == sent, (paid, sent)
        return f"asked {sum(9_000 + n for n in range(len(self.copies))):,}, sent {sent:,.0f} of at most 18,000"

    def stage_against_refund(self) -> str:
        """An escrow stage released on some copies while others refund the buyer: never both for the same money."""
        deal = self.seed("QC_PASSED", released=["T1"])
        gates = []
        for n in range(len(self.copies)):
            if n % 2:
                gates.append(self.gate("REFUND_ESCROW", deal, 17_500, {"escrow_id": deal["ESC"], "reason": "check"}))
            else:
                gates.append(self.gate("RELEASE_ESCROW_TRANCHE", deal, 10_000, {"escrow_id": deal["ESC"], "tranche_id": "T2", "proof_refs": ["QC-1"]}))
        self.together([(c, "http", self.approve(g)) for c, g in zip(self.copies, gates, strict=True)])
        hold = self.hold(deal)
        released, refunded = self.calls("release", ext_ref=deal["ESC_REF"]), self.calls("refund", ext_ref=deal["ESC_REF"])
        assert released <= 1 and refunded <= 1 and released + refunded >= 1, (released, refunded)
        out = sum(float(r["amount"] or 0) for r in self.db["probe_calls"].find({"ext_ref": deal["ESC_REF"], "call": {"$in": ["release", "refund"]}}))
        assert 7_500 + out <= 25_000 and hold["released_total"] + hold["refunded_total"] == 7_500 + out, (hold["released_total"], hold["refunded_total"], out)
        return f"{released} release, {refunded} refund, {7_500 + out:,.0f} of 25,000 left the escrow"

    def audit_log(self) -> str:
        """Every copy writes to the audit log at once: nothing lost, the chain whole. Watchers: one copy only."""
        from restore_check import audit_break
        before = self.db["audit_log"].count_documents({})
        wrote = sum(o.get("written", 0) for o in self.together([(c, "audit", {"times": 25}) for c in self.copies]))
        rows = list(self.db["audit_log"].find({}).sort("seq", 1))
        want = 25 * len(self.copies)
        assert wrote == want and len(rows) - before == want, f"{wrote} reported, {len(rows) - before} stored, {want} asked"
        assert audit_break(rows) is None, f"chain broken at {audit_break(rows)}"
        won = [o["won"] for o in self.together([(c, "lease", {"name": "check"}) for c in self.copies])]
        assert won.count(True) == 1, won
        return f"{want} entries at once, all stored, one watcher"

    def database_away(self) -> str:
        """The database cannot be reached while a payment is approved: refused, nothing sent; afterwards it works."""
        deal = self.seed("CLEARED", released=["T1", "T2", "T3"])
        gate, c = self.payout_gate(deal, 18_000), self.copies[0]
        self.line.cut()
        try:
            away = c.ask("http", **self.approve(gate), settle=False)
        finally:
            self.line.mend()
        assert away.get("status", 500) >= 400, away
        assert self.calls("payout", payee_id=f"SUP-{deal['uid']}") == 0, "paid without a database"
        end, back = time.time() + 60, {}
        while time.time() < end:
            back = c.ask("http", **self.approve(gate))
            if back.get("status") == 200:
                break
            time.sleep(1)
        assert back.get("status") == 200 and self.calls("payout", payee_id=f"SUP-{deal['uid']}") == 1, back
        return f"answered {away.get('status')} without it, paid once after"

    def many_deals(self) -> str:
        for status in ("MATCHING", "ESCROW_FUNDED", "CLEARED"):
            multiply(self.db, self.seed(status), self.deals // 3)
        told, slow = [], []
        for path in LISTS:
            outs = self.together([(c, "many", {"path": path, "times": 3, "width": 1}) for c in self.copies])
            assert all(o.get("statuses") == [200] for o in outs), (path, outs)
            ms = [m for o in outs for m in o["ms"]]
            told.append(f"{path.split('?')[0]} {statistics.median(ms):.0f} ms (slowest {max(ms)})")
            if max(ms) > LIST_LIMIT_MS:
                slow.append(path)
        assert not slow, f"over {LIST_LIMIT_MS} ms: {slow} · {told}"
        return f"{self.db['deals'].count_documents({})} deals · " + " · ".join(told)

    def copy_dies(self) -> str:
        """A copy is gone (a) as an approved payment starts, (b) after the provider took it: another one finds it, a person decides, never paid twice."""
        start, sent = (self.seed("CLEARED", released=["T1", "T2", "T3"]) for _ in range(2))
        gates = {"start": self.payout_gate(start, 18_000), "provider": self.payout_gate(sent, 18_000)}
        for where, gate in gates.items():
            gone = self.copies.pop()
            out = gone.ask("die", where=where, approval_id=gate)
            assert out.get("gone"), out
        other = self.copies[0]
        told = other.ask("recover", minutes_later=20)
        states = {w: (self.db["approvals"].find_one({"approval_id": g}) or {}).get("callback_state") for w, g in gates.items()}
        assert states == {"start": "LOST", "provider": "LOST"}, (states, told)
        for deal in (start, sent):
            assert self.db["exceptions"].count_documents({"deal_id": deal["D"]}) >= 1, "nobody was told"
        again = {w: other.ask("http", method="POST", path=f"/hitl-approval/approvals/{g}/retry", body={}) for w, g in gates.items()}
        n = [self.calls("payout", payee_id=f"SUP-{d['uid']}") for d in (start, sent)]
        assert n == [1, 1], (n, again)
        return "found by another copy, told to a person; run again: each paid once"

    def restore(self) -> str:
        """Dump, lose everything, restore: the same records, money and audit chain, and the app reads them."""
        import bson
        from restore_check import judge, picture
        before = picture(self.db)
        with tempfile.TemporaryDirectory() as folder:
            for name in before["counts"]:
                (Path(folder) / name).write_bytes(b"".join(bson.encode(d) for d in self.db[name].find({})))
            indexes = {n: self.db[n].index_information() for n in before["counts"]}
            self.db.client.drop_database(self.db.name)
            empty_now = picture(self.db)
            assert judge(empty_now, before), "the check did not notice an empty database"
            for name in before["counts"]:
                rows = bson.decode_all((Path(folder) / name).read_bytes())
                if rows:
                    self.db[name].insert_many(rows)
                for key, spec in indexes[name].items():
                    if key != "_id_":
                        self.db[name].create_index(spec["key"], name=key, **{k: v for k, v in spec.items() if k in ("unique", "sparse", "expireAfterSeconds", "partialFilterExpression")})
        after = picture(self.db)
        assert not judge(after, before) and after == before, judge(after, before)
        out = self.copies[0].ask("http", path="/escrow-guard/ledgers")
        assert out["status"] == 200 and len(out["body"]) == before["counts"]["escrow_holds"], out["status"]
        return f"{sum(after['counts'].values())} records, {after['audit_entries']} audit entries, books equal"

    def all(self) -> list[tuple[str, Callable[[], str]]]:
        return [("one payment reported many times", self.funding_reported_many_times), ("one approval pressed everywhere", self.one_approval_pressed_everywhere),
                ("two signatures", self.two_signatures), ("one payout approved everywhere", self.one_payout_everywhere),
                ("different payouts at once", self.different_payouts_at_once), ("escrow stage against refund", self.stage_against_refund),
                ("audit log and watchers", self.audit_log), ("database away", self.database_away), ("many deals", self.many_deals),
                ("a copy dies", self.copy_dies), ("restore from a dump", self.restore)]


def run_all(checks: list[tuple[str, Callable[[], str]]], say: Callable[[str], None] = print) -> int:
    """Every check runs, also after a failed one. The number that failed."""
    bad = 0
    for name, check in checks:
        began = time.time()
        try:
            text = f"ok      {name}: {check()}"
        except Exception as exc:  # noqa: BLE001 — a crash of the check is a failed check
            bad += 1
            text = f"FAILED  {name}: {type(exc).__name__ if not isinstance(exc, AssertionError) else ''} {exc}"[:1500]
        say(f"{text}  [{time.time() - began:.0f} s]")
    return bad


def main() -> int:
    import pymongo

    from services.automation.safety import AUTOMATION_DB, worker_env
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("server", help="mongodb:// address of a throw-away server on this computer")
    parser.add_argument("--copies", type=int, default=4, choices=range(4, 9))
    parser.add_argument("--deals", type=int, default=300)
    args = parser.parse_args()
    assert_local(args.server)
    empty(args.server)
    line = Line(args.server)
    env = {**worker_env(use_mongo=True), "MONGO_URI": line.uri, "LLM_GATEWAY_URL": "", "ESCROW_SANDBOX_PROVIDERS": "",
           "FOUR_EYES_THRESHOLD_USD": str(FOUR_EYES_USD)}
    copies = [Copy(n, env) for n in range(args.copies)]
    client: Any = pymongo.MongoClient(args.server)
    try:
        for copy in copies:
            copy.ready()
        bad = run_all(Checks(list(copies), client[AUTOMATION_DB], line, args.deals).all())
    finally:
        for copy in copies:
            copy.stop()
    print("every check holds" if not bad else f"{bad} checks failed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
