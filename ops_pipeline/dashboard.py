"""Offline snapshot and loopback viewer. The sole database operation is core.report."""

import errno
import html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import tempfile

from . import core

METRICS = (
    ("orders", "Orders"),
    ("units", "Units ordered"),
    ("gross_cents", "Order value (USD cents)"),
    ("anomalies", "Reconciliation alerts"),
)
CODES = (("PRICE_MISMATCH", "Price mismatch"), ("MISSING_PRICE", "Missing price"))
STOCK_METRICS = (
    ("tracked_skus", "SKUs with inventory snapshots"),
    ("on_hand_units", "Units on hand across latest snapshots"),
    ("exceptions", "Inventory alerts"),
)
STOCK_CODES = (("OUT_OF_STOCK", "Out of stock"), ("LOW_STOCK", "Low stock"),
               ("MISSING_INVENTORY", "Missing inventory"))
RETURN_METRICS = (
    ("recognized_return_units", "Recognized return units"),
    ("recognized_return_cents", "Recognized returns at order price (USD cents)"),
    ("net_units", "Ordered units less recognized returns"),
    ("net_cents", "Order value less recognized returns (USD cents)"),
    ("exception_orders", "Orders with return exceptions"),
)
RETURN_CODES = (("RETURN_EXCEEDS_ORDER", "Exceeds order"), ("RETURN_ORDER_MISSING", "Order missing"))
ALERT_LABELS = {
    "PRICE_MISMATCH": "Price: unit price mismatch",
    "MISSING_PRICE": "Price: missing catalog price",
    "OUT_OF_STOCK": "Inventory: out of stock",
    "LOW_STOCK": "Inventory: low stock",
    "MISSING_INVENTORY": "Inventory: missing snapshot",
    "RETURN_EXCEEDS_ORDER": "Returns: quantity exceeds order",
    "RETURN_ORDER_MISSING": "Returns: missing order",
}
FILES = {"index.html": "text/html", "chart.svg": "image/svg+xml", "report.json": "application/json"}
CSP = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"
CSS = """
:root{font:100%/1.5 system-ui,sans-serif;color:#182e38;background:#f6f8f7}
main{max-width:54rem;margin:auto;padding:1.6rem}h1,h2{line-height:1.2}
h1{font-size:2.5rem}h2{margin-top:2rem}dl{display:flex;flex-wrap:wrap;gap:1rem}
dl div{min-width:9rem;padding:.6rem 1rem;border-top:3px solid #236756;background:white}
dd{font-size:1.65rem;margin:0;font-variant-numeric:tabular-nums}
svg{display:block;background:white;width:100%;max-width:35rem;height:auto}
table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}
th,td{padding:.4rem;text-align:left;border-bottom:1px solid #c0cfca}
section{min-width:0}caption{text-align:left;font-weight:bold;padding:.5rem 0}
*{box-sizing:border-box}
main{max-width:68rem;padding:clamp(.75rem,3vw,2rem)}
dl{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(12rem,100%),1fr))}
dl div{min-width:0}dd,td{overflow-wrap:anywhere}
fieldset{min-inline-size:0;margin:2rem 0 1rem;border:1px solid #80968d;padding:.75rem 1rem 1rem}
legend{padding:0 .4rem;font-size:1.25rem;font-weight:bold}
#filter-scope{margin:.1rem 0 .75rem}
.filter-options{display:flex;flex-wrap:wrap;gap:.45rem}
.filter{display:inline-flex;align-items:center;gap:.3rem;background:white;border:1px solid #82978d;
  border-radius:.3rem;padding:0 .55rem}
.filter input{margin:0;accent-color:#16533e}
.filter label{padding:.4rem 0;cursor:pointer}
.filter input:checked + label{color:#143d30;font-weight:bold;text-decoration:underline;text-underline-offset:3px}
:focus-visible{outline:3px solid #964200;outline-offset:2px}
[data-empty-for]{display:none;font-weight:bold}
.table-scroll,.chart-scroll{max-width:100%;overflow-x:auto}
.chart-scroll svg{min-width:25rem}
td,th{vertical-align:top}tbody tr:nth-child(odd){background:#f0f4f1}
td[data-field="code"]{white-space:nowrap}
summary{cursor:pointer;color:#164f40;font-weight:bold;text-underline-offset:3px;text-decoration:underline}
details{margin:.2rem 0}details p{min-width:min(16rem,60vw);max-width:28rem;margin:.4rem 0;font-size:.94rem}
@media(max-width:35rem){td,th{padding:.35rem}fieldset{padding:.5rem}.filter-options{gap:.3rem}}
""".strip()


