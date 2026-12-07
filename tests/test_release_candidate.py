"""Verify release staging using disposable test images and independent file oracles."""

from __future__ import annotations

import functools
import hashlib
import io
import json
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET
import zipfile
import zlib

from scripts import architecture, capture_dashboard, release_candidate


ROOT = Path(__file__).resolve().parents[1]
WHEEL = "ops_pipeline_dashboard-1.0.0-py3-none-any.whl"
PRIOR_WHEEL_SHA = "365c9311d7dab114be996ee2b4d60273d8205342191f89d57bbea758529d6fe3"
MEMBERS = {"before.png", "after.png", "docs/architecture.svg", WHEEL} | {
    f"{state}/{name}" for state in ("before", "after") for name in ("index.html", "report.json", "chart.svg")}
SVG = "{http://www.w3.org/2000/svg}"
WIDTH, HEIGHT = 1000, 750


def sha(data):
    return hashlib.sha256(data).hexdigest()


def chunk(kind, payload):
    return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload))


@functools.lru_cache(maxsize=12)
def sample_png(after=False, *, rgba=False, filters=(0,), blank=False):
    # Two visible bands. The first band is white, represented with transparent
    # dark pixels in the RGBA variant. The second uses an opaque test color.
    white, ink = b"\xff\xff\xff", b"\x13\x45\x63" if after else b"\x52\x24\x10"
    if blank:
        ink = white
    rgb_row = white * 500 + ink * 500
    row = (b"\x11\x22\x33\x00" * 500 + (ink + b"\xff") * 500) if rgba else rgb_row
    stride = 4 if rgba else 3
    def encode_line(filt, prior):
        if filt == 0:
            return b"\x00" + row
        encoded = bytearray([filt])
        for index, val in enumerate(row):
            left = row[index-stride] if index >= stride else 0
            up = row[index] if prior else 0
            corner = row[index-stride] if prior and index >= stride else 0
            if filt == 1:
                pred = left
            elif filt == 2:
                pred = up
            elif filt == 3:
                pred = (left + up) // 2
            else:
                p = left + up - corner
                pred = min((left, up, corner), key=lambda candidate: abs(p - candidate))
            encoded.append((val - pred) % 256)
        return bytes(encoded)
    first = encode_line(filters[0], False)
    later = {f: encode_line(f, True) for f in filters}
    stream = first + b"".join(later[filters[i % len(filters)]] for i in range(1, HEIGHT))
    ihdr = struct.pack(">IIBBBBB", WIDTH, HEIGHT, 8, 6 if rgba else 2, 0, 0, 0)
    data = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(stream)) + chunk(b"IEND", b"")
    return data, sha(rgb_row * HEIGHT)


def fake_capture(before_html, after_html, directory):
    if before_html.read_bytes() == after_html.read_bytes():
        raise AssertionError("Expected two distinct report views.")
    directory.mkdir(exist_ok=True)
    (directory / "before.png").write_bytes(sample_png()[0])
    (directory / "after.png").write_bytes(sample_png(True)[0])
    return {"name": "Firefox", "version": "123.0"}


def tree(path):
    return {p.relative_to(path).as_posix(): p.read_bytes() for p in path.rglob("*") if p.is_file()}


def rebind(bundle, member):
    # Model rewritten public integrity files; the semantic/source verifier must
    # still catch a false claim in an artifact whose fresh hashes are consistent.
    path = bundle / "manifest.json"
    manifest = json.loads(path.read_bytes())
    data = (bundle / member).read_bytes()
    manifest["files"][member] = {"bytes": len(data), "sha256": sha(data)}
    path.write_bytes((json.dumps(manifest, sort_keys=True, separators=(",", ":")) + "\n").encode())
    paths = sorted(MEMBERS | {"manifest.json"})
    (bundle / "SHA256SUMS").write_bytes("".join(f"{sha((bundle/n).read_bytes())}  {n}\n" for n in paths).encode())


