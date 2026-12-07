# Operations pipeline and live analytical dashboard

A return can arrive before its order, an ordered SKU can have no stock count,
and a sale can disagree with its catalog price. This pipeline ingests four
synthetic operational feeds into SQLite. An analyst can see which orders and
SKUs need attention and expand each alert to inspect the figures behind it.
The local dashboard reads committed data on each request. Its static export
can be opened directly from disk.

## Case study — When the missing records arrive

The first batch contains three orders and five return records. One return
names order O-404, which has yet to arrive. The dashboard flags it and
withholds its value from recognized returns. It also flags the missing
catalog price for SKU-C and three stock exceptions.

The follow-up adds the two-unit O-404 order at $10 per unit, the $6 catalog
price for SKU-C and new stock observations for SKUs A, B and C. One pending
return now qualifies for a $10 deduction. O-002 still disagrees with its
catalog price. O-003 still has two returned units against one ordered.

| Evidence | First batch | After follow-up |
| --- | ---: | ---: |
| Orders / ordered units | 3 / 5 | 4 / 7 |
| Gross order value | $42.00 | $62.00 |
| Recognized return units / value | 3 / $26.00 | 4 / $36.00 |
| Net units / net order value | 2 / $16.00 | 3 / $26.00 |
| Units on hand in the latest snapshots | 5 | 13 |
| Price / inventory / return alerts | 2 / 3 / 2 | 1 / 0 / 1 |

Both sets of figures use recorded order prices in integer USD cents. Returns
are reconciled quantities. Cash settlement, tax and physical restocking
require separate data.

## Architecture

![Four local feeds and their manifest pass through the batch runner to SQLite. The read-only report supplies the snapshot and the loopback viewer.](docs/architecture.svg)

A manifest pins the exact bytes of all four feeds. One write transaction
checks immutable keys and records the receipt alongside the accepted facts.
An identical replay returns the original receipt. One read transaction
supplies each report. Its HTML, JSON and SVG all describe that snapshot.

## Measured on Huawei

At commit `43326e7e6484a63c508e399a78b5737198200166`, the Huawei
openSUSE Tumbleweed checkpoint completed three trials with CPython 3.13.
Each trial used a fresh warehouse and 111,000 synthetic source records,
including 100,000 orders. The four commands ran in separate local processes.

| Phase | Median elapsed time (ms) |
| --- | ---: |
| First four-feed batch | 1132.596 |
| Identical batch replay | 598.160 |
| Read-only JSON report | 326.722 |
| Static HTML, SVG and JSON export | 317.902 |

Each phase includes CLI startup. Input generation and independent checks run
outside the timers. The operating system managed its ordinary file cache.
The fixture, expected totals and benchmark command are described below.

## Reproduce the release candidate

Use CPython 3.13 and the local Firefox command on Linux to build the candidate.
Run from the repository root:

```sh
python3.13 -I -B scripts/architecture.py --check
python3.13 -I -B scripts/release_candidate.py --out dist/candidate
python3.13 -I -B scripts/release_candidate.py --verify dist/candidate
```

The output includes the installable `1.0.0` pure-Python wheel, architecture
SVG, both offline dashboards, and the 1000 × 750 screenshots `before.png` and
`after.png`. Open `before/index.html` and `after/index.html` inside the output
directory to explore the same evidence as the two captures. The screenshot
command uses temporary browser profiles. Fonts and browser builds can affect
PNG bytes. The manifest records each capture's identity.

The Step 7 harness prints its own candidate directory and manifest SHA-256.
To check an existing copy against an independently retained digest, add
`--manifest-sha256` and that digest to the verification command. The
checksum list also supports `sha256sum --check SHA256SUMS` from inside the
candidate directory.

## Run the pipeline

Use CPython 3.13 with SQLite and the standard venv/pip components. The runtime
and offline tests use the standard library. From the root of this repository:

```sh
export GIT_PAGER=cat PIP_NO_INDEX=1
python3.13 -m venv --without-pip .venv
mkdir -p data
.venv/bin/python -B -m ops_pipeline ingest --db data/ops.sqlite --orders fixtures/orders.csv --prices fixtures/prices.json
.venv/bin/python -B -m ops_pipeline report --db data/ops.sqlite
.venv/bin/python -B -m ops_pipeline snapshot --db data/ops.sqlite --out exports
.venv/bin/python -B -m ops_pipeline serve --db data/ops.sqlite --port 8000
```

