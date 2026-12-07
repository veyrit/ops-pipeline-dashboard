"""Build or check the private offline 1.0.0 candidate directory. Linux, CPython 3.13."""
import argparse
from contextlib import contextmanager
import ctypes
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

SCRIPTS = Path(__file__).resolve().parent
ROOT = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))
import architecture
import benchmark
import build_wheel
import capture_dashboard

WHEEL = build_wheel.WHEEL
WHEEL_DIGEST = "365c9311d7dab114be996ee2b4d60273d8205342191f89d57bbea758529d6fe3"
FIXTURES = {
    "orders.csv": "864c3c47e80f0f38a22834aaecede5a838c2d8591e09dcf636c9d1cd5a87ba47",
    "prices.json": "a8068deeda8c685bfab4627676921ac8f96052b929e6f27a343ba17c661d7746",
    "inventory.csv": "fcd5ec58d0851a0219fb5148e90b5160cd3086d6b90a79fa63e36593315ca90f",
    "returns.csv": "5565b5e74a8ff2e232c440d41db83939095710aa2451c262ab334cf1d3f5b9b0",
    "manifest.json": "fa2596a6a97a7df31c7b992034fa732156e9bc900d84e32c752e4bf3d29f3c7c",
    "followup/orders.csv": "0024731d776b04ac66694f0606359efa5423be0072b352431a55a4b866e674b0",
    "followup/prices.json": "69bd8ca1c8bc4d73676250803d9a8c8931473bbf84a0929e9a660e3da3084d76",
    "followup/inventory.csv": "48c6517f36abb3812a4fde7865427027250dbf3e67c79fde84bbd0648a411388",
}
SNAPSHOTS = {
    "before/index.html": "7a749c914eaf4d834700b243d77c0aa1379c332cfa0dfba867b36bb41c38cde6",
    "before/report.json": "b46ce469f409a67d721976705d0118b930cae3261360e426e95e797dd3e120c1",
    "before/chart.svg": "8636c1ecd85173d5d78f08f50963a8b014ec42db350eddb924419ce96d43884d",
    "after/index.html": "bbd0541d53fc2b4c53ab70211696333f4a86b8580c917b91066286344a740d15",
    "after/report.json": "7216b1b23741dce41631ae36351e6d4cd1ea4fa59c46060d19dcd70d6ef250dd",
    "after/chart.svg": "d48f363ece70c8878ffaee94cad53cef285f67d6cb569b0ccab37579d0c139f5",
}
BEFORE = {**build_wheel.EXPECTED, "inventory": build_wheel.EXPECTED_INVENTORY, "returns": build_wheel.EXPECTED_RETURNS}
AFTER = {
    "alerts": [{"order_id": "O-002", "code": "PRICE_MISMATCH", "observed_cents": 800, "expected_cents": 750}],
    "kpis": {"orders": 4, "units": 7, "gross_cents": 6200, "anomalies": 1},
    "inventory": {"alerts": [], "kpis": {"tracked_skus": 4, "on_hand_units": 13, "exceptions": 0}},
    "returns": {"alerts": [{"order_id": "O-003", "code": "RETURN_EXCEEDS_ORDER", "returned_units": 2, "ordered_units": 1}],
                "kpis": {"recognized_return_units": 4, "recognized_return_cents": 3600, "net_units": 3,
                         "net_cents": 2600, "exception_orders": 1}},
}
IMAGES = ("before.png", "after.png")
DIAGRAM = "docs/architecture.svg"
DIAGRAM_DIGEST = "fcf1588359a402436f7d4eda4224c7c2fcc374517f28037db7983bd157b98cf8"
PAYLOAD = {*SNAPSHOTS, *IMAGES, WHEEL, DIAGRAM}
ALL_FILES = PAYLOAD | {"manifest.json", "SHA256SUMS"}
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
HEX = re.compile(r"[0-9a-f]{64}")
require = benchmark.require
canonical = benchmark.canonical


def digest(data):
    return hashlib.sha256(data).hexdigest()


def checked_target(path, *, create_parent=False):
    path = Path(path).absolute()
    require(path.name and ".." not in path.parts, "Use an explicit candidate directory without parent traversal.")
    for parent in reversed(path.parents):
        if create_parent and not parent.exists():
            parent.mkdir(mode=0o700, exist_ok=True)
        require(stat.S_ISDIR(parent.lstat().st_mode), "Candidate parents must be real directories.")
    return path


def fixed_sources():
    fixtures = ROOT / "fixtures"
    for name, expected in FIXTURES.items():
        path = fixtures / name
        require(not path.is_symlink() and path.is_file() and digest(path.read_bytes()) == expected,
                f"Release fixture differs: {name}")
    diagram = architecture.render()
    tracked = ROOT / DIAGRAM
    require(not tracked.is_symlink() and tracked.is_file() and tracked.read_bytes() == diagram and
            digest(diagram) == DIAGRAM_DIGEST,
            "Tracked architecture differs from its generator.")
    return diagram


@contextmanager
def open_at(name, flags, parent=None):
    fd = os.open(name, flags, dir_fd=parent)
    try:
        yield fd
    finally:
        os.close(fd)