class ImageTest(unittest.TestCase):
    def test_decoder_normalizes_all_filters_and_alpha(self):
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / "test.png"
            for rgba, filters in ((False, (0,)), (False, (1, 2, 3, 4, 0)), (True, (0, 1, 4, 2, 3))):
                data, digest = sample_png(rgba=rgba, filters=filters)
                image.write_bytes(data)
                self.assertEqual(capture_dashboard.png_info(image), {"width": 1000, "height": 750, "pixel_sha256": digest},
                                 "VISIBLE_PIXELS")

    def test_invalid_crc_and_uniform_frame_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / "test.png"
            data, _ = sample_png()
            # Damage only the stored CRC of the ancillary-free terminal chunk.
            image.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
            with self.assertRaises(ValueError, msg="REJECT_BAD_PNG_CRC"):
                capture_dashboard.png_info(image)
            image.write_bytes(sample_png(blank=True)[0])
            with self.assertRaises(ValueError, msg="REJECT_BLANK_FRAME"):
                capture_dashboard.png_info(image)

    def test_same_visible_pixels_cannot_be_published_as_two_distinct_states(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            before, after = [root / label / "index.html" for label in ("before", "after")]
            for page in (before, after):
                page.parent.mkdir()
                page.write_text("<main>Offline example.</main>")
            destination = root / "capture"
            def browser(args, env, cwd, timeout):
                if "--version" in args:
                    return "Mozilla Firefox 123.0"
                path = Path(args[args.index("--screenshot") + 1])
                path.write_bytes(sample_png(rgba=path.name == "after.png")[0])
                return ""
            with patch.object(capture_dashboard.shutil, "which", return_value=sys.executable):
                with patch.object(capture_dashboard, "_run", side_effect=browser):
                    with self.assertRaises(ValueError, msg="DISTINCT_VISIBLE_FRAMES"):
                        capture_dashboard.capture_pair(before, after, destination)
            self.assertFalse(destination.exists())


class DiagramTest(unittest.TestCase):
    def test_diagram_source_and_directed_dependencies(self):
        diagram = architecture.render()
        root = ET.fromstring(diagram)
        self.assertEqual(root.tag, SVG + "svg")
        self.assertEqual(root.get("role"), "img")
        self.assertEqual(set(root.get("aria-labelledby", "").split()), {"diagram-title", "diagram-description"})
        for tag, ident in (("title","diagram-title"), ("desc","diagram-description")):
            self.assertTrue(root.findtext(f"{SVG}{tag}[@id='{ident}']").strip())
        nodes = [n.get("data-node") for n in root.iter(SVG + "g") if "data-node" in n.attrib]
        self.assertEqual(sorted(nodes), sorted(["feeds", "manifest", "batch", "warehouse", "report", "snapshot", "viewer"]))
        edges = [(p.get("data-from"), p.get("data-to"), p.get("marker-end")) for p in root.iter(SVG + "path")
                 if "data-from" in p.attrib]
        expected = [("feeds", "batch"), ("manifest", "batch"), ("batch", "warehouse"), ("warehouse", "report"),
                    ("report", "snapshot"), ("report", "viewer")]
        self.assertEqual(sorted(edges), sorted((src, dst, "url(#arrow)") for src, dst in expected), "FLOW_TOPOLOGY")
        self.assertIsNotNone(root.find(".//" + SVG + "marker[@id='arrow']"))
        for node in root.iter():
            self.assertNotIn(node.tag.split("}")[-1], {"script", "image", "foreignObject", "a"})
        self.assertEqual((ROOT / "docs/architecture.svg").read_bytes(), diagram)
        proc = subprocess.run([sys.executable, "-IB", "scripts/architecture.py", "--check"], cwd=ROOT,
                              capture_output=True, timeout=20)
        self.assertEqual(proc.returncode, 0, proc.stderr)

class CandidateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.pristine = Path(cls.tmp.name) / "candidate"
        with patch.object(release_candidate.capture_dashboard, "capture_pair", side_effect=fake_capture):
            cls.built = release_candidate.build_candidate(cls.pristine)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.bundle = self.work / "bundle"
        shutil.copytree(self.pristine, self.bundle)

    def test_exact_inventory_and_public_byte_hashes(self):
        all_files = tree(self.bundle)
        self.assertEqual(set(all_files), MEMBERS | {"SHA256SUMS", "manifest.json"})
        manifest = json.loads(all_files["manifest.json"])
        self.assertEqual(manifest, self.built)
        self.assertEqual((manifest["version"], manifest["project"], manifest["package_version"]),
                         (1, "ops-pipeline-dashboard", "1.0.0"))
        self.assertEqual(manifest["files"], {k: {"bytes": len(all_files[k]), "sha256": sha(all_files[k])}
                                           for k in MEMBERS})
        self.assertEqual({k: manifest["capture"][k] for k in ("name", "version")}, {"name": "Firefox", "version": "123.0"})
        for file, after in (("before.png", False), ("after.png", True)):
            self.assertEqual(manifest["capture"]["images"][file], {
                "width": WIDTH, "height": HEIGHT, "pixel_sha256": sample_png(after)[1]})
        self.assertEqual(all_files["SHA256SUMS"], "".join(
            f"{sha(all_files[k])}  {k}\n" for k in sorted(MEMBERS | {"manifest.json"})).encode())
        self.assertEqual(sha(all_files[WHEEL]), PRIOR_WHEEL_SHA, "PREVIOUS_WHEEL_PIN")
        with zipfile.ZipFile(io.BytesIO(all_files[WHEEL])) as wheel:
            self.assertIsNone(wheel.testzip())
            for module in ("__init__", "__main__", "core", "dashboard", "runner"):
                name = "ops_pipeline/" + module + ".py"
                self.assertEqual(wheel.read(name), (ROOT / name).read_bytes())
            self.assertEqual(wheel.read("ops_pipeline_dashboard-1.0.0.dist-info/licenses/LICENSE"),
                             (ROOT / "LICENSE").read_bytes())
        self.assertEqual(all_files["docs/architecture.svg"], architecture.render())

    def test_expected_before_and_after_claims_and_chart_bars(self):
        wanted = {
            "before": (("3", "5", "4200", "2"), ("3", "5", "3"), ("3", "2600", "2", "1600", "2"),
                       ("1", "1", "1", "1", "1", "1", "1")),
            "after": (("4", "7", "6200", "1"), ("4", "13", "0"), ("4", "3600", "3", "2600", "1"),
                      ("1", "0", "0", "0", "0", "1", "0")),
        }
        metric_sets = [("orders", "units", "gross_cents", "anomalies"), ("tracked_skus", "on_hand_units", "exceptions"),
                       ("recognized_return_units", "recognized_return_cents", "net_units", "net_cents", "exception_orders")]
        codes = ["PRICE_MISMATCH", "MISSING_PRICE", "OUT_OF_STOCK", "LOW_STOCK", "MISSING_INVENTORY",
                 "RETURN_EXCEEDS_ORDER", "RETURN_ORDER_MISSING"]
        for stage, (p, stock, ret, numbers) in wanted.items():
            folder = self.bundle / stage
            report = json.loads((folder / "report.json").read_bytes())
            doc = ET.fromstring((folder / "index.html").read_bytes())
            chart = ET.fromstring((folder / "chart.svg").read_bytes())
            self.assertEqual(ET.tostring(doc.find(".//" + SVG + "svg")), ET.tostring(chart))
            groups = (report, report["inventory"], report["returns"])
            expect_cards = {}
            for section, keys, vals in zip(groups, metric_sets, (p, stock, ret)):
                self.assertEqual({k: str(v) for k, v in section["kpis"].items()}, dict(zip(keys, vals)), "SCENARIO_VALUES")
                expect_cards.update(zip(keys, vals))
            self.assertEqual({el.attrib["data-kpi"]: el.text for el in doc.findall(".//dd[@data-kpi]")}, expect_cards)
            bars = {g.attrib["data-code"]: g.attrib["data-count"] for g in chart.iter(SVG + "g") if "data-code" in g.attrib}
            self.assertEqual(bars, dict(zip(codes, numbers)), "SCENARIO_BARS")
            alerts = [a["code"] for section in groups for a in section["alerts"]]
            self.assertEqual([str(alerts.count(k)) for k in codes], list(numbers))

    def test_idempotent_build_leaves_verified_bytes_and_links_intact(self):
        initial = tree(self.bundle)
        ids = {name: (self.bundle/name).stat().st_ino for name in initial}
        with patch.object(release_candidate.capture_dashboard, "capture_pair", side_effect=fake_capture):
            release_candidate.build_candidate(self.bundle)
        self.assertEqual(tree(self.bundle), initial)
        self.assertEqual({name: (self.bundle/name).stat().st_ino for name in initial}, ids)
        self.assertEqual(release_candidate.verify_candidate(self.bundle, expected_manifest_sha256=sha(initial["manifest.json"])), self.built)
        with self.assertRaises(ValueError, msg="OPERATOR_PIN"):
            release_candidate.verify_candidate(self.bundle, expected_manifest_sha256="0"*64)

    def test_modified_directory_is_preserved_on_build_and_verify_failure(self):
        marker = self.bundle / "keep.txt"
        marker.write_bytes(b"preserve this synthetic artifact")
        before = tree(self.bundle)
        with self.assertRaises((OSError, ValueError), msg="EXACT_OUTPUT_INVENTORY"):
            release_candidate.verify_candidate(self.bundle)
        with patch.object(release_candidate.capture_dashboard, "capture_pair", side_effect=fake_capture):
            with self.assertRaises((OSError, ValueError)):
                release_candidate.build_candidate(self.bundle)
        self.assertEqual(tree(self.bundle), before)

    def test_symlink_member_is_rejected_even_when_content_matches(self):
        member = self.bundle / "after/chart.svg"
        keep = self.work / "saved.svg"
        member.replace(keep)
        member.symlink_to(keep)
        with self.assertRaises((OSError, ValueError), msg="NO_MEMBER_LINKS"):
            release_candidate.verify_candidate(self.bundle)
        self.assertTrue(member.is_symlink())
        self.assertEqual(keep.read_bytes(), (self.pristine / "after/chart.svg").read_bytes())

    def test_update_of_both_hash_lists_cannot_substitute_current_source(self):
        member = "docs/architecture.svg"
        path = self.bundle / member
        path.write_bytes(path.read_bytes().replace(b"</svg>", b"<desc>Different graph revision</desc></svg>"))
        rebind(self.bundle, member)
        with self.assertRaises(ValueError, msg="CANONICAL_DIAGRAM"):
            release_candidate.verify_candidate(self.bundle)

    def test_rehashed_public_report_claim_is_rejected(self):
        member = "after/report.json"
        report = json.loads((self.bundle/member).read_bytes())
        report["kpis"]["gross_cents"] -= 1
        (self.bundle/member).write_bytes((json.dumps(report, sort_keys=True, separators=(",", ":")) + "\n").encode())
        rebind(self.bundle, member)
        with self.assertRaises(ValueError, msg="PUBLIC_REPORT_CLAIMS"):
            release_candidate.verify_candidate(self.bundle)

    def test_failed_capture_never_publishes_partial_output(self):
        output = self.work / "new"
        def stop(before, after, folder):
            folder.mkdir(exist_ok=True)
            (folder / "before.png").write_bytes(b"partial test image")
            raise ValueError("interrupted test capture")
        with patch.object(release_candidate.capture_dashboard, "capture_pair", side_effect=stop):
            with self.assertRaisesRegex(ValueError, "interrupted test capture"):
                release_candidate.build_candidate(output)
        self.assertFalse(output.exists())
        self.assertEqual(set(self.work.iterdir()), {self.bundle})

    def test_production_verify_cli_uses_known_manifest_digest(self):
        sums = sha((self.bundle / "manifest.json").read_bytes())
        verify = [sys.executable, "-IB", str(ROOT / "scripts/release_candidate.py"), "--verify", str(self.bundle),
                  "--manifest-sha256"]
        for digest, success in ((sums, True), ("f"*64, False)):
            proc = subprocess.run([*verify, digest], cwd=self.work, capture_output=True, timeout=30)
            self.assertEqual(proc.returncode == 0, success, proc.stderr)

    def test_identical_facts_with_other_source_bytes_cannot_verify(self):
        alternate = self.work / "checkout"
        shutil.copytree(ROOT / "fixtures", alternate / "fixtures")
        shutil.copytree(ROOT / "docs", alternate / "docs")
        changed = alternate / "fixtures/followup/prices.json"
        for name in ("ops_pipeline", "scripts"):
            shutil.copytree(ROOT / name, alternate / name, ignore=shutil.ignore_patterns("__pycache__"))
        for name in ("pyproject.toml", "LICENSE"):
            shutil.copyfile(ROOT / name, alternate / name)
        with patch.object(release_candidate, "ROOT", alternate):
            self.assertEqual(release_candidate.verify_candidate(self.bundle), self.built)
            changed.write_bytes(changed.read_bytes() + b" ")
            with self.assertRaises(ValueError, msg="FIXTURE_BYTE_BINDING"):
                release_candidate.verify_candidate(self.bundle)

    def test_transferred_modes_keep_checksums_valid(self):
        for node in self.bundle.rglob("*"):
            node.chmod(0o755 if node.is_dir() else 0o644)
        self.bundle.chmod(0o755)
        self.assertEqual(release_candidate.verify_candidate(self.bundle), self.built)
        for node in self.bundle.rglob("*"):
            if node.is_file():
                node.chmod(0o444)
        self.assertEqual(release_candidate.verify_candidate(self.bundle), self.built)

    def test_hardlinked_member_keeps_original_but_refuses_verification(self):
        member = self.bundle / "before/chart.svg"
        twin = self.work / "other.svg"
        twin.hardlink_to(member)
        with self.assertRaises(ValueError, msg="NO_HARDLINKS"):
            release_candidate.verify_candidate(self.bundle)
        self.assertEqual(twin.read_bytes(), (self.pristine / "before/chart.svg").read_bytes())

    def test_package_source_drift_cannot_validate_original_wheel(self):
        checkout = self.work / "wheel-source"
        shutil.copytree(ROOT / "ops_pipeline", checkout / "ops_pipeline", ignore=shutil.ignore_patterns("__pycache__"))
        for name in ("pyproject.toml", "LICENSE"):
            shutil.copyfile(ROOT / name, checkout / name)
        with patch.object(release_candidate.build_wheel, "ROOT", checkout):
            self.assertEqual(release_candidate.verify_candidate(self.bundle), self.built)
            module = checkout / "ops_pipeline/__init__.py"
            module.write_bytes(module.read_bytes() + b"\n# Harmless source revision used by this regression test.\n")
            with self.assertRaises(ValueError, msg="SOURCE_WHEEL_BINDING"):
                release_candidate.verify_candidate(self.bundle)
