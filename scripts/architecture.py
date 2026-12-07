"""Generate or check the architecture figure used in the repository README."""

import argparse
from dataclasses import dataclass
from html import escape
from pathlib import Path


TARGET = Path(__file__).resolve().parents[1] / "docs" / "architecture.svg"


@dataclass(frozen=True)
class Node:
    x: int
    y: int
    width: int
    height: int
    heading: str
    lines: tuple[str, ...]


NODES = {
    "feeds": Node(16, 16, 252, 141, "Four source feeds",
                  ("Orders, inventory", "and returns as CSV", "Prices as JSON")),
    "manifest": Node(292, 16, 252, 141, "Batch manifest",
                      ("Batch ID and expected", "SHA-256 hash for", "each feed")),
    "batch": Node(50, 192, 460, 105, "Batch runner",
                   ("run-batch once or schedule 1–60 ticks", "Verify the captured bytes against each hash.")),
    "warehouse": Node(50, 332, 460, 105, "SQLite warehouse",
                       ("One transaction commits facts and receipt.", "Same ID and hashes return that receipt.")),
    "report": Node(50, 472, 460, 105, "Read-only report",
                    ("One read transaction reconciles order prices,", "inventory and returns.")),
    "snapshot": Node(16, 612, 252, 141, "Static snapshot",
                      ("HTML dashboard", "SVG chart", "JSON report")),
    "viewer": Node(292, 612, 252, 141, "Loopback viewer",
                    ("127.0.0.1", "Reads committed data", "on each page request.")),
}

# Each link's x coordinate is a shared vertical port on its source and destination.
EDGES = (
    ("feeds", "batch", 142), ("manifest", "batch", 418),
    ("batch", "warehouse", 280), ("warehouse", "report", 280),
    ("report", "snapshot", 142), ("report", "viewer", 418),
)


def render() -> bytes:
    """Return the exact, standalone UTF-8 SVG; no runtime state enters the figure."""
    lines = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="560" height="769" viewBox="0 0 560 769"',
        '     role="img" aria-labelledby="diagram-title diagram-description">',
        '  <title id="diagram-title">Four-feed operations pipeline and analytical dashboard</title>',
        '  <desc id="diagram-description">The batch runner checks four feed hashes against a manifest.',
        '  A new batch commits the facts and its receipt together in SQLite. A read-only report',
        '  feeds an HTML, SVG and JSON snapshot or a viewer on 127.0.0.1.</desc>',
        '  <defs><marker id="arrow" viewBox="0 0 10 10" markerWidth="11" markerHeight="11"',
        '      refX="9" refY="5" markerUnits="userSpaceOnUse" orient="auto">',
        '    <path d="M1 1L9 5L1 9Z" fill="#4c665c"/>',
        '  </marker></defs>',
        '  <rect width="560" height="769" rx="13" fill="#f2f5f2"/>',
    ]
    for source, target, port in EDGES:
        start, end = NODES[source], NODES[target]
        lines.append(f'  <path id="edge-{source}-{target}" data-from="{source}" data-to="{target}"'
                     f' d="M{port} {start.y + start.height}V{end.y - 2}" fill="none"'
                     ' stroke="#4c665c" stroke-width="2.75" marker-end="url(#arrow)"/>')

    for key, node in NODES.items():
        dark = key == "warehouse"
        fill = "#175542" if dark else "#ffffff"
        border = "#175542" if dark else "#8ea69a"
        heading = "#ffffff" if dark else "#182f28"
        body = "#eff8f2" if dark else "#334b41"
        tx = node.x + 16
        lines.extend([
            f'  <g id="node-{key}" data-node="{key}" font-family="Arial, Liberation Sans, sans-serif">',
            f'    <rect x="{node.x}" y="{node.y}" width="{node.width}" height="{node.height}"'
            f' rx="9" fill="{fill}" stroke="{border}" stroke-width="1.5"/>',
            f'    <text x="{tx}" y="{node.y + 34}" font-size="25" font-weight="700"'
            f' fill="{heading}">{escape(node.heading)}</text>',
        ])
        for index, label in enumerate(node.lines):
            y = node.y + 64 + index * 25
            lines.append(f'    <text x="{tx}" y="{y}" font-size="20" fill="{body}">{escape(label)}</text>')
        lines.append('  </g>')
    lines.append('</svg>')
    return ("\n".join(lines) + "\n").encode("utf-8")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="verify the tracked SVG without writing")
    args = parser.parse_args(argv)
    svg = render()
    if args.check:
        if not TARGET.is_file() or TARGET.is_symlink() or TARGET.read_bytes() != svg:
            parser.exit(1, "Architecture SVG is missing or differs. Run scripts/architecture.py to regenerate it.\n")
        print("PASS — architecture SVG matches the generator")
    else:
        TARGET.parent.mkdir(parents=True, exist_ok=True)
        if TARGET.is_symlink():
            parser.exit(1, "The architecture SVG target must be a regular file.\n")
        TARGET.write_bytes(svg)
        print("Generated docs/architecture.svg")


if __name__ == "__main__":
    main()