def _counts(alerts, codes):
    counts = {code: 0 for code, _ in codes}
    for alert in alerts:
        counts[alert["code"]] += 1
    return counts


def _bars(codes, counts, scale):
    bars = []
    for row, (code, label) in enumerate(codes):
        count = counts[code]
        y = 12 + row * 36
        width = 200 * count // scale
        bars.append(
            f'<g data-code="{code}" data-count="{count}">'
            f'<text x="8" y="{y + 16}">{label}</text>'
            f'<rect x="142" y="{y}" width="{width}" height="19" fill="#236756" />'
            f'<text x="352" y="{y + 16}">{count}</text></g>'
        )
    return "".join(bars)


def chart(alerts, inventory=None, returns=None):
    orders = _counts(alerts, CODES)
    if inventory is None and returns is None:
        height = 84
        title = "Orders by reconciliation alert"
        body = _bars(CODES, orders, max(1, *orders.values()))
    else:
        groups = [("orders", "Orders with a price alert", CODES, orders)]
        titles = ["Orders by price alert"]
        if inventory is not None:
            groups.append(("inventory", "SKUs with an inventory alert", STOCK_CODES,
                           _counts(inventory["alerts"], STOCK_CODES)))
            titles.append("SKUs by inventory alert")
        if returns is not None:
            groups.append(("returns", "Orders with a return exception", RETURN_CODES,
                           _counts(returns["alerts"], RETURN_CODES)))
            titles.append("orders by return exception")
        scale = max(1, max(max(counts.values()) for _, _, _, counts in groups))
        title = " and ".join(titles)
        y = 20
        sections = []
        for series, heading, codes, counts in groups:
            sections.append(
                f'<text x="8" y="{y}" font-weight="bold">{heading}</text>'
                f'<g data-series="{series}" transform="translate(0 {y})">'
                + _bars(codes, counts, scale) + '</g>'
            )
            height = y + 36 * len(codes) + 22
            y = height + 12
        body = "".join(sections)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 520 {height}" '
        'role="img" aria-labelledby="chart-title"><title id="chart-title">'
        + title + "</title>" + body + "</svg>"
    )


def metric_cards(kpis, metrics):
    cards = []
    for key, label in metrics:
        value = str(kpis[key])
        cards.append(f'<div><dt>{label}</dt><dd data-kpi="{key}">{value}</dd></div>')
    return "".join(cards)


def explanation(alert):
    code = alert["code"]
    if code == "PRICE_MISMATCH":
        observed, expected = alert["observed_cents"], alert["expected_cents"]
        direction = "above" if observed > expected else "below"
        return (f"The recorded unit price is {observed} USD cents. It is {abs(observed - expected)} cents "
                f"{direction} the catalog price of {expected} USD cents.")
    if code == "MISSING_PRICE":
        return (f"The recorded unit price is {alert['observed_cents']} USD cents. "
                "The catalog price is unknown, so a price difference cannot be calculated.")
    if code == "MISSING_INVENTORY":
        return "This ordered SKU has no inventory snapshot. Its on-hand quantity and reorder point are unknown."
    if code in ("OUT_OF_STOCK", "LOW_STOCK"):
        on_hand, threshold = alert["on_hand"], alert["reorder_point"]
        text = (f"The {alert['as_of']} snapshot records {on_hand} units on hand "
                f"and a reorder point of {threshold}.")
        if code == "LOW_STOCK":
            return text + f" The shortfall is {threshold - on_hand}."
        return text + " No units were on hand at that observation."
    returned = alert["returned_units"]
    if code == "RETURN_ORDER_MISSING":
        return (f"Reported return quantity is {returned}. No matching order is available, so the ordered "
                "quantity is unknown. The whole group is excluded from recognized returns.")
    ordered = alert["ordered_units"]
    return (f"Reported return quantity is {returned} against an ordered quantity of {ordered}. "
            f"The excess is {returned - ordered}. The whole group is excluded from recognized returns.")


