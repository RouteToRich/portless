"""Is a restored database complete? Run after every restore, and in the quarterly restore drill.

    python -X utf8 scripts/restore_check.py <address of the restored database> [--against <address of the live one>] [--db portless]

Reads only. It counts every collection, follows the audit log's chain from the first entry to the last, and
adds up the money: what buyers paid in, what escrow released, what suppliers got. With ``--against`` it names
every collection that has fewer records than the live one. Addresses are read from the environment when given
as a name: ``env:MONGO_URI`` (so a password never stands in the command line). Exit 1 when something is wrong.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

GENESIS = "0" * 64


def _digest(prev: str, entry: dict[str, Any]) -> str:
    """The same sum as shared/audit_log.py, repeated here so the check does not trust the app's own code."""
    body = {k: entry[k] for k in ("seq", "at", "action", "actor", "subject", "detail")}
    return hashlib.sha256((prev + json.dumps(body, sort_keys=True, separators=(",", ":"), default=str)).encode()).hexdigest()


def audit_break(rows: list[dict[str, Any]]) -> int | None:
    """The number of the first audit entry that does not follow from the one before it."""
    prev = GENESIS
    for n, row in enumerate(rows, 1):
        if row.get("seq") != n or row.get("prev_hash") != prev or row.get("hash") != _digest(prev, row):
            return int(row.get("seq") or n)
        prev = row["hash"]
    return None


def money(db: Any) -> dict[str, float]:
    out = {"paid_in": 0.0, "released": 0.0, "to_suppliers": 0.0}
    for h in db["escrow_holds"].find({}, {"funded_amount": 1, "released_total": 1}):
        out["paid_in"] += float(h.get("funded_amount") or 0)
        out["released"] += float(h.get("released_total") or 0)
    for p in db["payouts"].find({"status": "COMPLETED"}, {"amount": 1}):
        out["to_suppliers"] += float(p.get("amount") or 0)
    return {k: round(v, 2) for k, v in out.items()}


def picture(db: Any) -> dict[str, Any]:
    names = sorted(n for n in db.list_collection_names() if not n.startswith("system."))
    audit = list(db["audit_log"].find({}).sort("seq", 1))
    return {"counts": {n: db[n].count_documents({}) for n in names}, "money": money(db),
            "audit_entries": len(audit), "audit_break": audit_break(audit)}


def judge(restored: dict[str, Any], live: dict[str, Any] | None = None) -> list[str]:
    """Pure: what is wrong, in words."""
    wrong = []
    if not restored["counts"].get("deals"):
        wrong.append("there is no deal in it: is this the right database?")
    if restored["audit_break"] is not None:
        wrong.append(f"the audit log is broken at entry {restored['audit_break']}")
    if restored["money"]["to_suppliers"] > restored["money"]["released"] + 0.01:
        wrong.append("suppliers got more than escrow released: payments are newer than the escrow records")
    if live:
        for name, n in live["counts"].items():
            got = restored["counts"].get(name, 0)
            if got < n:
                wrong.append(f"{name}: {got} of {n} records")
    return wrong


def _address(text: str) -> str:
    return os.environ.get(text[4:], "") if text.startswith("env:") else text


def main() -> int:
    import pymongo
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("restored")
    parser.add_argument("--against", default="")
    parser.add_argument("--db", default="portless")
    args = parser.parse_args()

    def look(address: str) -> dict[str, Any]:
        client: Any = pymongo.MongoClient(_address(address), serverSelectionTimeoutMS=15_000)
        try:
            return picture(client[args.db])
        finally:
            client.close()
    found = look(args.restored)
    wrong = judge(found, look(args.against) if args.against else None)
    print(f"{sum(found['counts'].values())} records in {len(found['counts'])} collections · audit log {found['audit_entries']} entries")
    print(" · ".join(f"{k.replace('_', ' ')} {v:,.2f}" for k, v in found["money"].items()))
    print("\n".join(f"WRONG {w}" for w in wrong) or "complete")
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
