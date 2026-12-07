"""Time fresh local CLI processes on verified, disposable synthetic warehouse trials."""
import argparse
from contextlib import closing
import csv
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import sqlite3
import statistics
import subprocess
import sys
import tempfile
from time import perf_counter_ns
import xml.etree.ElementTree as ET

SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parent
# -I omits the script directory from the import path. Only trust this sibling.
sys.path.insert(0, str(SCRIPTS))
import workload

FILES = {"orders": "orders.csv", "prices": "prices.json", "inventory": "inventory.csv", "returns": "returns.csv"}
TABLES = {"orders": "orders", "prices": "prices", "inventory_snapshots": "inventory", "returns": "returns"}
CODES = {"orders": ("PRICE_MISMATCH", "MISSING_PRICE"),
         "inventory": ("OUT_OF_STOCK", "LOW_STOCK", "MISSING_INVENTORY"),
         "returns": ("RETURN_EXCEEDS_ORDER", "RETURN_ORDER_MISSING")}
SVG = "{http://www.w3.org/2000/svg}"
PHASES = ("run_batch", "replay", "report", "snapshot")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def canonical(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode("ascii")


def identity(data):
    return {"bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def describe_inputs(feeds, blocks, counts):
    info = {}
    for kind, name in FILES.items():
        data = (feeds / name).read_bytes()
        if kind == "prices":
            rows = len(json.loads(data))
        else:
            rows = sum(1 for _ in csv.reader(io.StringIO(data.decode("utf-8"), newline=""), strict=True)) - 1
        expected_key = "inventory_snapshots" if kind == "inventory" else kind
        require(rows == counts[expected_key], f"Generated row count differs for {name}.")
        info[name] = {**identity(data), "rows": rows}
    hashes = {kind: info[name]["sha256"] for kind, name in FILES.items()}
    batch_id = f"bench-{blocks:04d}"
    manifest = (feeds / "manifest.json").read_bytes()
    expected = {"version": 1, "batch_id": batch_id, "sha256": hashes}
    require(canonical(json.loads(manifest)) == canonical(expected), "Manifest differs from the generated input bytes.")
    info["manifest.json"] = {**identity(manifest), "rows": None}
    require({entry.name for entry in feeds.iterdir()} == info.keys(), "Unexpected files in synthetic workload.")
    return ({"blocks": blocks, "batch_id": batch_id, "total_rows": sum(counts.values()), "files": info},
            {**expected, "warehouse_counts": counts})


def sections(report):
    return {"orders": {"kpis": report["kpis"], "alerts": report["alerts"]},
            "inventory": report["inventory"], "returns": report["returns"]}


def alert_counts(report):
    counts = dict.fromkeys((code for codes in CODES.values() for code in codes), 0)
    for section in sections(report).values():
        for alert in section["alerts"]:
            counts[alert["code"]] += 1
    return counts


def verify_page(page, expected, counts):
    main = page.find("./body/main")
    require(main is not None, "Snapshot lacks a main landmark.")
    for name, section in sections(expected).items():
        holder = main if name == "orders" else main.find(f".//section[@id='{name}']")
        require(holder is not None, f"Missing KPI section for {name}.")
        cards = holder.findall("./dl/div/dd")
        want = section["kpis"]
        require(len(cards) == len(want) and {n.get("data-kpi"): n.text for n in cards} ==
                {key: str(value) for key, value in want.items()}, f"Visible {name} KPIs differ.")
        source = "prices" if name == "orders" else name
        wrapper = main.find(f".//*[@data-evidence-source='{source}']")
        require(wrapper is not None, f"Missing evidence group for {source}.")
        rows = wrapper.findall(".//tbody/tr[@data-alert-code]")
        alerts = section["alerts"]
        require(len(rows) == len(alerts), f"Evidence row count differs for {source}.")
        for row, alert in zip(rows, alerts, strict=True):
            key = "sku" if name == "inventory" else "order_id"
            cells = row.findall("./td")
            require(len(cells) == len(alert) and {c.get("data-field"): c.text for c in cells} ==
                    {k: "Unavailable" if v is None else str(v) for k, v in alert.items()},
                    f"Visible {source} evidence differs.")
            require(row.get("data-alert-code") == alert["code"] and row.get("data-record-id") == alert[key]
                    and row.findtext(".//details/summary") == f"Evidence for {alert[key]}"
                    and row.findtext(".//details/p"), f"Evidence disclosure differs for {source}.")
    filters = main.find(".//fieldset[@id='alert-filters']")
    require(filters is not None, "Missing alert filters.")
    total = {**counts, "all": sum(counts.values())}
    radios = filters.findall(".//input[@type='radio']")
    require(len(radios) == len(total) and {r.get("value") for r in radios} == total.keys(), "Filter codes differ.")
    for r in radios:
        code = r.get("value")
        label = filters.find(f".//label[@for='filter-{code}']")
        require(r.get("id") == "filter-" + code and r.get("name") == "alert-filter" and
                r.get("aria-controls") == "evidence" and ("checked" in r.attrib) == (code == "all") and
                label is not None and label.get("data-count") == str(total[code]) and
                "".join(label.itertext()).endswith(f" ({total[code]})"), f"Visible filter count or state differs for {code}.")
    forbidden_tags = {"base", "embed", "form", "foreignObject", "iframe", "image", "img", "link", "object",
                      "script", "source", "track", "use", "video", "audio"}
    resource_attributes = {"href", "src", "srcset", "poster", "action", "formaction"}
    for node in page.iter():
        tag = node.tag.rsplit("}", 1)[-1]
        attributes = {key.rsplit("}", 1)[-1].lower() for key in node.attrib}
        require(tag not in forbidden_tags and not resource_attributes.intersection(attributes) and
                not any(key.startswith("on") for key in attributes) and
                not any("url(" in val.lower() for val in node.attrib.values()) and
                not (tag == "meta" and node.get("http-equiv", "").lower() == "refresh"),
                "Snapshot contains an external or active resource.")
    css = "\n".join("".join(node.itertext()) for node in page.iter("style")).lower()
    require("@import" not in css and "url(" not in css, "Snapshot CSS loads a resource.")


def verify_chart(chart, counts):
    groups = chart.findall(SVG + "g")
    require(chart.tag == SVG + "svg" and [group.get("data-series") for group in groups] == list(CODES),
            "Chart series differ.")
    scale = max(1, *counts.values())
    for group, codes in zip(groups, CODES.values(), strict=True):
        bars = group.findall(SVG + "g")
        require([bar.get("data-code") for bar in bars] == list(codes), "Chart codes differ.")
        for row, (bar, code) in enumerate(zip(bars, codes, strict=True)):
            rects = bar.findall(SVG + "rect")
            labels = bar.findall(SVG + "text")
            count = str(counts[code])
            require(len(rects) == 1 and len(labels) == 2 and bar.get("data-count") == count and
                    labels[-1].text == count, "Chart label or count differs.")
            actual_width = rects[0].get("width")
            expected_width = str(200 * counts[code] // scale)
            require(actual_width == expected_width, "Chart bar width differs.")
            require((rects[0].get("x"), rects[0].get("y"), rects[0].get("height")) ==
                    ("142", str(12 + row * 36), "19"), "Chart bar placement differs.")


def verify_snapshot(directory, report_bytes, expected):
    entries = list(directory.iterdir())
    require({p.name for p in entries} == {"index.html", "chart.svg", "report.json"} and
            all(p.is_file() and not p.is_symlink() for p in entries), "Snapshot inventory differs.")
    data = {p.name: p.read_bytes() for p in entries}
    require(data["report.json"] == report_bytes == canonical(expected), "Report bytes differ from the independent oracle.")
    try:
        page = ET.fromstring(data["index.html"])
        chart = ET.fromstring(data["chart.svg"])
    except ET.ParseError as exc:
        raise ValueError("Malformed snapshot markup.") from exc
    counts = alert_counts(expected)
    verify_page(page, expected, counts)
    embedded = page.findall(".//" + SVG + "svg")
    require(len(embedded) == 1 and ET.tostring(embedded[0]) == ET.tostring(chart), "Embedded chart differs.")
    verify_chart(chart, counts)
    return {name: identity(content) for name, content in data.items()}


def invoke(*args):
    command = [sys.executable, "-E", "-s", "-B", "-m", "ops_pipeline", *args]
    start = perf_counter_ns()
    proc = subprocess.run(command, cwd=ROOT, stdin=subprocess.DEVNULL, capture_output=True, timeout=180)
    elapsed = perf_counter_ns() - start
    if proc.returncode:
        raise ValueError(f"CLI {args[0]} failed ({proc.returncode}): " + proc.stderr.decode("utf-8", "replace")[-800:])
    require(elapsed > 0, "Expected a positive elapsed duration.")
    return proc.stdout, elapsed


def trial(directory, feeds, receipt, expected):
    db, snapshot = directory / "warehouse.db", directory / "snapshot"
    timing = {}
    for phase in ("run_batch", "replay"):
        raw, timing[phase] = invoke("run-batch", "--db", db, "--batch-dir", feeds)
        require(json.loads(raw) == receipt and raw == canonical(receipt), f"Unexpected {phase} receipt.")
    printed, timing["report"] = invoke("report", "--db", db)
    response, timing["snapshot"] = invoke("snapshot", "--db", db, "--out", snapshot)
    require(response == b"", "Unexpected snapshot CLI output.")
    files = verify_snapshot(snapshot, printed, expected)
    durable, _ = invoke("receipt", "--db", db, "--batch-id", receipt["batch_id"])
    require(durable == raw, "Reopened receipt differs.")
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
        counts = {key: conn.execute("SELECT count(*) FROM " + table).fetchone()[0] for key, table in TABLES.items()}
        require(conn.execute("PRAGMA user_version").fetchone() == (5,)
                and conn.execute("SELECT count(*) FROM batches").fetchone() == (1,), "Unexpected batch ledger state.")
    require(counts == receipt["warehouse_counts"], "Reopened warehouse row counts differ.")
    observed = json.loads(printed)
    return ({"warehouse_counts": counts, "kpis": {k: v["kpis"] for k, v in sections(observed).items()},
             "alert_counts": alert_counts(observed), "receipt_sha256": identity(raw)["sha256"], "snapshot": files},
            timing)


def environment():
    try:
        release = platform.freedesktop_os_release()
    except OSError:
        release = {}
    cpu_model = None
    try:
        with Path("/proc/cpuinfo").open(encoding="utf-8", errors="replace") as source:
            for line in source:
                key, separator, value = line.partition(":")
                if separator and key.strip() == "model name":
                    cpu_model = value.strip() or None
                    break
    except OSError:
        pass
    try:
        affinity_cpus = len(os.sched_getaffinity(0)) or None
    except (AttributeError, OSError):
        affinity_cpus = None
    return {"implementation": platform.python_implementation(), "python": platform.python_version(),
            "sqlite": sqlite3.sqlite_version, "system": platform.system(), "kernel": platform.release(),
            "machine": platform.machine(), "os_id": release.get("ID"), "os_version": release.get("VERSION_ID"),
            "cpu_model": cpu_model, "affinity_cpus": affinity_cpus}


def benchmark(blocks, repeats):
    require(sys.implementation.name == "cpython" and sys.version_info[:2] == (3, 13), "Benchmark requires CPython 3.13.")
    require(type(blocks) is int and 1 <= blocks <= 1000, "blocks must be between 1 and 1000")
    require(type(repeats) is int and 1 <= repeats <= 5, "repeats must be between 1 and 5")
    with tempfile.TemporaryDirectory(prefix="ops-benchmark-") as tmp:
        root = Path(tmp)
        feeds = root / "feeds"
        workload.write_workload(feeds, blocks)
        info, receipt = describe_inputs(feeds, blocks, workload.expected_counts(blocks))
        expected = workload.expected_report(blocks)
        result = None
        times = []
        for _ in range(repeats):
            with tempfile.TemporaryDirectory(dir=root) as folder:
                current, raw = trial(Path(folder), feeds, receipt, expected)
            require(result is None or result == current, "Fresh trials have different deterministic outputs.")
            result = current
            times.append(raw)
        medians = {phase: statistics.median(row[phase] for row in times) for phase in PHASES}
    return {"version": 1, "workload": info, "environment": environment(), "result": result,
            "timing": {"clock": "perf_counter_ns", "repeats": repeats, "raw_ns": times, "median_ns": medians}}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--blocks", type=int, default=1000)
    parser.add_argument("--repeats", type=int, default=3)
    options = parser.parse_args()
    try:
        sys.stdout.buffer.write(canonical(benchmark(options.blocks, options.repeats)))
    except (ValueError, OSError, subprocess.TimeoutExpired, sqlite3.Error) as exc:
        parser.exit(1, f"benchmark: {exc}\n")
