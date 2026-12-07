import copy
import http.client
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
import xml.etree.ElementTree as ET

from ops_pipeline import core, dashboard

ROOT = Path(__file__).resolve().parents[1]
EXPECTED = {
    "kpis": {"orders": 3, "units": 5, "gross_cents": 4200, "anomalies": 2},
    "alerts": [
        {"order_id": "O-002", "code": "PRICE_MISMATCH", "observed_cents": 800, "expected_cents": 750},
        {"order_id": "O-003", "code": "MISSING_PRICE", "observed_cents": 600, "expected_cents": None},
    ],
}
SVG = "{http://www.w3.org/2000/svg}"


class DashboardTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.db = self.work / "operations.db"
        self.orders = ROOT / "fixtures/orders.csv"
        self.prices = ROOT / "fixtures/prices.json"
        core.ingest(self.db, self.orders, self.prices)

    def test_snapshot_content(self):
        before = self.db.read_bytes()
        dest = self.work / "snapshot"
        command = [sys.executable, "-m", "ops_pipeline", "snapshot",
                   "--db", str(self.db), "--out", str(dest)]
        subprocess.run(command, cwd=ROOT, check=True, capture_output=True, timeout=30)
        files = {p.name: p.read_bytes() for p in dest.iterdir()}
        self.assertEqual(set(files), {"index.html", "chart.svg", "report.json"})
        self.assertEqual(json.loads(files["report.json"]), EXPECTED)
        page = ET.fromstring(files["index.html"])
        cards = [(node.get("data-kpi"), node.text) for node in page.findall(".//dd")]
        self.assertEqual(cards, [(k, str(v)) for k, v in EXPECTED["kpis"].items()], "DOM_KPI")
        records = []
        for tr in page.findall(".//tbody/tr"):
            records.append({td.attrib["data-field"]: td.text for td in tr.findall("td")})
        self.assertEqual(records, [
            {"order_id": "O-002", "code": "PRICE_MISMATCH", "observed_cents": "800", "expected_cents": "750"},
            {"order_id": "O-003", "code": "MISSING_PRICE", "observed_cents": "600", "expected_cents": "Unavailable"},
        ])
        embedded = page.find(".//" + SVG + "svg")
        external = ET.fromstring(files["chart.svg"])
        self.assertEqual(ET.tostring(embedded), ET.tostring(external))
        self.assertEqual(self.bars(external), [("PRICE_MISMATCH", "1", "200", "1"),
                                               ("MISSING_PRICE", "1", "200", "1")])
        for element in page.iter():
            self.assertFalse({"src", "href", "action"} & element.attrib.keys())
            self.assertNotIn(element.tag, ("script", "iframe", "link"))
        dashboard.export(self.db, dest)
        self.assertEqual(files, {p.name: p.read_bytes() for p in dest.iterdir()})
        self.assertEqual(before, self.db.read_bytes())
        self.assertEqual(set(self.work.iterdir()), {self.db, dest})

    @staticmethod
    def bars(svg):
        return [(g.attrib["data-code"], g.attrib["data-count"], g.find(SVG + "rect").attrib["width"],
                 g.findall(SVG + "text")[-1].text) for g in svg.findall(SVG + "g")]

    def test_empty_report_and_chart_scaling(self):
        empty = {"kpis": dict.fromkeys(EXPECTED["kpis"], 0), "alerts": []}
        data = dashboard.render(empty)
        doc = ET.fromstring(data["index.html"])
        self.assertEqual(doc.find(".//tbody/tr/td").text, "No reconciliation alerts.")
        self.assertEqual(self.bars(ET.fromstring(data["chart.svg"])),
                         [("PRICE_MISMATCH", "0", "0", "0"), ("MISSING_PRICE", "0", "0", "0")])
        varied = copy.deepcopy(EXPECTED)
        varied["alerts"].append({**varied["alerts"][0], "order_id": "O-004"})
        varied["kpis"].update(orders=4, units=6, gross_cents=5000, anomalies=3)
        self.assertEqual(self.bars(ET.fromstring(dashboard.render(varied)["chart.svg"])),
                         [("PRICE_MISMATCH", "2", "200", "2"), ("MISSING_PRICE", "1", "100", "1")])

    def test_reject_export_over_other_files(self):
        dest = self.work / "keep"
        dest.mkdir()
        personal = dest / "file.txt"
        personal.write_text("keep")
        with self.assertRaises(ValueError):
            dashboard.export(self.db, dest)
        self.assertEqual([personal], list(dest.iterdir()))
        self.assertEqual(personal.read_text(), "keep")
        absent = self.work / "absent.db"
        cmd = [sys.executable, "-m", "ops_pipeline", "snapshot",
               "--db", str(absent), "--out", str(self.work / "refused")]
        result = subprocess.run(cmd, cwd=ROOT, capture_output=True, timeout=30)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(absent.exists())
        self.assertFalse((self.work / "refused").exists())

    def test_live_loopback_and_updates(self):
        before = self.db.read_bytes()
        with dashboard.make_server(self.db, 0) as server:
            self.assertEqual(server.server_address[0], "127.0.0.1")
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
            thread.start()

            def request(path, method="GET", headers=None):
                conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                try:
                    conn.request(method, path, headers=headers or {})
                    response = conn.getresponse()
                    return response.status, dict(response.getheaders()), response.read()
                finally:
                    conn.close()

            try:
                parts = dashboard.render(EXPECTED)
                for url, name in [("/", "index.html"), ("/index.html", "index.html"),
                                  ("/report.json", "report.json"), ("/chart.svg", "chart.svg")]:
                    status, hdr, body = request(url)
                    self.assertEqual((status, body), (200, parts[name]))
                    self.assertEqual(hdr["Content-Type"].split(";")[0], dashboard.FILES[name])
                    self.assertEqual(hdr["Cache-Control"], "no-store")
                self.assertEqual(request("/", "HEAD")[2], b"")
                for path in ("/operations.db", "/report.json?sql=select+1", "/other"):
                    self.assertEqual(request(path)[0], 404)
                self.assertEqual(request("/", headers={"Host": "other.invalid"})[0], 403)
                self.assertEqual(request("/report.json", "POST")[0], 501)
                self.assertEqual(before, self.db.read_bytes())

                late = self.work / "late-prices.json"
                late.write_text('[{"sku":"SKU-C","unit_cents":600}]\n')
                core.ingest(self.db, self.orders, late)
                wanted = copy.deepcopy(EXPECTED)
                wanted["alerts"].pop()
                wanted["kpis"]["anomalies"] = 1
                self.assertEqual(json.loads(request("/report.json")[2]), wanted)
            finally:
                server.shutdown()
                thread.join(timeout=5)
                self.assertFalse(thread.is_alive())