def candidate_bytes(directory):
    """Open only exact known names under directory descriptors, without following links."""
    files = {}

    def visit(fd, prefix):
        mode = stat.S_IMODE(os.fstat(fd).st_mode)
        require(mode & ~0o755 == 0 and mode & 0o500 == 0o500, "Unsafe candidate directory mode.")
        expected = {name[len(prefix):].split("/", 1)[0] for name in ALL_FILES if name.startswith(prefix)}
        require(set(os.listdir(fd)) == expected, f"Unexpected candidate inventory under {prefix or 'root'}.")
        for name in sorted(expected):
            rel = prefix + name
            if rel not in ALL_FILES:
                with open_at(name, DIR_FLAGS, fd) as child:
                    visit(child, rel + "/")
                continue
            # Check type first, and repeat against the opened inode (including aliases).
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            require(stat.S_ISREG(info.st_mode), f"Expected a regular candidate file: {rel}")
            with open_at(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, fd) as f:
                opened = os.fstat(f)
                mode = stat.S_IMODE(opened.st_mode)
                require(os.path.samestat(opened, info) and stat.S_ISREG(opened.st_mode) and
                        opened.st_nlink == 1 and mode & ~0o644 == 0 and mode & 0o400,
                        f"Unsafe candidate file or mode: {rel}")
                limit = 16 * 1024**2 if rel in IMAGES else 1024**2
                require(0 < opened.st_size <= limit, f"Unexpected candidate file size: {rel}")
                with os.fdopen(os.dup(f), "rb") as stream:
                    data = stream.read(limit + 1)
                require(len(data) == opened.st_size and os.fstat(f).st_ctime_ns == opened.st_ctime_ns,
                        f"Candidate changed during verification: {rel}")
                files[rel] = data

    with open_at(directory, DIR_FLAGS) as fd:
        visit(fd, "")
    return files


def evidence(browser, directory):
    require(isinstance(browser, dict) and browser.keys() == {"name", "version"}
            and browser["name"] in ("Firefox", "WebKitGTK") and isinstance(browser["version"], str)
            and re.fullmatch(r"[0-9][a-zA-Z0-9.+-]{0,63}", browser["version"]),
            "Invalid capture engine identification.")
    images = {name: capture_dashboard.png_info(directory / name) for name in IMAGES}
    for info in images.values():
        require(info.keys() == {"width", "height", "pixel_sha256"} and (info["width"], info["height"]) == (1000, 750)
                and HEX.fullmatch(info["pixel_sha256"]), "Invalid normalized screenshot evidence.")
    require(images["before.png"]["pixel_sha256"] != images["after.png"]["pixel_sha256"],
            "Before and after captures have identical pixels.")
    return {**browser, "images": images}


def manifest(files, capture):
    return {"version": 1, "project": "ops-pipeline-dashboard", "package_version": "1.0.0", "capture": capture,
            "files": {name: benchmark.identity(files[name]) for name in sorted(PAYLOAD)}}


def checksums(files):
    names = sorted(PAYLOAD | {"manifest.json"})
    return "".join(f"{digest(files[name])}  {name}\n" for name in names).encode("ascii")


def verify_candidate(directory, *, expected_manifest_sha256=None):
    """Check artifact bytes offline. A trusted external digest also binds the recorded capture to its issued bytes."""
    directory = checked_target(directory)
    files = candidate_bytes(directory)
    if expected_manifest_sha256 is not None:
        require(isinstance(expected_manifest_sha256, str) and HEX.fullmatch(expected_manifest_sha256) and
                digest(files["manifest.json"]) == expected_manifest_sha256, "Candidate manifest differs from the receipt.")
    require(files[DIAGRAM] == fixed_sources(), "Candidate architecture differs.")
    for name, expected in SNAPSHOTS.items():
        require(digest(files[name]) == expected, f"Candidate snapshot differs: {name}")
    require(digest(files[WHEEL]) == WHEEL_DIGEST, "Candidate wheel differs from the verified baseline.")
    raw_manifest = json.loads(files["manifest.json"])
    require(isinstance(raw_manifest, dict) and isinstance(raw_manifest.get("capture"), dict),
            "Invalid capture manifest.")
    with tempfile.TemporaryDirectory(prefix="ops-verify-candidate-") as tmp:
        work = Path(tmp)
        built = work / build_wheel.build_wheel(work)
        require(files[WHEEL] == built.read_bytes(), "Candidate wheel differs from this source.")
        build_wheel.inspect_archive(built)
        for name in IMAGES:
            (work / name).write_bytes(files[name])
        capture = evidence({key: raw_manifest["capture"].get(key) for key in ("name", "version")}, work)
    observed = manifest(files, capture)
    require(files["manifest.json"] == canonical(observed), "Manifest metadata does not describe the supplied assets.")
    require(files["SHA256SUMS"] == checksums(files), "Checksum inventory differs.")
    return observed


