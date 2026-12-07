"""Build the pure-Python release wheel without third-party build dependencies."""
import argparse
import base64
import csv
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib
import zipfile

ROOT = Path(__file__).resolve().parents[1]
MODULES = ("__init__.py", "__main__.py", "core.py", "dashboard.py")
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
    files = {f"ops_pipeline/{name}": (ROOT / "ops_pipeline" / name).read_bytes() for name in MODULES}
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
        for _ in range(2):
            result = run(cli, "ingest", "--db", db, "--orders", fixtures / "orders.csv", "--prices", fixtures / "prices.json")
            require(json.loads(result) == {"orders": 3, "prices": 2}, "Installed ingestion or replay differs.")
        require(json.loads(run(cli, "report", "--db", db)) == EXPECTED, "Installed report differs.")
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
