# Operations pipeline and dashboard

CPython 3.13 and the SQLite standard library are the runtime. Package metadata
starts at 1.0.0. The release gate determines when this version may be tagged.
Use the MIT notice in LICENSE. Commit with the public veyrit noreply identity.

## Invariants

- Use synthetic, explicitly labeled fixtures. Treat files as data. Limit each
  feed to 4 MiB. Validate the entire CSV and JSON batch. All supplied feeds
  commit in one transaction. Replays are idempotent. A changed payload under an existing key
  fails the batch. Preserve observed order values and catalog values separately.
- An order row represents one order with one SKU. Monetary values are integer USD cents.
  Quantity is positive. A zero price is valid. A missing catalog key produces
  an alert and a null expected price. Gross is quantity times observed unit
  cents, summed across all accepted orders including alerted orders.
- Use a dedicated, local warehouse path. Its -journal, -wal and -shm names
  belong to SQLite. Keep feeds and unrelated files outside that namespace.
- The read path opens an existing database in read-only mode and enables
  query_only. Use fixed queries and a single read transaction. Local serving
  binds only to 127.0.0.1. Snapshot output, HTML, SVG and JSON must work offline.
- Exercise CLI, DOM, chart and negative cases with independent expectations.
  Pair each material change with isolated, assertion-specific mutations and
  clean controls. Keep tests and gates runnable without a hosted service.
- Never stage wheels, credentials, personal data, reviewer output or recordings.
  Rebuild the pure Python wheel. Retain local evidence under .git/flagship3-step*.
  Never send wheel data to a text reviewer. Packetize the full text diff without
  omissions, require explicit coverage and hold on a finding or changed tree.

## Operator loop

Use one downloadable Python harness per slice. Set GIT_PAGER=cat. Bound Codex
to a specific task on synthetic inputs. Run the deterministic gates, then
give agy an isolated, static read-only review. Commit through the active
Gitleaks hook. In a new checkout with Gitleaks on PATH run
`git config --local core.hooksPath .githooks`. See README.md for test commands.
A passing local receipt binds the actual evidence to its commit. Hosted CI,
Lenovo and release observations must each have their own evidence.

## Release requirements

Compare the *same release candidate commit* across openSUSE Tumbleweed on Huawei and
a clean Debian 13 clone on Lenovo. Compare wheel bytes, static output and
workload results. Capture per-machine timings separately. Use a temporary
profile for demo terminal/browser windows. Keep the raw OBS MP4 at 45–60 s
and below 100 MB. The FFmpeg walkthrough verifier uses
`-fps_mode passthrough`. Leave installed Konsole, KWin and Firefox settings alone.

Use synthetic assets and an architecture SVG generated from source. Verify the
claims against measured runs. After the approved release, verify the tag and
download every asset anonymously, recording digests. Use commit-tree and
update-ref to add the final STATE.md on local closeout/flagship3-v1.0.0.
Verify local main, public main and v1.0.0 still identify exactly one commit.

## Inventory contract

Treat (SKU, as_of) as an immutable observation key. Use an ISO YYYY-MM-DD
calendar date, a nonnegative integer on-hand count and a nonnegative integer
reorder point. Compare only the latest observed date for each SKU. Include
counted SKUs with no orders. An ordered SKU with no observation gets one
MISSING_INVENTORY alert with null evidence. A reported count of zero gets
OUT_OF_STOCK. A positive count strictly below its reorder point gets
LOW_STOCK. Keep inventory and price exceptions in their own report sections.
Order value uses the existing recorded unit prices.

Upgrade the schema inside the three-feed transaction. Reading a version 1
database must preserve its schema and its two-feed report. A late, older
inventory observation adds history without changing the latest counts.

For an existing warehouse, read the on-disk SQLite header on every read and
ingest operation. Keep the file descriptor for that check in an isolated
process so its close cannot disturb a SQLite connection in the caller.
Reject either WAL sidecar before entering SQLite. A possible rollback journal
belongs to SQLite recovery. Keep its contents intact. External file
replacement or journal-mode maintenance requires the pipeline to be idle.