Open http://127.0.0.1:8000/ while the last command runs. Stop it with Ctrl+C.
The fixture has three orders, five units and $42.00 gross. Order O-002
observed 800 cents against a 750-cent catalog price. O-003 observed 600 cents
and has no catalog price. Replaying the two files preserves these results.
A different row for an existing key rejects the entire batch.

```sh
.venv/bin/python -B -m unittest discover -s tests -v
.venv/bin/python -I -B scripts/verify_mutations.py
python3.13 -I -B scripts/build_wheel.py --verify
```

See AGENTS.md for the engineering and release rules, and STATE.md for the
current evidence boundary and next slice.

## Explore alert evidence offline

Open the exported `index.html` directly in Firefox or Chromium, or open the
loopback address printed by `serve`. The alert filter starts on **All alerts**. Select
an alert type to see its matching evidence. The count beside each choice is
the number of matching records in this report. A zero count is selectable.
The KPI cards and chart always describe the full warehouse snapshot.

Expand **Evidence for** an order or SKU to see the figures behind its alert.
For example, the four-feed fixture has seven alerts. The unit price mismatch filter selects
O-002, whose recorded unit price was 800 cents against a catalog price of
750 cents. Out of stock selects SKU-A, whose latest observed count is zero.
The missing inventory alert for SKU-C means its count is unknown.

Use Tab to reach the radio group, arrow keys to change the filter, and Tab
to reach a visible evidence summary. Enter or Space opens and closes it.
These controls use native HTML and CSS and work with JavaScript disabled.
Filtering and opening evidence happen inside the displayed page. Reload the
loopback page to read the latest committed data. A saved export keeps the
figures from the time it was created. To try the new HTML alongside an older
export, choose a fresh directory:

```sh
.venv/bin/python -B -m ops_pipeline snapshot --db data/batches.sqlite --out data/alert-explorer
```

This example uses the warehouse created by the four-feed batch command below.

## Daily inventory

Supply an inventory CSV to ingest the three feeds together. Run from the
repository root with the fixture warehouse used above. Stop the viewer with
Ctrl+C first if that terminal is still serving it.

```sh
.venv/bin/python -B -m ops_pipeline ingest --db data/ops.sqlite --orders fixtures/orders.csv --prices fixtures/prices.json --inventory fixtures/inventory.csv
.venv/bin/python -B -m ops_pipeline report --db data/ops.sqlite
.venv/bin/python -B -m ops_pipeline snapshot --db data/ops.sqlite --out data/inventory-snapshot
```

Use a warehouse created by the pipeline with SQLite’s default rollback journal.
On each operation against an existing warehouse, the app checks the current
header and refuses an existing `-wal` or `-shm` sidecar. It leaves those files
in place. For external maintenance that replaces the file or changes its journal
mode, stop the viewer and wait for active imports to finish first. Normal
pipeline readers and writers can run together.

The first inventory batch upgrades the warehouse in the same transaction as
the feed writes. Existing two-feed warehouses still support the original
commands. Each inventory row identifies a SKU and calendar date. Replays with
the same counts are harmless. A different count or reorder point for the same
SKU and date rejects the batch.

The fixture contains four observations across three SKUs. Taking the latest
date separately for each SKU gives five units on hand and three exceptions.
SKU-A is out of stock, SKU-B is below its reorder point and ordered SKU-C
has no inventory observation. SKU-D is exactly at its reorder point and
has no exception. The dashboard displays missing quantities as unavailable.
Gross order value remains $42.00. Inventory snapshots record physical counts.
Ingesting an order never decrements a reported count.

## Returns and net order value

Supply the optional returns CSV to reconcile quantities by order. Inventory
and returns can be enabled together or independently. From the repository root:

```sh
.venv/bin/python -B -m ops_pipeline ingest --db data/ops.sqlite --orders fixtures/orders.csv --prices fixtures/prices.json --inventory fixtures/inventory.csv --returns fixtures/returns.csv
.venv/bin/python -B -m ops_pipeline report --db data/ops.sqlite
.venv/bin/python -B -m ops_pipeline snapshot --db data/ops.sqlite --out data/returns-snapshot
```

A return has a unique return ID, an order ID and a positive integer quantity.
An exact replay contributes just once. A conflicting row under an existing
return ID rejects the entire ingestion. An unknown order or an excessive
cumulative quantity keeps the return facts available for inspection. The
report withholds all return units for that order from the deduction. If a
missing order arrives later, the next report reconciles it against the stored
facts. A later over-return can also withdraw earlier recognition.

| Order | Return evidence | Units deducted | Value deducted |
| --- | --- | ---: | ---: |
| O-001 | One unit returned from a two-unit order | 1 | $10.00 |
| O-002 | Two separate one-unit returns, exactly the ordered quantity | 2 | $16.00 |
| O-003 | Two units returned against one ordered | 0 | $0.00 |
| O-404 | One unit returned with no matching order | 0 | $0.00 |