def paired_snapshots(wheel, work, stage):
    fixtures = ROOT / "fixtures"
    followup = fixtures / "followup"
    db = work / "demo.sqlite"
    # Exercise the packaged entry point from the exact wheel, outside the checkout.
    loader = "import runpy,sys; sys.path.insert(0,sys.argv.pop(1)); runpy.run_module('ops_pipeline',run_name='__main__')"

    def cli(*args):
        run = subprocess.run([sys.executable, "-I", "-B", "-c", loader, wheel, *args], cwd=work,
                             stdin=subprocess.DEVNULL, capture_output=True, timeout=120)
        require(run.returncode == 0, "Packaged CLI failed: " + run.stderr.decode("utf-8", "replace")[-500:])
        return run.stdout

    receipt = cli("run-batch", "--db", db, "--batch-dir", fixtures)
    expected_receipt = json.loads((fixtures / "manifest.json").read_bytes()) | {
        "warehouse_counts": {"orders": 3, "prices": 2, "inventory_snapshots": 4, "returns": 5}}
    require(receipt == canonical(expected_receipt), "Initial four-feed receipt differs.")
    for label, expected in (("before", BEFORE), ("after", AFTER)):
        if label == "after":
            counts = cli("ingest", "--db", db, "--orders", followup / "orders.csv", "--prices", followup / "prices.json",
                         "--inventory", followup / "inventory.csv")
            require(counts == canonical({"orders": 4, "prices": 3, "inventory_snapshots": 7}), "Follow-up counts differ.")
        printed = cli("report", "--db", db)
        dest = stage / label
        require(cli("snapshot", "--db", db, "--out", dest) == b"", "Unexpected snapshot CLI output.")
        observed = benchmark.verify_snapshot(dest, printed, expected)
        build_wheel.check_interaction((dest / "index.html").read_bytes(), expected)
        for name, info in observed.items():
            require(info["sha256"] == SNAPSHOTS[f"{label}/{name}"], f"Rendered {label}/{name} differs.")
    require(cli("receipt", "--db", db, "--batch-id", "demo-001") == receipt, "Original batch receipt changed.")


def publish(stage, target):
    # Linux RENAME_NOREPLACE leaves even an existing empty destination directory intact.
    api = ctypes.CDLL(None, use_errno=True)
    rename = api.renameat2
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    with open_at(stage.parent, DIR_FLAGS) as src, open_at(target.parent, DIR_FLAGS) as dst:
        if rename(src, os.fsencode(stage.name), dst, os.fsencode(target.name), 1) != 0:
            code = ctypes.get_errno()
            if code == errno.EEXIST:
                return False
            raise OSError(code, os.strerror(code))
        os.fsync(dst)
    return True


def build_candidate(directory):
    target = checked_target(directory, create_parent=True)
    if os.path.lexists(target):
        return verify_candidate(target)
    diagram = fixed_sources()
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".ops-release-") as tmp:
        work = Path(tmp)
        stage = work / "candidate"
        stage.mkdir(mode=0o700)
        wheel = stage / build_wheel.build_wheel(stage)
        require(digest(wheel.read_bytes()) == WHEEL_DIGEST, "Source wheel differs from the verified baseline.")
        (stage / "docs").mkdir(mode=0o700)
        (stage / DIAGRAM).write_bytes(diagram)
        paired_snapshots(wheel, work, stage)
        captures = work / "capture"
        browser = capture_dashboard.capture_pair(stage / "before/index.html", stage / "after/index.html", captures)
        require({p.name for p in captures.iterdir()} == set(IMAGES), "Unexpected capture output.")
        proof = evidence(browser, captures)
        for name in IMAGES:
            (captures / name).rename(stage / name)
        files = {name: (stage / name).read_bytes() for name in PAYLOAD}
        files["manifest.json"] = canonical(manifest(files, proof))
        (stage / "manifest.json").write_bytes(files["manifest.json"])
        (stage / "SHA256SUMS").write_bytes(checksums(files))
        for name in sorted(ALL_FILES):
            path = stage / name
            info = path.lstat()
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, f"Unexpected staged file type or alias: {name}")
            path.chmod(0o600)
            with path.open("rb") as stream:
                os.fsync(stream.fileno())
        for path in (stage / "before", stage / "after", stage / "docs", stage):
            path.chmod(0o700)
            with open_at(path, DIR_FLAGS) as fd:
                os.fsync(fd)
        verified = verify_candidate(stage)
        if publish(stage, target):
            return verified
    # A concurrent builder won. Check its complete candidate independently.
    winner = verify_candidate(target)
    require(winner == verified, "Another builder published different capture evidence; its directory was preserved.")
    return winner


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--out", type=Path)
    modes.add_argument("--verify", type=Path)
    parser.add_argument("--manifest-sha256", metavar="HEX", help="compare to a separately retained manifest SHA-256")
    args = parser.parse_args()
    if args.out is not None and args.manifest_sha256 is not None:
        parser.error("--manifest-sha256 requires --verify")
    try:
        verified = (build_candidate(args.out) if args.out is not None else
                    verify_candidate(args.verify, expected_manifest_sha256=args.manifest_sha256))
        sys.stdout.buffer.write(canonical(verified))
    except (ValueError, OSError, subprocess.TimeoutExpired, RuntimeError) as exc:
        parser.exit(1, f"release candidate: {exc}\n")
