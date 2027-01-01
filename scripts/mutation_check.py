"""Do the tests of the money modules catch a mistake? (TRACKER C34)

  python -X utf8 scripts/mutation_check.py [--per-module 12] [--workers 4] [--only chargebacks] [--seed 1]

For each money module a few small mistakes are made one at a time (``<`` for ``<=``, ``+`` for ``-``, ``and`` for
``or``, ``True`` for ``False``, a number off by one) and the module's own tests are run against it. A mistake no test
notices is printed with its line: that line needs a test. Left out is what changes no
decision: log lines, tables of estimates, the number of decimals, the length of an id or a text, a waiting time, and the
0 in ``x or 0`` (None and 0 mean the same there). No file is changed: the mistake is put in while Python loads
the module, in a process of its own.

Exit 0 when at least ``FLOOR`` per cent were caught, 1 otherwise, 2 when the tests fail without any mistake.
"""
from __future__ import annotations

import argparse
import ast
import importlib.abc
import importlib.machinery
import os
import random
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FLOOR = 80.0
TIMEOUT = 300

MODULES: dict[str, list[str]] = {
    "agents/negotiation_agent/pricing.py": ["test_money_exact.py", "test_negotiation_drafting.py", "test_money_properties.py"],
    "services/escrow_guard/service.py": ["test_escrow_money_chain.py", "test_money_faults.py", "test_coverage_escrow_service.py", "test_escrow_guard.py",
                                         "test_supplier_retention.py", "test_rest_routes_escrow.py", "test_escrow_providers.py", "test_escrow_exact.py"],
    "services/escrow_guard/journal.py": ["test_money_exact.py", "test_coverage_money_fx_journal.py", "test_fx_book.py", "test_journal_export.py", "test_batch_c.py"],
    "services/escrow_guard/money_back.py": ["test_money_back.py", "test_order_lines.py"],
    "services/escrow_guard/failed_goods.py": ["test_failed_goods.py"],
    "shared/orchestration/trade_costs.py": ["test_money_exact.py", "test_trade_costs.py", "test_coverage_money_costs.py", "test_packing.py"],
    "shared/orchestration/chargebacks.py": ["test_money_exact.py", "test_coverage_money_small.py", "test_inspection_costs.py", "test_money_back.py"],
    "shared/orchestration/order_lines.py": ["test_money_exact.py", "test_order_lines.py"],
    "shared/orchestration/escrow_interest.py": ["test_money_exact.py", "test_escrow_interest.py", "test_coverage_money_small.py"],
    "shared/fx_rates.py": ["test_money_exact.py", "test_fx_rates.py", "test_coverage_money_fx_journal.py", "test_coverage_money_small.py"],
    "shared/currency.py": ["test_money_exact.py", "test_supplier_address_currency.py", "test_fx_rates.py", "test_coverage_money_small.py"],
    "shared/price_reader.py": ["test_money_exact.py", "test_price_reader.py"],
}
"""Module → the tests written for it."""

_COMPARE = {ast.Lt: ast.LtE, ast.LtE: ast.Lt, ast.Gt: ast.GtE, ast.GtE: ast.Gt, ast.Eq: ast.NotEq, ast.NotEq: ast.Eq,
            ast.Is: ast.IsNot, ast.IsNot: ast.Is, ast.In: ast.NotIn, ast.NotIn: ast.In}
_ARITHMETIC = {ast.Add: ast.Sub, ast.Sub: ast.Add, ast.Mult: ast.Div, ast.Div: ast.Mult}