The fixture contains five return records. Three units reconcile for $26.00
at the recorded sale prices. Gross orders total five units and $42.00, giving
two net units and $16.00 net order value. The two exception rows retain the
claimed quantities and show the ordered quantity when known. No feed moves
cash or adjusts a physical inventory observation.

## Run all four feeds on a schedule

From the repository root, try the supplied batch in a dedicated warehouse:

```sh
mkdir -p data
.venv/bin/python -B -m ops_pipeline run-batch --db data/batches.sqlite --batch-dir fixtures
.venv/bin/python -B -m ops_pipeline receipt --db data/batches.sqlite --batch-id demo-001
.venv/bin/python -B -m ops_pipeline schedule --db data/batches.sqlite --batch-dir fixtures --ticks 2 --interval-seconds 1
```

The first command commits the orders, prices, inventory and returns together
with a receipt. The fixture receipt records three orders, two prices, four
inventory observations and five return records in a fresh warehouse. These
are warehouse totals at the original commit. Receipt lookup is read-only.
The two scheduled ticks replay the same batch and return that original
receipt, including its four SHA-256 digests, even if the warehouse later grows.
Use `report` or the dashboard for current metrics.

To publish a batch, use a local directory containing four regular files named
`orders.csv`, `prices.json`, `inventory.csv` and `returns.csv`. Follow the
example in `fixtures/manifest.json`. Supply version 1, a batch ID, and the
lowercase SHA-256 of the exact file bytes for each role. The limits are 64 KiB
for the manifest and 4 MiB per feed. Keep the warehouse in a separate
directory. Stage the incoming files separately, rename each into place, and
rename the completed manifest to `manifest.json` last. Keep that publication
available until its batch ID has a receipt. Each tick reads one publication.
A batch replaced between ticks can be missed.

The scheduler runs in the foreground for 1–60 ticks with a fixed delay of
1–3600 seconds between the end of one tick and the start of the next.
The first tick starts immediately. Each tick prints one flushed JSON line.
An invalid or incomplete batch produces an error event. Correct the publication
and a later tick can retry. The process exits successfully if its final tick
succeeds, so inspect the event lines for earlier failures. A changed feed
under a committed batch ID, including a whitespace-only change, is a conflict.
A new publication with a new ID still has to satisfy each feed's existing
record-level replay and conflict rules.

## Measure the four-feed pipeline

From the repository root, this command generates a deterministic synthetic
workload, checks its expected results and prints one JSON measurement record:

```sh
python3.13 -I -B scripts/benchmark.py --blocks 1000 --repeats 3
```

Each block contains 100 orders. At the checkpoint size, the feeds contain:

| Feed | Records |
| --- | ---: |
| Orders | 100,000 |
| Catalog prices | 2,900 |
| Dated inventory observations | 4,900 |
| Returns | 3,200 |
| **Total** | **111,000** |

The benchmark generates all four sources locally. It includes regular sales,
missing and mismatched prices, older stock observations, missing stock, and
both recognized and unresolved returns. The full workload produces 700 alert
records across the seven dashboard alert types. CSV headers and the manifest
are excluded from the row count. The reference calculation for these inputs
gives 119,101,200 cents in gross order value, 1,998,700 cents in recognized
returns and 117,102,500 cents in net order value.

Each trial starts with a fresh warehouse. A separate CLI process runs each
phase in order. The first imports the batch and commits its receipt. The
second replays the same batch. The third reads the report. The fourth exports
the HTML, SVG and JSON snapshot to a new directory. The timer includes process
startup, work performed by the command, and command output. Fixture generation
and the benchmark's independent result checks take place outside those timers.
The operating system manages its normal file cache throughout.

The JSON contains file sizes and hashes, warehouse counts, reconciliation
results, snapshot hashes, interpreter and OS details, raw wall-clock samples
in nanoseconds and the median for each phase. Where available, the environment
also records the CPU model and the number of logical CPUs in the process
affinity mask. A correctness mismatch fails
the command. Timing values describe this run on this machine. To reproduce a
result elsewhere, compare the workload and result sections at the same commit
and block count, then inspect the timing samples for that host. Supported
sizes are 1–1,000 blocks and 1–5 trials. For a quick check use
`--blocks 1 --repeats 1`.

The Step 6 checkpoint runs the 1,000-block workload three times. Its final
output prints the path to the local JSON benchmark log and the four medians
in milliseconds.
