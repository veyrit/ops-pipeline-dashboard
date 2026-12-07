"""Prove each deliberate defect causes its specified test assertion to fail."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class Mutation:
    label: str
    file: str
    before: str
    after: str
    test: str
    witness: str


def pipeline(label, before, after, test, witness):
    return Mutation(label, "ops_pipeline/core.py", before, after,
                    "test_pipeline.PipelineTest." + test, witness)


MUTATIONS = [
    pipeline("unweighted revenue", "gross += quantity * observed", "gross += observed",
             "test_gross_and_units", "WEIGHTED_GROSS"),
    pipeline("binary float cents", "gross += quantity * observed",
             "gross += int(float(quantity * observed))",
             "test_large_integer_money_is_exact", "EXACT_CENTS"),
    pipeline("drop unpriced orders", "LEFT JOIN prices", "INNER JOIN prices",
             "test_missing_price_is_unknown", "MISSING_PRICE_PRESERVED"),
    pipeline("ignore one-cent discrepancy", "if expected != observed:",
             "if expected is None or abs(expected - observed) > 1:",
             "test_one_cent_mismatch_and_zero_price", "ONE_CENT_MISMATCH"),
    pipeline("add replayed order quantity twice", "elif existing != values:",
             "elif existing == values and len(values) == 3:\n"
             "            conn.execute('UPDATE orders SET quantity=quantity+? WHERE order_id=?', (values[1], key))\n"
             "        elif existing != values:",
             "test_reordered_and_duplicate_facts", "UNIQUE_REPLAY"),
    pipeline("remove read scope", "conn.set_authorizer(_read_action)", "conn.set_authorizer(None)",
             "test_reader_enforces_scope_and_write_isolation", "READ_SCOPE"),
    pipeline("accept changed persisted order", "elif existing != values:", "elif False:",
             "test_existing_order_conflict_rolls_back_earlier_price", "ORDER_CONFLICT"),
    pipeline("autocommit partial batch", 'conn.execute("BEGIN IMMEDIATE")',
             'conn.execute("SELECT 1")',
             "test_existing_order_conflict_rolls_back_earlier_price", "ATOMIC_ROLLBACK"),
    pipeline("first incoming duplicate wins", "if unique.setdefault(key, values) != values:",
             "if unique.setdefault(key, values) is None:",
             "test_duplicate_order_conflict_inside_single_feed", "CONFLICTING_DUPLICATE"),
    pipeline("coerce boolean to cents", "type(value) is not int", "not isinstance(value, int)",
             "test_boolean_price_rejected", "BOOL_IS_NOT_CENTS"),
    Mutation("misstated dashboard KPI", "ops_pipeline/dashboard.py",
             "str(kpis[key])", "str(kpis[key] + 1)",
             "test_dashboard.DashboardTest.test_snapshot_content", "DOM_KPI"),
]

# Separate interpreter per control and fault. Disable bytecode reads from previous
# runs by never copying caches and disable writes with -B. Load only this copy.
PROBE = """\
import json, sys, unittest
from pathlib import Path
base = Path.cwd()
sys.path[:0] = [str(base), str(base / "tests")]

class Result(unittest.TestResult):
    def __init__(self):
        super().__init__()
        self.assertions = []

    def addFailure(self, test, error):
        if error[0] is AssertionError:
            self.assertions.append([test.id(), str(error[1])])
        super().addFailure(test, error)

result = Result()
unittest.defaultTestLoader.loadTestsFromName(sys.argv[1]).run(result)
print(json.dumps(dict(count=result.testsRun, ok=result.wasSuccessful(),
                      skipped=len(result.skipped), unexpected=len(result.unexpectedSuccesses),
                      expected_failures=len(result.expectedFailures),
                      errors=[msg for test, msg in result.errors],
                      failures=len(result.failures), assertions=result.assertions)))
"""


def probe(tree, mutation, *, fault=False):
    run = subprocess.run([sys.executable, "-IB", "-c", PROBE, mutation.test],
                         cwd=tree, capture_output=True, text=True, timeout=60, check=True)
    evidence = json.loads(run.stdout)
    common = (evidence["count"] == 1 and not evidence["errors"] and
              not evidence["expected_failures"] and not evidence["unexpected"] and not evidence["skipped"])
    if fault:
        assertions = evidence["assertions"]
        valid = (not evidence["ok"] and evidence["failures"] == 1 and len(assertions) == 1
                 and assertions[0][0] == mutation.test and mutation.witness in assertions[0][1])
    else:
        valid = evidence["ok"] and evidence["failures"] == 0
    if not (common and valid):
        mode = "fault" if fault else "control"
        raise RuntimeError(f"{mutation.label} {mode} failed verification: {evidence!r}")


def main():
    for mutation in MUTATIONS:
        with tempfile.TemporaryDirectory(prefix="ops-mutation-") as tmp:
            copy = Path(tmp)
            for directory in ("ops_pipeline", "fixtures", "tests"):
                shutil.copytree(ROOT / directory, copy / directory,
                                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            source = copy / mutation.file
            original = source.read_bytes()
            old, new = mutation.before.encode(), mutation.after.encode()
            if original.count(old) != 1 or old == new:
                raise RuntimeError(f"{mutation.label}: expected exactly one distinct source mutation")
            probe(copy, mutation)
            source.write_bytes(original.replace(old, new))
            probe(copy, mutation, fault=True)
            source.write_bytes(original)
            probe(copy, mutation)
            print(f"KILLED  {mutation.label} ({mutation.witness})", flush=True)
    print(f"PASS — {len(MUTATIONS)} isolated mutations killed with clean and restored controls")


if __name__ == "__main__":
    main()
