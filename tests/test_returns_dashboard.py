"""Exercise complete return snapshots and the read-only live viewer."""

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
FIX = ROOT / "fixtures"
SVG = "{http://www.w3.org/2000/svg}"
EXPECTED = {
    "kpis": {"recognized_return_units": 3, "recognized_return_cents": 2600,
             "net_units": 2, "net_cents": 1600, "exception_orders": 2},
    "alerts": [
        {"order_id": "O-003", "code": "RETURN_EXCEEDS_ORDER", "returned_units": 2, "ordered_units": 1},
        {"order_id": "O-404", "code": "RETURN_ORDER_MISSING", "returned_units": 1, "ordered_units": None},
    ],
}


def return_bars(svg):
    group = svg.find(f"{SVG}g[@data-series='returns']")
    return [(bar.get("data-code"), bar.get("data-count"), bar.find(SVG + "rect").get("width"),
             bar.findall(SVG + "text")[-1].text) for bar in group.findall(SVG + "g")]


class ReturnsDashboardTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)

    def test_returns_snapshot(self):
        for stock in (False, True):
            db = self.work / ("four.sqlite" if stock else "three.sqlite")
            inventory = FIX / "inventory.csv" if stock else None
            core.ingest(db, FIX / "orders.csv", FIX / "prices.json", inventory=inventory, returns=FIX / "returns.csv")
            before = db.read_bytes()
            dest = self.work / db.stem
            command = [sys.executable, "-B", "-m", "ops_pipeline", "snapshot", "--db", str(db), "--out", str(dest)]
            subprocess.run(command, cwd=ROOT, capture_output=True, check=True, timeout=30)
            parts = {p.name: p.read_bytes() for p in dest.iterdir()}
            self.assertEqual(set(parts), {"index.html", "chart.svg", "report.json"})
            report = json.loads(parts["report.json"])
            self.assertEqual(report["returns"], EXPECTED)
            self.assertEqual("inventory" in report, stock)
            page = ET.fromstring(parts["index.html"])
            self.assertEqual(page.find(".//section[@id='inventory']") is not None, stock)
            section = page.find(".//section[@id='returns']")
            kpis = {item.attrib["data-kpi"]: item.text for item in section.findall(".//dd")}
            self.assertEqual(kpis, {k: str(v) for k, v in EXPECTED["kpis"].items()})
            rows = [{td.attrib["data-field"]: td.text for td in row.findall("td")}
                    for row in section.findall(".//tbody/tr")]
            self.assertEqual(rows, [
                {"order_id": "O-003", "code": "RETURN_EXCEEDS_ORDER", "returned_units": "2", "ordered_units": "1"},
                {"order_id": "O-404", "code": "RETURN_ORDER_MISSING", "returned_units": "1",
                 "ordered_units": "Unavailable"},
            ], "RETURN_DOM_EVIDENCE")
            svg = ET.fromstring(parts["chart.svg"])
            self.assertEqual(ET.tostring(page.find(".//" + SVG + "svg")), ET.tostring(svg))
            series = [g.attrib["data-series"] for g in svg.findall(SVG + "g")]
            self.assertEqual(series, ["orders", "inventory", "returns"] if stock else ["orders", "returns"])
            self.assertEqual(return_bars(svg), [
                ("RETURN_EXCEEDS_ORDER", "1", "200", "1"), ("RETURN_ORDER_MISSING", "1", "200", "1")])
            for element in page.iter():
                self.assertFalse({"src", "href", "action"} & element.attrib.keys())
                self.assertNotIn(element.tag, ("script", "iframe", "link"))
            dashboard.export(db, dest)
            self.assertEqual(parts, {p.name: p.read_bytes() for p in dest.iterdir()})
            self.assertEqual(before, db.read_bytes())

    def test_late_order_resolves_live_return(self):
        db = self.work / "live.sqlite"
        core.ingest(db, FIX / "orders.csv", FIX / "prices.json", returns=FIX / "returns.csv")

        def get(port, path):
            client = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                client.request("GET", path)
                response = client.getresponse()
                self.assertEqual(response.status, 200)
                return response.read()
            finally:
                client.close()

        with dashboard.make_server(db, 0) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
            thread.start()
            try:
                self.assertEqual(json.loads(get(server.server_port, "/report.json"))["returns"], EXPECTED)
                late = self.work / "late-order.csv"
                late.write_text("order_id,sku,quantity,unit_cents\nO-404,SKU-A,2,1000\n")
                core.ingest(db, late, FIX / "prices.json", inventory=FIX / "inventory.csv")
                before = db.read_bytes()
                live = json.loads(get(server.server_port, "/report.json"))
                self.assertIn("inventory", live)
                wanted = {"recognized_return_units": 4, "recognized_return_cents": 3600,
                          "net_units": 3, "net_cents": 2600, "exception_orders": 1}
                self.assertEqual(live["returns"], {"kpis": wanted, "alerts": EXPECTED["alerts"][:1]})
                page = ET.fromstring(get(server.server_port, "/"))
                kpis = page.findall(".//section[@id='returns']//dd")
                self.assertEqual({el.get("data-kpi"): el.text for el in kpis}, {k: str(v) for k, v in wanted.items()})
                svg = ET.fromstring(get(server.server_port, "/chart.svg"))
                self.assertEqual(ET.tostring(page.find(".//" + SVG + "svg")), ET.tostring(svg))
                self.assertEqual(return_bars(svg), [
                    ("RETURN_EXCEEDS_ORDER", "1", "200", "1"), ("RETURN_ORDER_MISSING", "0", "0", "0")])
                self.assertEqual(before, db.read_bytes())
            finally:
                server.shutdown()
                thread.join(timeout=5)
                self.assertFalse(thread.is_alive())
