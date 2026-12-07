"""Check published inventory evidence in JSON, HTML, SVG and loopback responses."""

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
STOCK = {
    "kpis": {"tracked_skus": 3, "on_hand_units": 5, "exceptions": 3},
    "alerts": [
        {"sku": "SKU-A", "as_of": "2026-12-02", "code": "OUT_OF_STOCK", "on_hand": 0, "reorder_point": 2},
        {"sku": "SKU-B", "as_of": "2026-12-02", "code": "LOW_STOCK", "on_hand": 2, "reorder_point": 3},
        {"sku": "SKU-C", "as_of": None, "code": "MISSING_INVENTORY", "on_hand": None, "reorder_point": None},
    ],
}


def bars(svg, series):
    group = svg.find(f"{SVG}g[@data-series='{series}']")
    return [
        (bar.get("data-code"), bar.get("data-count"), bar.find(SVG + "rect").get("width"),
         bar.findall(SVG + "text")[-1].text)
        for bar in group.findall(SVG + "g")
    ]


class StockDashboardTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.db = self.work / "warehouse.sqlite3"
        core.ingest(self.db, FIX / "orders.csv", FIX / "prices.json", FIX / "inventory.csv")

    def test_inventory_snapshot(self):
        before = self.db.read_bytes()
        out = self.work / "snapshot"
        cmd = [sys.executable, "-B", "-m", "ops_pipeline", "snapshot",
               "--db", str(self.db), "--out", str(out)]
        subprocess.run(cmd, cwd=ROOT, capture_output=True, check=True, timeout=30)
        parts = {p.name: p.read_bytes() for p in out.iterdir()}
        self.assertEqual(set(parts), {"index.html", "chart.svg", "report.json"})
        self.assertEqual(json.loads(parts["report.json"])["inventory"], STOCK)
        page = ET.fromstring(parts["index.html"])
        section = page.find(".//section[@id='inventory']")
        values = {dd.attrib["data-kpi"]: dd.text for dd in section.findall(".//dd")}
        self.assertEqual(values, {"tracked_skus": "3", "on_hand_units": "5", "exceptions": "3"})
        rows = [{td.attrib["data-field"]: td.text for td in row.findall("td")}
                for row in section.findall(".//tbody/tr")]
        self.assertEqual(rows, [
            {"sku": "SKU-A", "as_of": "2026-12-02", "code": "OUT_OF_STOCK", "on_hand": "0", "reorder_point": "2"},
            {"sku": "SKU-B", "as_of": "2026-12-02", "code": "LOW_STOCK", "on_hand": "2", "reorder_point": "3"},
            {"sku": "SKU-C", "as_of": "Unavailable", "code": "MISSING_INVENTORY",
             "on_hand": "Unavailable", "reorder_point": "Unavailable"},
        ], "INVENTORY_DOM_EVIDENCE")
        svg = ET.fromstring(parts["chart.svg"])
        self.assertEqual(ET.tostring(page.find(".//" + SVG + "svg")), ET.tostring(svg))
        self.assertEqual(bars(svg, "orders"), [
            ("PRICE_MISMATCH", "1", "200", "1"), ("MISSING_PRICE", "1", "200", "1")])
        self.assertEqual(bars(svg, "inventory"), [
            ("OUT_OF_STOCK", "1", "200", "1"), ("LOW_STOCK", "1", "200", "1"),
            ("MISSING_INVENTORY", "1", "200", "1")])
        dashboard.export(self.db, out)
        self.assertEqual(parts, {p.name: p.read_bytes() for p in out.iterdir()})
        self.assertEqual(before, self.db.read_bytes())

    def test_live_chart_moves_with_latest_stock(self):
        def get(port, path):
            client = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                client.request("GET", path)
                response = client.getresponse()
                self.assertEqual(response.status, 200)
                return response.read()
            finally:
                client.close()

        with dashboard.make_server(self.db, 0) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
            thread.start()
            try:
                self.assertEqual(json.loads(get(server.server_port, "/report.json"))["inventory"], STOCK)
                new = self.work / "new.csv"
                new.write_text("sku,as_of,on_hand,reorder_point\n"
                               "SKU-C,2026-12-03,4,2\nSKU-E,2026-12-03,1,2\n")
                core.ingest(self.db, FIX / "orders.csv", FIX / "prices.json", new)
                before_read = self.db.read_bytes()
                stock = json.loads(get(server.server_port, "/report.json"))["inventory"]
                self.assertEqual(stock["kpis"], {"tracked_skus": 5, "on_hand_units": 10, "exceptions": 3})
                self.assertEqual(stock["alerts"], [*STOCK["alerts"][:2], {
                    "sku": "SKU-E", "as_of": "2026-12-03", "code": "LOW_STOCK", "on_hand": 1, "reorder_point": 2
                }])
                svg = ET.fromstring(get(server.server_port, "/chart.svg"))
                self.assertEqual(bars(svg, "inventory"), [
                    ("OUT_OF_STOCK", "1", "100", "1"), ("LOW_STOCK", "2", "200", "2"),
                    ("MISSING_INVENTORY", "0", "0", "0")])
                page = ET.fromstring(get(server.server_port, "/"))
                self.assertEqual(ET.tostring(page.find(".//" + SVG + "svg")), ET.tostring(svg))
                self.assertEqual(page.find(".//dd[@data-kpi='on_hand_units']").text, "10")
                self.assertEqual(before_read, self.db.read_bytes())
            finally:
                server.shutdown()
                thread.join(timeout=5)
                self.assertFalse(thread.is_alive())
