"""Offline oracles for the alert explorer's native controls and evidence."""

import http.client
import json
from pathlib import Path
import re
import tempfile
import threading
import unittest
import xml.etree.ElementTree as ET

from ops_pipeline import core, dashboard


ROOT = Path(__file__).resolve().parents[1]
FIX = ROOT / "fixtures"
PRICE = ("PRICE_MISMATCH", "MISSING_PRICE")
STOCK = ("OUT_OF_STOCK", "LOW_STOCK", "MISSING_INVENTORY")
RETURNS = ("RETURN_EXCEEDS_ORDER", "RETURN_ORDER_MISSING")
CODES = PRICE + STOCK + RETURNS
RECORDS = {
    "PRICE_MISMATCH": ("O-002", "PRICE_MISMATCH", "800", "750"),
    "MISSING_PRICE": ("O-003", "MISSING_PRICE", "600", "Unavailable"),
    "OUT_OF_STOCK": ("SKU-A", "2026-12-02", "OUT_OF_STOCK", "0", "2"),
    "LOW_STOCK": ("SKU-B", "2026-12-02", "LOW_STOCK", "2", "3"),
    "MISSING_INVENTORY": ("SKU-C", "Unavailable", "MISSING_INVENTORY", "Unavailable", "Unavailable"),
    "RETURN_EXCEEDS_ORDER": ("O-003", "RETURN_EXCEEDS_ORDER", "2", "1"),
    "RETURN_ORDER_MISSING": ("O-404", "RETURN_ORDER_MISSING", "1", "Unavailable"),
}
CARDS = {"orders": "3", "units": "5", "gross_cents": "4200", "anomalies": "2", "tracked_skus": "3",
         "on_hand_units": "5", "exceptions": "3", "recognized_return_units": "3",
         "recognized_return_cents": "2600", "net_units": "2", "net_cents": "1600", "exception_orders": "2"}
SVG = "{http://www.w3.org/2000/svg}"


class ExplorerTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.db = self.work / "operations.db"
        names = {"orders": "orders.csv", "prices": "prices.json", "inventory": "inventory.csv", "returns": "returns.csv"}
        feeds = {role: (FIX / name).read_bytes() for role, name in names.items()}
        self.private_id = "private-test-batch-721"
        self.receipt = core.ingest_batch(self.db, self.private_id, feeds)

    def page(self, db=None):
        emitted = dashboard.render(core.report(db or self.db))
        return ET.fromstring(emitted["index.html"])

    def test_local_export_live_equivalence_and_read_isolation(self):
        before = self.db.read_bytes()
        dest = self.work / "snapshot"
        dashboard.export(self.db, dest)
        files = {f.name: f.read_bytes() for f in dest.iterdir()}
        self.assertEqual(set(files), {"index.html", "chart.svg", "report.json"})
        with dashboard.make_server(self.db, 0) as server:
            self.assertEqual(server.server_address[0], "127.0.0.1")
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
            thread.start()
            try:
                for route, name in [("/", "index.html"), ("/index.html", "index.html"),
                                    ("/chart.svg", "chart.svg"), ("/report.json", "report.json")]:
                    conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                    try:
                        conn.request("GET", route)
                        response = conn.getresponse()
                        self.assertEqual(response.status, 200)
                        self.assertEqual(response.read(), files[name])
                    finally:
                        conn.close()
            finally:
                server.shutdown()
                thread.join(timeout=5)
                self.assertFalse(thread.is_alive())
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(core.batch_receipt(self.db, self.private_id), self.receipt)
        for data in files.values():
            for private in (self.private_id, *self.receipt["sha256"].values(), str(self.work)):
                self.assertNotIn(private.encode(), data)
        doc = ET.fromstring(files["index.html"])
        for node in doc.iter():
            self.assertNotIn(node.tag.split("}")[-1], {"script", "iframe", "form", "link", "object", "embed"})
            self.assertFalse(any(a.startswith("on") or a in ("href", "src", "action") for a in node.attrib))
        style = doc.findtext(".//style").lower()
        self.assertNotRegex(style, r"@import|url\s*\(")
        data = json.loads(files["report.json"])
        self.assertEqual(set(data), {"kpis", "alerts", "inventory", "returns"})
        self.assertEqual({e.get("data-kpi"): e.text for e in doc.iter("dd") if e.get("data-kpi")}, CARDS)
        bars = ET.fromstring(files["chart.svg"])
        self.assertEqual(ET.tostring(doc.find(".//" + SVG + "svg")), ET.tostring(bars))
        self.assertEqual({bar.get("data-code"): bar.get("data-count") for bar in bars.iter(SVG + "g")
                          if "data-code" in bar.attrib}, dict.fromkeys(CODES, "1"))

    def controls(self, doc):
        fieldset = doc.find(".//fieldset[@id='alert-filters']")
        self.assertIsNotNone(fieldset, "CONTROL_GROUP")
        return fieldset, list(fieldset.iter("input")), list(fieldset.iter("label"))

    def test_native_filter_group_and_independent_counts(self):
        doc = self.page()
        group, radios, labels = self.controls(doc)
        self.assertTrue(group.findtext("legend", "").strip(), "CONTROL_GROUP")
        ids = {node.get("id") for node in doc.iter() if node.get("id")}
        self.assertEqual(len(ids), sum("id" in node.attrib for node in doc.iter()))
        expected = {"all": 7, **dict.fromkeys(CODES, 1)}
        self.assertEqual([r.get("value") for r in radios], list(expected), "APPLICABLE_MODES")
        self.assertEqual([r.get("value") for r in radios if "checked" in r.attrib], ["all"], "DEFAULT_ALL")
        self.assertEqual({r.get("name") for r in radios}, {"alert-filter"})
        label_by_id = {lab.get("for"): lab for lab in labels}
        self.assertEqual(set(label_by_id), {r.get("id") for r in radios})
        for r in radios:
            self.assertEqual(r.get("type"), "radio")
            self.assertEqual(r.get("aria-controls"), "evidence")
            self.assertFalse({"disabled", "hidden"} & r.attrib.keys())
            mode = r.get("value")
            self.assertEqual(r.get("id"), "filter-" + mode)
            label = label_by_id["filter-" + mode]
            self.assertEqual(label.get("data-count"), str(expected[mode]), "FACET_COUNTS")
            self.assertRegex(" ".join(label.itertext()), rf"\b{expected[mode]}\b", "VISIBLE_COUNTS")
            self.assertRegex(" ".join(label.itertext()), r"[a-zA-Z]", "VISIBLE_COUNTS")

    def test_rows_link_to_native_record_specific_details(self):
        doc = self.page()
        evidence = doc.find(".//*[@id='evidence']")
        self.assertIsNotNone(evidence)
        rows = list(evidence.findall(".//tr[@data-alert-code]"))
        self.assertEqual([row.get("data-alert-code") for row in rows], list(CODES), "ROW_CODE")
        explanations = {}
        for row in rows:
            code = row.get("data-alert-code")
            expected = RECORDS[code]
            self.assertEqual(row.get("data-record-id"), expected[0], "RECORD_ID")
            self.assertEqual(tuple(cell.text for cell in row.findall("td")), expected, "SOURCE_FIELDS")
            detail = row.find(".//details")
            self.assertIsNotNone(detail, "NATIVE_DISCLOSURE")
            self.assertNotIn("open", detail.attrib, "NATIVE_DISCLOSURE")
            self.assertEqual(detail[0].tag, "summary")
            summary = " ".join(" ".join(detail[0].itertext()).split())
            self.assertIn(expected[0], summary, "RECORD_SUMMARY")
            accessible_name = detail[0].get("aria-label", "").lower()
            domain = "price" if code in PRICE else "inventory" if code in STOCK else "return"
            self.assertIn(expected[0].lower(), accessible_name, "DISCLOSURE_NAME")
            self.assertIn(domain, accessible_name, "DISCLOSURE_NAME")
            self.assertTrue(detail.findtext("p", "").strip(), "DRILL_EVIDENCE")
            explanations[code] = " ".join(detail.find("p").itertext()).lower()
        self.assertEqual(len(set(explanations.values())), len(CODES), "DRILL_EVIDENCE")
        self.check_evidence_words(explanations)

    def test_optional_domains_and_empty_filter_counts(self):
        # Use a real clean order with a matching zero-cent catalog price. All
        # enabled domains have both zero-count and/or absent-domain controls.
        only = self.work / "clean.csv"
        only.write_text("order_id,sku,quantity,unit_cents\nZZ,ITEM,1,0\n")
        prices = self.work / "prices.json"
        prices.write_text('[{"sku":"ITEM","unit_cents":0}]')
        stores = self.work / "stock.csv"
        stores.write_text("sku,as_of,on_hand,reorder_point\nITEM,2026-12-01,9,3\n")
        returns = self.work / "returns.csv"
        returns.write_text("return_id,order_id,quantity\nY,ZZ,1\n")
        for v, inventory, events, codes in ((1, None, None, PRICE), (2, stores, None, PRICE + STOCK),
                                             (3, None, returns, PRICE + RETURNS), (4, stores, returns, CODES)):
            with self.subTest(version=v):
                db = self.work / f"legacy-{v}.db"
                core.ingest(db, only, prices, inventory, events)
                doc = self.page(db)
                _, radios, labels = self.controls(doc)
                self.assertEqual([r.get("value") for r in radios], ["all", *codes], "APPLICABLE_MODES")
                self.assertEqual([lab.get("data-count") for lab in labels], ["0"] * len(radios), "ZERO_FACET")
                self.assertEqual({p.get("data-empty-for") for p in doc.findall(".//p[@data-empty-for]")},
                                 set(codes), "ZERO_MESSAGE")
                self.assertFalse(doc.findall(".//tr[@data-alert-code]"))
                self.assert_visibility(doc, {}, codes)

    def test_nonuniform_counts_reflect_rows(self):
        more = self.work / "extra.csv"
        more.write_text("order_id,sku,quantity,unit_cents\nZ-001,SKU-B,1,0\nZ-002,SKU-B,1,750\n")
        core.ingest(self.db, more, FIX / "prices.json")
        doc = self.page()
        _, _, labels = self.controls(doc)
        counts = {lab.get("for"): lab.get("data-count") for lab in labels}
        self.assertEqual(counts, {"filter-all": "8", **{"filter-" + code: "2" if code == "PRICE_MISMATCH" else "1"
                                                       for code in CODES}}, "FACET_COUNTS")
        rows = doc.findall(".//tr[@data-alert-code='PRICE_MISMATCH']")
        self.assertEqual([r.get("data-record-id") for r in rows], ["O-002", "Z-001"])
        self.assertEqual([cell.text for cell in rows[1].findall("td")], ["Z-001", "PRICE_MISMATCH", "0", "750"])

    def check_evidence_words(self, evidence):
        # A record-specific explanation must distinguish a missing reference
        # from a measured zero and a withheld return from recognized revenue.
        required = {
            "PRICE_MISMATCH": (r"\b800\b", r"\b750\b", r"\b50\b", r"above", r"catalog|reference"),
            "MISSING_PRICE": (r"\b600\b", r"unknown|missing|unavailable|no |absent|without"),
            "OUT_OF_STOCK": (r"\b0\b|\bzero\b", r"2026-12-02"),
            "LOW_STOCK": (r"\b2\b", r"\b3\b", r"shortfall|below|less"),
            "MISSING_INVENTORY": (r"snapshot", r"unknown|missing|unavailable|no |absent|without"),
            "RETURN_EXCEEDS_ORDER": (r"\b2\b", r"\b1\b", r"withheld|excluded|not recognized|unrecognized"),
            "RETURN_ORDER_MISSING": (r"unknown|missing|unavailable|no |absent|without", r"order",
                                     r"withheld|excluded|not recognized|unrecognized"),
        }
        for code, checks in required.items():
            for term in checks:
                self.assertRegex(evidence[code], term, f"DRILL_EVIDENCE {code}")

    def test_rendered_selector_wiring_all_and_each_code(self):
        doc = self.page()
        self.assert_visibility(doc, {code: [RECORDS[code][0]] for code in CODES}, CODES)

    def assert_visibility(self, doc, records, codes):
        """Resolve this dashboard's limited display selectors against the exported tree."""
        group, radios, _ = self.controls(doc)
        evidence = doc.find(".//*[@id='evidence']")
        parents = {child: parent for parent in doc.iter() for child in parent}
        self.assertIs(parents.get(group), parents.get(evidence), "FILTER_SIBLING")
        siblings = list(parents[group])
        self.assertLess(siblings.index(group), siblings.index(evidence), "FILTER_SIBLING")
        style = doc.findtext(".//style")
        rules = []
        # Each dynamic selector has one scope, one control and one target.
        scope = r"#alert-filters:has\(#(filter-[\w-]+):checked\)\s*~\s*#evidence\s+(.+)"
        for head, body in re.findall(r"([^{}]+)\{([^{}]*)\}", style):
            display = re.search(r"(?:^|;)\s*display\s*:\s*(none|block)\s*(?:;|$)", body)
            if display is None:
                continue
            for selector in head.split(","):
                selector = selector.strip()
                if selector == "[data-empty-for]":
                    rules.append((None, selector, display[1]))
                if selector.startswith("#alert-filters"):
                    match = re.fullmatch(scope, selector)
                    self.assertIsNotNone(match, "FILTER_SELECTOR")
                    rules.append((match[1], match[2], display[1]))
        self.assertEqual({key for key, _, _ in rules if key}, {"filter-" + code for code in codes},
                         "FILTER_SELECTOR")

        def matches(node, selector):
            if selector == ".all-empty":
                return "all-empty" in node.get("class", "").split()
            if selector == "[data-empty-for]":
                return "data-empty-for" in node.attrib
            negative = re.fullmatch(r'\[([\w-]+)\]:not\(\[([\w-]+)="([^"]+)"\]\)', selector)
            if negative:
                return negative[1] in node.attrib and node.get(negative[2]) != negative[3]
            equals = re.fullmatch(r'\[([\w-]+)="([^"]+)"\]', selector)
            self.assertIsNotNone(equals, "FILTER_SELECTOR")
            return node.get(equals[1]) == equals[2]

        def visible(node, hidden):
            while node is not None:
                if node in hidden:
                    return False
                node = parents.get(node)
            return True

        for radio in radios:
            mode = radio.get("value")
            hidden = set()
            for key, target, display in rules:
                if key is not None and key != radio.get("id"):
                    continue
                for element in evidence.iter():
                    if matches(element, target):
                        if display == "none":
                            hidden.add(element)
                        else:
                            hidden.discard(element)
            shown_rows = [(tr.get("data-alert-code"), tr.get("data-record-id"))
                          for tr in evidence.findall(".//tr[@data-alert-code]") if visible(tr, hidden)]
            expected = [(code, ident) for code in codes for ident in records.get(code, [])
                        if mode in ("all", code)]
            self.assertEqual(shown_rows, expected, "FILTER_ROWS")
            empty = [p.get("data-empty-for") for p in evidence.findall(".//p[@data-empty-for]") if visible(p, hidden)]
            self.assertEqual(empty, [mode] if mode != "all" and not records.get(mode) else [], "FILTER_EMPTY")
            containers = {d.get("data-evidence-source") for d in evidence.findall(".//*[@data-evidence-source]")
                          if visible(d, hidden)}
            source = {**dict.fromkeys(PRICE, "prices"), **dict.fromkeys(STOCK, "inventory"),
                      **dict.fromkeys(RETURNS, "returns")}
            self.assertEqual(containers, {source[c] for c in codes if mode in ("all", c)}, "FILTER_TABLES")
            self.assertTrue(all(visible(n, hidden) for n in doc.iter("dd")), "SCOPE_TOTALS")
            self.assertTrue(visible(doc.find(".//" + SVG + "svg"), hidden), "SCOPE_TOTALS")

    def test_zero_filter_shows_only_its_explanation(self):
        only = self.work / "valid.csv"
        only.write_text("order_id,sku,quantity,unit_cents\nZERO,SKU-A,1,1000\n")
        db = self.work / "prices.sqlite"
        core.ingest(db, only, FIX / "prices.json")
        self.assert_visibility(self.page(db), {}, PRICE)
