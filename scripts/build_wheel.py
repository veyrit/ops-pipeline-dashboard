"""Build the pure-Python release wheel without third-party build dependencies."""
import argparse
import base64
from contextlib import closing
import csv
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
import xml.etree.ElementTree as ET
import zipfile

ROOT = Path(__file__).resolve().parents[1]
MODULES = ("__init__.py", "__main__.py", "core.py", "dashboard.py", "runner.py")
NAME = "ops_pipeline_dashboard"
VERSION = "1.0.0"
INFO = f"{NAME}-{VERSION}.dist-info"
WHEEL = f"{NAME}-{VERSION}-py3-none-any.whl"
EXPECTED = {
    "kpis": {"orders": 3, "units": 5, "gross_cents": 4200, "anomalies": 2},
    "alerts": [
        {"order_id": "O-002", "code": "PRICE_MISMATCH", "observed_cents": 800, "expected_cents": 750},
        {"order_id": "O-003", "code": "MISSING_PRICE", "observed_cents": 600, "expected_cents": None},
    ],
}
EXPECTED_INVENTORY = {
    "kpis": {"tracked_skus": 3, "on_hand_units": 5, "exceptions": 3},
    "alerts": [
        {"sku": "SKU-A", "as_of": "2026-12-02", "code": "OUT_OF_STOCK", "on_hand": 0, "reorder_point": 2},
        {"sku": "SKU-B", "as_of": "2026-12-02", "code": "LOW_STOCK", "on_hand": 2, "reorder_point": 3},
        {"sku": "SKU-C", "as_of": None, "code": "MISSING_INVENTORY", "on_hand": None, "reorder_point": None},
    ],
}
EXPECTED_RETURNS = {
    "kpis": {
        "recognized_return_units": 3, "recognized_return_cents": 2600,
        "net_units": 2, "net_cents": 1600, "exception_orders": 2,
    },
    "alerts": [
        {"order_id": "O-003", "code": "RETURN_EXCEEDS_ORDER", "returned_units": 2, "ordered_units": 1},
        {"order_id": "O-404", "code": "RETURN_ORDER_MISSING", "returned_units": 1, "ordered_units": None},
    ],
}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def wheel_hash(data):
    binary = hashlib.sha256(data).digest()
    return "sha256=" + base64.urlsafe_b64encode(binary).rstrip(b"=").decode("ascii")


def source_files():
    with (ROOT / "pyproject.toml").open("rb") as source:
        project = tomllib.load(source)["project"]
    require(project["name"] == NAME.replace("_", "-") and project["version"] == VERSION,
            "Distribution name or version changed. Check the release contract.")
    require(project["requires-python"] == ">=3.13,<3.14" and project["dependencies"] == []
            and project["license"] == "MIT" and project["license-files"] == ["LICENSE"],
            "The release metadata differs from the offline CPython 3.13 MIT contract.")
    scripts = project["scripts"]
    require(scripts == {"ops-pipeline": "ops_pipeline.__main__:main"}, "Unexpected console entry point.")
    package = ROOT / "ops_pipeline"
    found = {source.relative_to(package).as_posix() for source in package.rglob("*.py")}
    require(found == set(MODULES), "Wheel manifest differs from the source package's Python modules.")
    files = {f"ops_pipeline/{name}": (package / name).read_bytes() for name in MODULES}
    files[f"{INFO}/licenses/LICENSE"] = (ROOT / "LICENSE").read_bytes()
    files[f"{INFO}/METADATA"] = (
        f"Metadata-Version: 2.4\nName: {project['name']}\nVersion: {VERSION}\n"
        f"Summary: {project['description']}\nRequires-Python: {project['requires-python']}\n"
        "License-Expression: MIT\nLicense-File: LICENSE\n\n"
    ).encode("utf-8")
    files[f"{INFO}/WHEEL"] = (b"Wheel-Version: 1.0\nGenerator: ops-pipeline-dashboard\n"
                               b"Root-Is-Purelib: true\nTag: py3-none-any\n")
    files[f"{INFO}/entry_points.txt"] = f"[console_scripts]\nops-pipeline = {scripts['ops-pipeline']}\n".encode()
    return files


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    """PEP 517 backend entry point. ZIP_STORED avoids platform compression drift."""
    require(sys.implementation.name == "cpython" and sys.version_info[:2] == (3, 13),
            "Build with CPython 3.13.")
    files = source_files()
    record = f"{INFO}/RECORD"
    output = io.StringIO(newline="")
    writer = csv.writer(output, lineterminator="\n")
    for name, data in sorted(files.items()):
        writer.writerow((name, wheel_hash(data), str(len(data))))
    writer.writerow((record, "", ""))
    files[record] = output.getvalue().encode("utf-8")

    directory = Path(wheel_directory)
    directory.mkdir(exist_ok=True, parents=True)
    target = directory / WHEEL
    with tempfile.NamedTemporaryFile(dir=directory) as stage:
        with zipfile.ZipFile(stage, "w", compression=zipfile.ZIP_STORED) as archive:
            # All dist-info entries come after the package. RECORD is last.
            for name, data in files.items():
                entry = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
                entry.create_system = 3
                entry.external_attr = 0o100644 << 16
                archive.writestr(entry, data)
        stage.flush()
        try:
            os.link(stage.name, target)
        except FileExistsError:
            if target.is_symlink() or not target.is_file() or target.read_bytes() != Path(stage.name).read_bytes():
                raise ValueError(f"Output already exists with different content: {target}") from None
    return WHEEL