def alert_rows(alerts, fields, empty_text):
    rows = []
    for alert in alerts:
        code = alert["code"]
        record_id = html.escape(str(alert[fields[0]]))
        summary = f"Evidence for {record_id}"
        detail = (f'<details><summary aria-label="{summary} — {ALERT_LABELS[code]}">{summary}</summary>'
                  f'<p>{html.escape(explanation(alert))}</p></details>')
        cells = []
        for key in fields:
            value = alert[key]
            shown = "Unavailable" if value is None else html.escape(str(value))
            cells.append(f'<td data-field="{key}">{shown}{detail if key == fields[0] else ""}</td>')
        rows.append(f'<tr data-alert-code="{code}" data-record-id="{record_id}">' + "".join(cells) + "</tr>")
    if not rows:
        return f'<tr class="all-empty"><td colspan="{len(fields)}">{empty_text}</td></tr>'
    return "".join(rows)


def alert_filters(groups):
    """Construct one labeled radio group and the CSS for its applicable codes."""
    total = sum(len(alerts) for _, alerts, _ in groups)
    options = [("all", "All alerts", total)]
    rules = []
    empty = {}
    for source, alerts, codes in groups:
        counts = _counts(alerts, codes)
        empty[source] = ""
        for code, _ in codes:
            label = ALERT_LABELS[code]
            count = counts[code]
            options.append((code, label, count))
            scope = f'#alert-filters:has(#filter-{code}:checked) ~ #evidence'
            rules.append(
                f'{scope} [data-evidence-source]:not([data-evidence-source="{source}"]),'
                f'{scope} [data-alert-code]:not([data-alert-code="{code}"]),'
                f'{scope} .all-empty{{display:none}}'
            )
            if not count:
                empty[source] += f'<p data-empty-for="{code}">No matching alerts for {label.lower()}.</p>'
                rules.append(f'{scope} [data-empty-for="{code}"]{{display:block}}')
    controls = []
    for value, label, count in options:
        checked = ' checked="checked"' if value == "all" else ""
        controls.append(
            f'<span class="filter"><input type="radio" name="alert-filter" id="filter-{value}" '
            f'value="{value}" aria-controls="evidence"{checked} />'
            f'<label for="filter-{value}" data-count="{count}">{label} ({count})</label></span>'
        )
    fieldset = (
        '<fieldset id="alert-filters" aria-describedby="filter-scope"><legend>Filter alert evidence</legend>'
        '<p id="filter-scope">Filters apply to the evidence tables. Totals and chart counts cover the full warehouse.</p>'
        '<div class="filter-options">' + "".join(controls) + '</div></fieldset>'
    )
    return fieldset, "".join(rules), empty


def evidence_table(source, caption, columns, rows, empty):
    headers = "".join(f'<th scope="col">{label}</th>' for label in columns)
    return (f'<div data-evidence-source="{source}"><div class="table-scroll" tabindex="0" role="region" '
            f'aria-label="{caption}"><table><caption>{caption}</caption><thead><tr>{headers}</tr></thead>'
            f'<tbody>{rows}</tbody></table></div>{empty}</div>')


def inventory_section(inventory, empty=""):
    cards = metric_cards(inventory["kpis"], STOCK_METRICS)
    fields = ("sku", "as_of", "code", "on_hand", "reorder_point")
    rows = alert_rows(inventory["alerts"], fields, "No inventory alerts.")
    table = evidence_table("inventory", "Inventory alerts from the latest snapshot for each SKU",
                           ("SKU", "As of", "Alert", "On hand", "Reorder point"), rows, empty)
    return '<section id="inventory"><h2>Inventory</h2><dl>' + cards + '</dl>' + table + '</section>'


def returns_section(returns, empty=""):
    cards = metric_cards(returns["kpis"], RETURN_METRICS)
    fields = ("order_id", "code", "returned_units", "ordered_units")
    rows = alert_rows(returns["alerts"], fields, "No return exceptions.")
    table = evidence_table("returns", "Return exceptions excluded from recognized totals",
                           ("Order", "Exception", "Returned units", "Ordered units"), rows, empty)
    return '<section id="returns"><h2>Returns</h2><dl>' + cards + '</dl>' + table + '</section>'


