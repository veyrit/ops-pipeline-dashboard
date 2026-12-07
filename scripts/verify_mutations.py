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


def inventory(label, before, after, test, witness):
    return Mutation(label, "ops_pipeline/core.py", before, after,
                    "test_inventory.InventoryTest." + test, witness)


def returns(label, before, after, test, witness):
    return Mutation(label, "ops_pipeline/core.py", before, after, "test_returns.ReturnsTest." + test, witness)


def batch(label, file, before, after, test, witness):
    return Mutation(label, "ops_pipeline/" + file + ".py", before, after, "test_batch.BatchTest." + test, witness)


def explorer(label, before, after, test, witness):
    return Mutation(label, "ops_pipeline/dashboard.py", before, after, "test_explorer.ExplorerTest." + test, witness)


def bench(label, source, before, after, test, witness):
    return Mutation(label, "scripts/" + source + ".py", before, after, "test_benchmark.BenchmarkTest." + test, witness)


def malformed(label, before, after, witness):
    return Mutation(label, "ops_pipeline/core.py", before, after,
                    "test_feed_failures.FeedFailureTest.test_correctly_hashed_bad_records_on_first_creation", witness)


def candidate(label, file, before, after, test, witness):
    return Mutation(label, "scripts/" + file + ".py", before, after, "test_release_candidate." + test, witness)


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
    inventory("oldest stock snapshot wins", "newer.as_of > i.as_of", "newer.as_of < i.as_of",
              "test_out_of_order_snapshots_across_batches", "LATEST_DATE"),
    inventory("flag threshold equality as low", "elif on_hand < reorder_point:", "elif on_hand <= reorder_point:",
              "test_threshold_equality_and_zero_precedence", "STOCK_BOUNDARY"),
    inventory("lose zero stock priority", "if on_hand == 0:", "if on_hand < 0:",
              "test_threshold_equality_and_zero_precedence", "STOCK_BOUNDARY"),
    inventory("repeat missing alert for each order", "SELECT DISTINCT o.sku, NULL, NULL, NULL",
              "SELECT o.sku, NULL, NULL, NULL", "test_price_only_skus_and_duplicate_order_skus", "SKU_UNIVERSE"),
    inventory("accept change to stored inventory", "elif existing != values:",
              "elif not isinstance(key, tuple) and existing != values:",
              "test_conflicting_existing_inventory_rolls_back_all_feeds", "IMMUTABLE_SNAPSHOT"),
    inventory("retain partially applied inventory batch", "_merge(conn, inventory_rows,",
              "conn.commit()\n            _merge(conn, inventory_rows,", "test_conflicting_existing_inventory_rolls_back_all_feeds",
              "ATOMIC_THREE_FEEDS"),
    inventory("retain failed schema migration", 'conn.execute(f"PRAGMA user_version={target}")',
              'conn.execute(f"PRAGMA user_version={target}")\n            conn.commit()', "test_failed_migration_rolls_back_ddl_and_facts", "V1_MIGRATION_ATOMIC"),
    inventory("coerce absent stock to zero", "SELECT DISTINCT o.sku, NULL, NULL, NULL",
              "SELECT DISTINCT o.sku, NULL, 0, 0", "test_missing_stock_is_unknown", "MISSING_EVIDENCE"),
    inventory("use binary float for stock totals", "units += on_hand", "units += int(float(on_hand))",
              "test_stock_sum_is_exact_beyond_sqlite_integer", "STOCK_TOTAL"),
    inventory("trust an earlier header observation for unchanged metadata", "def _identify(path):",
              "def _identify(path):\n"
              "    s = path.stat()\n"
              "    return _previous_header(path, s.st_dev, s.st_ino, s.st_size, s.st_ctime_ns)\n\n"
              "from functools import lru_cache\n"
              "@lru_cache(maxsize=32)\n"
              "def _previous_header(path, *identity):",
              "test_read_rechecks_unchanged_file_identity", "FRESH_HEADER_REQUIRED"),
    inventory("ignore a lone WAL sidecar", 'if suffix in ("-wal", "-shm"):',
              'if suffix == "-shm":', "test_orphan_wal_blocks_open", "SIDECAR_BEFORE_SQLITE"),
    inventory("ignore a lone SHM sidecar", 'if suffix in ("-wal", "-shm"):',
              'if suffix == "-wal":', "test_orphan_shm_blocks_open", "SIDECAR_BEFORE_SQLITE"),
    Mutation("show zero on hand as unknown", "ops_pipeline/dashboard.py",
             'shown = "Unavailable" if value is None else html.escape(str(value))',
             'shown = "Unavailable" if not value else html.escape(str(value))',
             "test_stock_dashboard.StockDashboardTest.test_inventory_snapshot", "INVENTORY_DOM_EVIDENCE"),
    returns("discard unlinked return events", "LEFT JOIN orders AS o ON o.order_id = r.order_id",
            "INNER JOIN orders AS o ON o.order_id = r.order_id",
            "test_missing_order_can_arrive_later", "ORPHAN_GROUP"),
    returns("test each group by largest event", "returned = sum(row[3] for row in events)",
            "returned = max(row[3] for row in events)", "test_excess_revokes_prior_recognition", "GROUP_ALL_OR_NONE"),
    returns("flag exact full return as excessive", "elif returned > ordered:", "elif returned >= ordered:",
            "test_group_inclusive_order_quantity_and_observed_price", "MATCHED_GROUP"),
    returns("recognize a partial credit on excess", "elif returned > ordered:",
            "elif returned > ordered:\n            recognized_units += ordered\n            recognized_cents += ordered * observed",
            "test_excess_revokes_prior_recognition", "GROUP_ALL_OR_NONE"),
    returns("credit catalog price instead of observed price",
            "SELECT r.order_id, o.quantity, o.unit_cents, r.quantity\n"
            "        FROM returns AS r LEFT JOIN orders AS o ON o.order_id = r.order_id",
            "SELECT r.order_id, o.quantity, p.unit_cents, r.quantity\n"
            "        FROM returns AS r LEFT JOIN orders AS o ON o.order_id = r.order_id\n"
            "        LEFT JOIN prices AS p ON o.sku = p.sku",
            "test_group_inclusive_order_quantity_and_observed_price", "MATCHED_GROUP"),
    returns("round large return values through float", "recognized_cents += returned * observed",
            "recognized_cents += int(float(returned * observed))",
            "test_large_values_and_zero_price", "RETURN_EXACT"),
    returns("add recognized cents to net sales", '"net_cents": gross - recognized_cents',
            '"net_cents": gross + recognized_cents', "test_cli_replay_and_exact_fixture", "RETURN_ORACLE"),
    returns("silently accept changed return IDs", "elif existing != values:",
            'elif existing != values and "FROM returns " not in select:',
            "test_existing_return_conflict_rolls_back_four_feeds", "RETURN_IMMUTABLE"),
    returns("commit the other feeds before returns", "_merge(conn, return_rows,",
            "conn.commit()\n            _merge(conn, return_rows,",
            "test_existing_return_conflict_rolls_back_four_feeds", "FOUR_FEED_ROLLBACK"),
    returns("persist returns schema before validating facts", "conn.execute(RETURNS_DDL)",
            "conn.execute(RETURNS_DDL)\n            conn.commit()",
            "test_conflict_rolls_back_v2_upgrade", "RETURN_DDL_ROLLBACK"),
    Mutation("hide a return exception in the rendered table", "ops_pipeline/dashboard.py",
             'alert_rows(returns["alerts"], fields, "No return exceptions.")',
             'alert_rows(returns["alerts"][:1], fields, "No return exceptions.")',
             "test_returns_dashboard.ReturnsDashboardTest.test_returns_snapshot", "RETURN_DOM_EVIDENCE"),
    batch("skip verifying captured bytes", "runner", "if hashlib.sha256(data).hexdigest() != hashes[name]:",
          "if False:", "test_hash_mismatch_never_enters_writer", "MANIFEST_DIGEST"),
    batch("accept an over-limit manifest", "runner", "if len(data) > limit:", "if len(data) > limit + 1:",
          "test_exact_manifest_limit_with_valid_json", "MANIFEST_BYTE_LIMIT"),
    batch("reuse previous tick receipt", "runner", "receipt = run_batch(db, batch_dir)",
          "receipt = run_batch(db, batch_dir) if tick == 1 else receipt",
          "test_schedule_reads_every_tick_and_waits_only_between", "FRESH_TICK"),
    batch("wait after final tick", "runner", "if tick < ticks:", "if tick <= ticks:",
          "test_schedule_one_tick_and_cli_limits", "WAIT_BETWEEN"),
    batch("exit successfully on final scheduling error", "runner", 'return int(event["status"] == "error")',
          "return 0", "test_schedule_final_failure_retains_successful_receipt", "SCHEDULE_FINAL_ERROR"),
    batch("accept a batch ID with different byte hashes", "core", 'if prior["sha256"] != digests:',
          'if False:', "test_same_parsed_rows_with_changed_source_bytes_conflict", "RAW_ID_CONFLICT"),
    batch("recompute original receipt from current counts", "core", "return prior",
          'prior["warehouse_counts"]["orders"] = conn.execute("SELECT count(*) FROM orders").fetchone()[0]\n'
          "                    return prior", "test_original_receipt_after_unrelated_new_batch", "ORIGINAL_RECEIPT"),
    batch("commit before storing the ledger entry", "core",
          'conn.execute("INSERT INTO batches (batch_id, receipt) VALUES (?, ?)", (batch_id, encoded))',
          'conn.commit()\n        conn.execute("INSERT INTO batches (batch_id, receipt) VALUES (?, ?)", (batch_id, encoded))',
          "test_receipt_insert_failure_rolls_back_schema_and_rows", "LEDGER_ATOMIC"),
    batch("allow receipt queries to inspect order facts", "core",
          'partial(_read_action, allowed=("batches",))', 'partial(_read_action, allowed=("batches", "orders"))',
          "test_receipt_and_report_readers_have_distinct_query_scopes", "LEDGER_ISOLATION"),
    explorer("overstate per-code radio counts", "options.append((code, label, count))",
             "options.append((code, label, count + 1))", "test_nonuniform_counts_reflect_rows", "FACET_COUNTS"),
    explorer("default to only price mismatches", 'if value == "all" else ""', 'if value == "PRICE_MISMATCH" else ""',
             "test_native_filter_group_and_independent_counts", "DEFAULT_ALL"),
    explorer("leave filtering disconnected from the checked control", "#filter-{code}:checked", "#filter-{code}:disabled",
             "test_rendered_selector_wiring_all_and_each_code", "FILTER_SELECTOR"),
    explorer("hide even the selected type of alert", '[data-alert-code]:not([data-alert-code="{code}"])',
             '[data-alert-code]:not([data-alert-code="unknown"])',
             "test_rendered_selector_wiring_all_and_each_code", "FILTER_ROWS"),
    explorer("leave unrelated source tables visible", '[data-evidence-source]:not([data-evidence-source="{source}"])',
             '[data-evidence-source="not-a-source"]',
             "test_rendered_selector_wiring_all_and_each_code", "FILTER_TABLES"),
    explorer("hide the selected zero-count explanation", '[data-empty-for="{code}"]{{display:block}}',
             '[data-empty-for="{code}"]{{display:none}}', "test_zero_filter_shows_only_its_explanation", "FILTER_EMPTY"),
    explorer("add prices when computing the discrepancy", "abs(observed - expected)", "abs(observed + expected)",
             "test_rows_link_to_native_record_specific_details", "DRILL_EVIDENCE"),
    explorer("remove source context from duplicate record disclosure names", 'aria-label="{summary} — {ALERT_LABELS[code]}"',
             'aria-label="{summary}"', "test_rows_link_to_native_record_specific_details", "DISCLOSURE_NAME"),
    malformed("allow repeated required headers", "if len(header) != len(fields) or set(header) != set(fields):",
              "if set(header) != set(fields):", "EXTRA_HEADER_ALIAS"),
    malformed("silently keep last duplicate JSON member", "json.loads(_text(raw), object_pairs_hook=_object)",
              "json.loads(_text(raw))", "DUPLICATE_PRICE_MEMBER"),
    malformed("ignore bad UTF-8 in a hash-matched feed", 'return data.decode("utf-8-sig")',
              'return data.decode("utf-8-sig", errors="ignore")', "HASHED_UTF8"),
    malformed("accept incomplete CSV quotes", 'io.StringIO(_text(raw), newline=""), strict=True',
              'io.StringIO(_text(raw), newline=""), strict=False', "TRUNCATED_CSV"),
    bench("skip the second exceptional synthetic block", "workload", "is_exception = index % 10 == 0",
          "is_exception = index % 11 == 0", "test_source_bytes_and_record_counts_at_second_special_block", "WORKLOAD_COUNTS"),
    bench("omit the exceptional one-cent sale mismatch", "workload", "200 + index + int(is_exception)",
          "200 + index", "test_source_bytes_and_record_counts_at_second_special_block", "SPECIAL_BLOCK"),
    bench("accept matching CLI and JSON file with wrong financial values", "benchmark",
          'data["report.json"] == report_bytes == canonical(expected)', 'data["report.json"] == report_bytes',
          "test_benchmark_rejects_coherent_wrong_json", "CHECK_REPORT_VALUES"),
    bench("accept chart widths unrelated to counts", "benchmark", "actual_width == expected_width",
          "actual_width is not None", "test_benchmark_rejects_chart_geometry_changed_in_both_copies", "VERIFY_SCALED_WIDTH"),
    bench("skip matching human-visible cards and cells", "benchmark", "    verify_page(page, expected, counts)\n",
          "    pass\n", "test_benchmark_rejects_wrong_visible_card_or_exception", "CHECK_DASHBOARD_VALUES"),
    bench("compare no deterministic output across repetitions", "benchmark", "result is None or result == current",
          "True", "test_measured_medians_and_between_trial_drift", "IDENTICAL_TRIAL_OUTPUT"),
    bench("publish the minimum sample as median", "benchmark", "statistics.median(row[phase] for row in times)",
          "min(row[phase] for row in times)", "test_measured_medians_and_between_trial_drift", "MEDIAN_FROM_RAW"),
    bench("label initial ingestion time as replay", "benchmark", 'for phase in ("run_batch", "replay"):',
          'for phase in ("replay", "run_batch"):', "test_clock_brackets_command_and_preserves_phase_assignment",
          "PHASE_ASSIGNMENT"),
    candidate("ignore a corrupt PNG chunk CRC", "capture_dashboard", "if actual_crc != expected_crc:",
              "if False:", "ImageTest.test_invalid_crc_and_uniform_frame_are_rejected", "REJECT_BAD_PNG_CRC"),
    candidate("accept blank screenshot evidence", "capture_dashboard", "if not varied:", "if False:",
              "ImageTest.test_invalid_crc_and_uniform_frame_are_rejected", "REJECT_BLANK_FRAME"),
    candidate("publish an identical visible screenshot for both states", "capture_dashboard",
              "if first_pixels == second_pixels:", "if False:",
              "ImageTest.test_same_visible_pixels_cannot_be_published_as_two_distinct_states", "DISTINCT_VISIBLE_FRAMES"),
    candidate("omit the loopback viewer from directed dataflow", "architecture",
              '("report", "snapshot", 142), ("report", "viewer", 418),', '("report", "snapshot", 142),',
              "DiagramTest.test_diagram_source_and_directed_dependencies", "FLOW_TOPOLOGY"),
    candidate("accept an independently pinned manifest mismatch", "release_candidate",
              'digest(files["manifest.json"]) == expected_manifest_sha256', "True",
              "CandidateTest.test_idempotent_build_leaves_verified_bytes_and_links_intact", "OPERATOR_PIN"),
    candidate("ignore extra bundle members", "release_candidate", "set(os.listdir(fd)) == expected",
              "expected.issubset(os.listdir(fd))", "CandidateTest.test_modified_directory_is_preserved_on_build_and_verify_failure",
              "EXACT_OUTPUT_INVENTORY"),
    candidate("accept a rehashed modified diagram", "release_candidate", "files[DIAGRAM] == fixed_sources()",
              "bool(fixed_sources())", "CandidateTest.test_update_of_both_hash_lists_cannot_substitute_current_source",
              "CANONICAL_DIAGRAM"),
    candidate("accept a coordinated change in stored report claims", "release_candidate", "digest(files[name]) == expected",
              "bool(files[name])", "CandidateTest.test_rehashed_public_report_claim_is_rejected", "PUBLIC_REPORT_CLAIMS"),
    candidate("forget to bind regenerated wheel to current sources", "release_candidate", "files[WHEEL] == built.read_bytes()",
              "bool(built.read_bytes())", "CandidateTest.test_package_source_drift_cannot_validate_original_wheel",
              "SOURCE_WHEEL_BINDING"),
    candidate("verify unchanged release facts after their fixture bytes change", "release_candidate",
              "digest(path.read_bytes()) == expected", "bool(path.read_bytes())",
              "CandidateTest.test_identical_facts_with_other_source_bytes_cannot_verify", "FIXTURE_BYTE_BINDING"),
    candidate("permit aliased candidate members", "release_candidate", "opened.st_nlink == 1",
              "opened.st_nlink >= 1", "CandidateTest.test_hardlinked_member_keeps_original_but_refuses_verification",
              "NO_HARDLINKS"),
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
            if mutation.test.startswith("test_benchmark."):
                (copy / "scripts").mkdir()
                for name in ("benchmark.py", "workload.py"):
                    shutil.copyfile(ROOT / "scripts" / name, copy / "scripts" / name)
            if mutation.test.startswith("test_release_candidate."):
                (copy / "scripts").mkdir()
                for name in ("architecture.py", "benchmark.py", "build_wheel.py", "capture_dashboard.py",
                             "release_candidate.py", "workload.py"):
                    shutil.copyfile(ROOT / "scripts" / name, copy / "scripts" / name)
                for name in ("LICENSE", "pyproject.toml"):
                    shutil.copyfile(ROOT / name, copy / name)
                (copy / "docs").mkdir()
                shutil.copyfile(ROOT / "docs/architecture.svg", copy / "docs/architecture.svg")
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
