# Operations pipeline and dashboard

Reconcile order prices, inventory counts and returns across four synthetic
feeds. Each ingestion commits the supplied feeds together. Query gross and
net order value, stock exceptions and unresolved returns through a local
dashboard or an offline snapshot.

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