def inspect_archive(path):
    expected = source_files()
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        record = f"{INFO}/RECORD"
        require(sorted(names) == sorted([*expected, record]), "Unexpected wheel inventory.")
        rows = list(csv.reader(io.StringIO(archive.read(record).decode("utf-8"))))
        require(sorted(rows) == sorted([[name, wheel_hash(data), str(len(data))] for name, data in expected.items()]
                                       + [[record, "", ""]]), "Invalid RECORD inventory, hash or size.")
        for name, data in expected.items():
            require(archive.read(name) == data, f"Altered archive member: {name}")


def schema_version(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute("PRAGMA user_version").fetchone()[0]


def installed_snapshot(run, cli, db, dest, expected):
    raw = run(cli, "report", "--db", db)
    require(json.loads(raw) == expected, "Installed report differs from the fixture oracle.")
    run(cli, "snapshot", "--db", db, "--out", dest)
    files = {path.name: path.read_bytes() for path in dest.iterdir()}
    require(files.keys() == {"index.html", "chart.svg", "report.json"}, "Installed snapshot inventory differs.")
    require(files["report.json"] == raw, "Installed snapshot and the printed report differ.")
    return files


def check_rendered_section(files, name, expected):
    html = ET.fromstring(files["index.html"])
    section = html.find(f".//section[@id='{name}']")
    require(section is not None, f"Installed HTML lacks {name}.")
    cards = section.findall(".//dd[@data-kpi]")
    expected_cards = [(key, str(value)) for key, value in expected["kpis"].items()]
    require([(n.get("data-kpi"), n.text) for n in cards] == expected_cards, f"Installed {name} figures differ.")
    rows = [{cell.get("data-field"): cell.text for cell in row.findall("td")} for row in section.findall(".//tbody/tr")]
    expected_rows = [{key: "Unavailable" if value is None else str(value) for key, value in row.items()}
                     for row in expected["alerts"]]
    require(rows == expected_rows, f"Installed {name} table differs.")
    svg = ET.fromstring(files["chart.svg"])
    bars = svg.findall(f".//{{*}}g[@data-series='{name}']/{{*}}g")
    counts = {}
    for row in expected["alerts"]:
        code = row["code"]
        counts[code] = counts.get(code, 0) + 1
    require([(g.get("data-code"), g.get("data-count")) for g in bars] ==
            [(code, str(count)) for code, count in counts.items()], f"Installed {name} chart differs.")


def verify_batch_cli(run, cli, db, work, fixtures, expected_report, previous_snapshot):
    filenames = {"orders": "orders.csv", "prices": "prices.json", "inventory": "inventory.csv", "returns": "returns.csv"}
    receipt = {
        "version": 1,
        "batch_id": "demo-001",
        "sha256": {feed: hashlib.sha256((fixtures / name).read_bytes()).hexdigest() for feed, name in filenames.items()},
        "warehouse_counts": {"orders": 3, "prices": 2, "inventory_snapshots": 4, "returns": 5},
    }

    def line(value):
        return (json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n").encode("ascii")

    expected = line(receipt)
    for label, target in (("upgrade", db), ("fresh", work / "batch.sqlite")):
        result = run(cli, "run-batch", "--db", target, "--batch-dir", fixtures)
        require(result == expected, f"Installed {label} batch receipt differs from the fixture bytes and counts.")
        require(schema_version(target) == 5, f"Installed {label} batch did not reach version 5.")
        stored = run(cli, "receipt", "--db", target, "--batch-id", "demo-001")
        require(stored == expected, f"Installed {label} batch receipt did not survive reopening.")
        snapshot = installed_snapshot(run, cli, target, work / f"batch-{label}", expected_report)
        require(snapshot == previous_snapshot, f"Installed {label} batch changed the analytical snapshot.")

    # An additional fact changes the warehouse count while the earlier receipt still describes its own commit.
    extra = work / "another-order.csv"
    extra.write_bytes(b"order_id,sku,quantity,unit_cents\nO-004,SKU-A,1,1000\n")
    updated = run(cli, "ingest", "--db", db, "--orders", extra, "--prices", fixtures / "prices.json")
    require(json.loads(updated) == {"orders": 4, "prices": 2}, "Warehouse did not accept the independent update.")
    event = run(cli, "schedule", "--db", db, "--batch-dir", fixtures, "--ticks", "1", "--interval-seconds", "1")
    require(event == line({"tick": 1, "status": "ok", "receipt": receipt}), "Scheduled replay changed the saved receipt.")
    require(run(cli, "receipt", "--db", db, "--batch-id", "demo-001") == expected, "Historical receipt changed.")
    actual = json.loads(run(cli, "report", "--db", db))
    require(actual["kpis"]["orders"] == 4 and actual["kpis"]["gross_cents"] == 5200,
            "Replaying an earlier batch lost the later order.")


def verify():
    """Compare independent source builds, then install and exercise the wheel outside both trees."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PIP_", "PYTHON")) and k != "VIRTUAL_ENV"}
    env.update(PIP_NO_INDEX="1", PIP_DISABLE_PIP_VERSION_CHECK="1", PIP_CONFIG_FILE=os.devnull,
               PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1")
    with tempfile.TemporaryDirectory(prefix="ops-wheel-") as scratch:
        work = Path(scratch)

        def run(*cmd):
            return subprocess.run(cmd, cwd=work, env=env, stdin=subprocess.DEVNULL,
                                  check=True, stdout=subprocess.PIPE, timeout=120).stdout

        wheels = []
        for label in ("first", "second"):
            clone = work / label
            for name in ("scripts/build_wheel.py", "pyproject.toml", "LICENSE", *(f"ops_pipeline/{m}" for m in MODULES)):
                target = clone / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / name, target)
            output = clone / "dist"
            run(sys.executable, "-I", "-B", clone / "scripts/build_wheel.py", "--out-dir", output)
            wheels.append(output / WHEEL)
        require(wheels[0].read_bytes() == wheels[1].read_bytes(), "Independent builds differ.")
        inspect_archive(wheels[0])

        envdir = work / "venv"
        python = envdir / "bin/python"
        run(sys.executable, "-I", "-m", "venv", "--without-pip", envdir)
        if importlib.util.find_spec("ensurepip") is not None:
            run(python, "-I", "-m", "ensurepip", "--default-pip")
            installer = [python, "-I", "-m", "pip"]
        else:
            pip = shutil.which("pip3") or shutil.which("pip")
            require(pip, "This Python lacks ensurepip. Install the distro's Python 3.13 venv tooling or local pip >=22.3.")
            installer = [pip, "--python", python]
        run(*installer, "install", "--no-index", "--no-deps", "--no-cache-dir", wheels[0])
        installed = run(python, "-I", "-c",
                        "import importlib.metadata as m; print(m.version('ops-pipeline-dashboard'))")
        require(installed.strip() == VERSION.encode(), "Unexpected installed distribution version.")

        cli = envdir / "bin/ops-pipeline"
        db = work / "installed.sqlite"
        fixtures = ROOT / "fixtures"
        base_feeds = ["--orders", fixtures / "orders.csv", "--prices", fixtures / "prices.json"]
        ingest = [cli, "ingest", "--db", db, *base_feeds]
        for _ in range(2):
            result = run(*ingest)
            require(json.loads(result) == {"orders": 3, "prices": 2}, "Installed ingestion or replay differs.")
        require(schema_version(db) == 1, "Expected a version 1 warehouse before inventory ingestion.")
        installed_snapshot(run, cli, db, work / "before-inventory", EXPECTED)
        inventory_snapshots = []
        for dest in ("with-inventory", "after-replay"):
            result = run(*ingest, "--inventory", fixtures / "inventory.csv")
            require(json.loads(result) == {"orders": 3, "prices": 2, "inventory_snapshots": 4},
                    "Installed inventory ingestion or replay differs.")
            require(schema_version(db) == 2, "Installed inventory ingestion did not migrate to version 2.")
            inventory_snapshots.append(installed_snapshot(run, cli, db, work / dest,
                                                          {**EXPECTED, "inventory": EXPECTED_INVENTORY}))
        require(inventory_snapshots[0] == inventory_snapshots[1], "Replayed inventory produced different snapshot bytes.")
        check_rendered_section(inventory_snapshots[0], "inventory", EXPECTED_INVENTORY)

        returns = ["--returns", fixtures / "returns.csv"]
        combined = {**EXPECTED, "inventory": EXPECTED_INVENTORY, "returns": EXPECTED_RETURNS}
        all_snapshots = []
        for dest in ("with-returns", "returns-replay"):
            result = run(*ingest, *returns)
            require(json.loads(result) == {"orders": 3, "prices": 2, "returns": 5}, "Installed returns counts differ.")
            require(schema_version(db) == 4, "Returns on an inventory warehouse did not produce version 4.")
            all_snapshots.append(installed_snapshot(run, cli, db, work / dest, combined))
        require(all_snapshots[0] == all_snapshots[1], "Replayed returns produced different snapshot bytes.")
        check_rendered_section(all_snapshots[0], "returns", EXPECTED_RETURNS)
        check_rendered_section(all_snapshots[0], "inventory", EXPECTED_INVENTORY)

        fresh = work / "all-feeds.sqlite"
        result = run(cli, "ingest", "--db", fresh, *base_feeds, "--inventory", fixtures / "inventory.csv", *returns)
        require(json.loads(result) == {"orders": 3, "prices": 2, "inventory_snapshots": 4, "returns": 5},
                "Combined installed ingestion differs.")
        require(schema_version(fresh) == 4, "Fresh four-feed warehouse has the wrong version.")
        require(installed_snapshot(run, cli, fresh, work / "fresh-all", combined) == all_snapshots[0],
                "Fresh and migrated warehouses produced different snapshot bytes.")
        verify_batch_cli(run, cli, db, work, fixtures, combined, all_snapshots[0])
        sha = hashlib.sha256(wheels[0].read_bytes()).hexdigest()
        print(f"Verified {WHEEL}  sha256={sha}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--out-dir", type=Path)
    mode.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    if args.verify:
        verify()
    else:
        print(args.out_dir / build_wheel(args.out_dir))