class Mutator(ast.NodeTransformer):
    """Counts the places a mistake can be made; makes the ``target``-th one (None: only counts)."""

    def __init__(self, target: int | None = None) -> None:
        self.target, self.seen, self.made = target, 0, ""
        self.lines: list[int] = []

    def _hit(self, node: ast.AST, what: str) -> bool:
        self.lines.append(node.lineno)  # type: ignore[attr-defined]
        self.seen += 1
        if self.seen - 1 == self.target:
            self.made = f"line {node.lineno}: {what}"  # type: ignore[attr-defined]
            return True
        return False

    def visit_Compare(self, node: ast.Compare) -> ast.AST:
        self.generic_visit(node)
        new = _COMPARE.get(type(node.ops[0]))
        if new and self._hit(node, f"{type(node.ops[0]).__name__} became {new.__name__}"):
            node.ops[0] = new()
        return node

    def visit_BinOp(self, node: ast.BinOp) -> ast.AST:
        self.generic_visit(node)
        text = any(isinstance(n, (ast.JoinedStr, ast.List)) or (isinstance(n, ast.Constant) and isinstance(n.value, str))
                   for n in (node.left, node.right))
        new = _ARITHMETIC.get(type(node.op))
        if new and not text and self._hit(node, f"{type(node.op).__name__} became {new.__name__}"):
            node.op = new()
        return node

    def visit_BoolOp(self, node: ast.BoolOp) -> ast.AST:
        last = node.values[-1]
        keep = isinstance(node.op, ast.Or) and isinstance(last, ast.Constant) and not last.value
        node.values = [v if keep and v is last else self.visit(v) for v in node.values]
        if keep:
            return node
        new = ast.Or if isinstance(node.op, ast.And) else ast.And
        if self._hit(node, f"{type(node.op).__name__} became {new.__name__}"):
            node.op = new()
        return node

    def visit_Constant(self, node: ast.Constant) -> ast.AST:
        if isinstance(node.value, bool):
            if self._hit(node, f"{node.value} became {not node.value}"):
                return ast.copy_location(ast.Constant(not node.value), node)
        elif isinstance(node.value, (int, float)) and self._hit(node, f"{node.value} became {node.value + 1}"):
            return ast.copy_location(ast.Constant(node.value + 1), node)
        return node

    def visit_Call(self, node: ast.Call) -> ast.AST:
        name = getattr(node.func, "id", "") or getattr(node.func, "attr", "")
        if getattr(getattr(node.func, "value", None), "id", "") == "logger" or name == "sleep":
            return node
        if name == "round":       # not the number of decimals
            node.args[0] = self.visit(node.args[0])
            return node
        if name == "Field":       # the limits of a form, not of a calculation
            node.keywords = [k if k.arg and "length" in k.arg else self.visit(k) for k in node.keywords]
            return node
        return self.generic_visit(node)

    def visit_Slice(self, node: ast.Slice) -> ast.AST:
        return node

    def visit_Module(self, node: ast.Module) -> ast.AST:
        node.body = [n if isinstance(n, (ast.Assign, ast.AnnAssign)) and isinstance(n.value, (ast.Dict, ast.Tuple)) else self.visit(n)
                     for n in node.body]
        return node

    def visit_AnnAssign(self, node: ast.AnnAssign) -> ast.AST:
        if node.value is not None:
            node.value = self.visit(node.value)
        return node


def count(source: str) -> Mutator:
    m = Mutator()
    m.visit(ast.parse(source))
    return m


class _Loader(importlib.machinery.SourceFileLoader):
    def source_to_code(self, data, path, *, _optimization=-1):  # type: ignore[no-untyped-def,override]
        tree = Mutator(int(os.environ["MUTATE_N"])).visit(ast.parse(bytes(data)))
        return compile(ast.fix_missing_locations(tree), path, "exec", dont_inherit=True, optimize=_optimization)

    def get_code(self, fullname):  # type: ignore[no-untyped-def,override]
        path = self.get_filename(fullname)   # never from, or into, the .pyc cache
        return self.source_to_code(self.get_data(path), path)


class _Finder(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):  # type: ignore[no-untyped-def,override]
        if name != os.environ["MUTATE_MODULE"]:
            return None
        where = str(ROOT / (name.replace(".", "/") + ".py"))
        return importlib.machinery.ModuleSpec(name, _Loader(name, where), origin=where)


def _run(module: str, n: int | None) -> bool:
    """True when the tests pass."""
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    args = ["-q", "-x", "-p", "no:cacheprovider", *[f"tests/{t}" for t in MODULES[module]]]
    if n is not None:
        env.update(MUTATE_MODULE=module[:-3].replace("/", "."), MUTATE_N=str(n), PYTHONPATH=str(ROOT / "scripts"))
        args = ["-p", "mutation_check", *args]
    try:
        done = subprocess.run([sys.executable, "-X", "utf8", "-m", "pytest", *args], cwd=ROOT, env=env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        return False   # an endless loop is noticed too
    return done.returncode == 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--per-module", type=int, default=12)
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--only", default="")
    p.add_argument("--seed", type=int, default=1)
    a = p.parse_args(argv)
    chosen = [m for m in MODULES if a.only in m]
    with ThreadPoolExecutor(a.workers) as pool:
        broken = [m for m, ok in zip(chosen, pool.map(lambda m: _run(m, None), chosen), strict=True) if not ok]
        if broken:
            print("the tests fail before any mistake is made: " + ", ".join(broken))
            return 2
        jobs = []
        for m in chosen:
            found = count((ROOT / m).read_text(encoding="utf-8"))
            picks = random.Random(f"{a.seed}{m}").sample(range(found.seen), min(a.per_module, found.seen))
            jobs += [(m, n) for n in sorted(picks)]
        missed = [j for j, survived in zip(jobs, pool.map(lambda j: _run(*j), jobs), strict=True) if survived]
    for m, n in missed:
        made = Mutator(n)
        made.visit(ast.parse((ROOT / m).read_text(encoding="utf-8")))
        print(f"NOT NOTICED {m} {made.made}")
    share = 100.0 * (len(jobs) - len(missed)) / len(jobs) if jobs else 100.0
    print(f"{len(jobs) - len(missed)} of {len(jobs)} mistakes caught ({share:.0f} %, floor {FLOOR:.0f} %)")
    return 0 if share >= FLOOR else 1


if os.environ.get("MUTATE_MODULE"):   # loaded by pytest as a plugin
    sys.meta_path.insert(0, _Finder())

if __name__ == "__main__":
    sys.exit(main())