def render(report):
    cards = metric_cards(report["kpis"], METRICS)
    inventory, returns = report.get("inventory"), report.get("returns")
    groups = [("prices", report["alerts"], CODES)]
    if inventory is not None:
        groups.append(("inventory", inventory["alerts"], STOCK_CODES))
    if returns is not None:
        groups.append(("returns", returns["alerts"], RETURN_CODES))
    filters, rules, empty = alert_filters(groups)
    svg = chart(report["alerts"], inventory, returns)
    rows = alert_rows(report["alerts"], ("order_id", "code", "observed_cents", "expected_cents"),
                      "No reconciliation alerts.")
    prices = evidence_table("prices", "Order price alerts: recorded and catalog unit prices in USD cents",
                            ("Order", "Alert", "Recorded", "Catalog"), rows, empty["prices"])
    stock = "" if inventory is None else inventory_section(inventory, empty["inventory"])
    returns_html = "" if returns is None else returns_section(returns, empty["returns"])
    page = (
        '<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8" />'
        '<meta name="viewport" content="width=device-width,initial-scale=1" />'
        f'<meta http-equiv="Content-Security-Policy" content="{CSP}" />'
        f'<title>Operations dashboard</title><style>{CSS}{rules}</style></head>'
        '<body><main><h1>Operations dashboard</h1><dl>' + cards + '</dl>'
        '<section><h2>Warehouse alerts</h2><div class="chart-scroll" tabindex="0" role="region" '
        'aria-label="Chart of warehouse alerts">' + svg + '</div></section>' + filters +
        '<div id="evidence">' + prices + stock + returns_html + '</div></main></body></html>\n'
    )
    raw = json.dumps(report, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n"
    return {"index.html": page.encode(), "chart.svg": (svg + "\n").encode(), "report.json": raw.encode()}


def export(db, directory):
    """Publish one complete snapshot. An identical re-export is a verified no-op."""
    parts = render(core.report(db))
    directory = Path(directory)
    if directory.is_symlink():
        raise ValueError("Use a real directory for the snapshot.")
    directory.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory.parent) as tmp:
        stage = Path(tmp) / "completed"
        stage.mkdir()
        for name, data in parts.items():
            (stage / name).write_bytes(data)
        try:
            stage.rename(directory)
        except OSError as exc:
            if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                raise
            if not directory.is_dir() or {p.name for p in directory.iterdir()} != parts.keys():
                raise ValueError("Snapshot target already contains other files.") from exc
            for name, data in parts.items():
                candidate = directory / name
                if candidate.is_symlink() or not candidate.is_file() or candidate.read_bytes() != data:
                    raise ValueError("Snapshot differs. Choose a fresh export directory.") from exc


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.respond(True)

    def do_HEAD(self):
        self.respond(False)

    def respond(self, body):
        port = self.server.server_port
        hosts = {f"localhost:{port}", f"127.0.0.1:{port}"}
        if port == 80:
            hosts.update({"localhost", "127.0.0.1"})
        host_headers = self.headers.get_all("Host", [])
        if len(host_headers) != 1 or host_headers[0] not in hosts:
            self.send_error(403)
            return
        routes = {"/": "index.html", **{"/" + name: name for name in FILES}}
        name = routes.get(self.path)
        if name is None:
            self.send_error(404)
            return
        try:
            data = render(core.report(self.server.db))[name]
        except (ValueError, OSError, sqlite3.Error):
            self.send_error(503, "Snapshot unavailable")
            return
        self.send_response(200)
        self.send_header("Content-Type", FILES[name] + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Security-Policy", CSP + "; frame-ancestors 'none'")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if body:
            self.wfile.write(data)

    def log_message(self, format, *args):
        # Requests never enter the database or operator-facing logs.
        pass


class LoopbackServer(ThreadingHTTPServer):
    def get_request(self):
        sock, address = super().get_request()
        sock.settimeout(5)
        return sock, address


def make_server(db, port):
    if not 0 <= port <= 65535:
        raise ValueError("Port must be between 0 and 65535.")
    core.report(db)
    server = LoopbackServer(("127.0.0.1", port), Handler)
    server.db = Path(db)
    return server


def serve(args):
    with make_server(args.db, args.port) as server:
        print(f"http://127.0.0.1:{server.server_port}/", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


def register(subparsers):
    snap = subparsers.add_parser("snapshot", help="Export a consistent HTML, SVG and JSON snapshot.")
    snap.add_argument("--db", required=True, type=Path)
    snap.add_argument("--out", required=True, type=Path)
    snap.set_defaults(handler=lambda args: export(args.db, args.out))
    view = subparsers.add_parser("serve", help="View live read-only reports on loopback.")
    view.add_argument("--db", required=True, type=Path)
    view.add_argument("--port", default=8000, type=int)
    view.set_defaults(handler=serve)