## Returns contract

Store synthetic return_id, order_id and strictly positive quantity. A repeat
ID must carry identical facts. Enable the optional returns relation inside
the same write transaction as every supplied feed. Existing orders/prices
and orders/prices/inventory warehouses keep their report shape until returns
are enabled. Adding inventory to a returns-enabled warehouse preserves its
returns and enables the inventory section.

Group all return records by order ID. An unknown order gets RETURN_ORDER_MISSING
with a null ordered quantity. A cumulative return quantity above the ordered
quantity gets RETURN_EXCEEDS_ORDER. Withhold the whole unresolved group from
recognized units and value. Recognized value uses the observed order unit price
in integer cents. Compute net units and net cents from gross less recognized
returns in a single read snapshot. Exact equality recognizes a full return.
Keep physical inventory, price exceptions and cash settlement separate from
recognized returns.

## Batch execution contract

Capture the four named files as bounded bytes and verify each role against
the published manifest. Parse the same bytes that were hashed. Under one
SQLite write transaction, apply the schema upgrade and all source facts, then
insert the receipt with the original warehouse counts. An identical replay
must return the original receipt after any later writes. Reject a different
set of feed bytes under a committed ID. Keep receipt lookup read-only and
preserve the existing report schema, snapshot bytes and analytical query
restrictions when enabling the ledger.

A schedule has a finite tick count and fixed delay. Read the current manifest
at every tick. Flush one JSON event per attempt, allow later ticks to retry
and return the final tick's status. The producer retains each publication
until it can read the committed receipt. Use local synthetic fixtures and
temporary directories for failure, retry and concurrent-writer tests.

## Dashboard interaction

Build controls, counts and drill-down evidence from the same report object
used for the chart and KPI cards. Offer the alert codes supported by the
current warehouse schema, including those with zero matching records.
Filter only the evidence tables. Preserve the original report order and
distinguish an unavailable observed value from a numeric zero.

Use native, labeled keyboard-operable controls. Ship the interaction inside
the existing HTML export so file and loopback viewing work offline with
JavaScript disabled. Keep the query, route, CSP and package boundaries intact.
Exercise the control-to-row mapping, accessible disclosure names, derived
evidence, empty results, and identical static and live output on fixed data.

## Workload evidence

Generate the four synthetic feeds and their manifest from a bounded block
count in a temporary directory. Keep each feed within the existing 4 MiB
limit. Count logical feed records separately from CSV headers and the
manifest. Calculate expected facts and alerts independently of the application.

For each measurement use a fresh warehouse and time the ordinary CLI commands
for first ingestion, identical replay, report and static export. Record each
trial and the per-phase median, input sizes and hashes, output digests,
Python/SQLite versions and host environment. Compare deterministic data at
the same commit across machines. Interpret timings in the context of each
machine and workload. Keep generated feeds, databases, timing logs and
per-machine checkpoint receipts out of Git.

Exercise malformed source bytes, correctly hashed invalid input, immutable-ID
conflicts and corrected retries through the normal CLI. Check warehouse facts
and receipts on failure. Preserve valid business anomalies as report evidence.

## Release-candidate evidence

Generate the tracked architecture SVG from its Python source. Rebuild and
install the pure wheel through the offline package gate. Capture both
1000 × 750 PNGs from the actual exported HTML in temporary headless browser
profiles. Keep the wheel, browser images, generated dashboards, manifest
and checksum list together in the untracked candidate directory. Record its
manifest SHA-256 in the engineering receipt. Review the complete source
and SVG diffs as text. Verify generated binaries by decoding or inspecting
them locally and comparing their recorded digests.

Check published benchmark numbers against their original host receipt. Keep
the four phase names, millisecond units, workload size, trial count and
measured source commit alongside the numbers. A local release candidate
precedes the hosted CI, snapshot publication, clean-room and tagged release
gates.
