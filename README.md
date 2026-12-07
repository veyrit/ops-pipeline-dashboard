# Operations pipeline and dashboard

Reconcile observed order prices against a catalog. The two synthetic feeds
enter SQLite in a single transaction. Query order counts, units, gross in
USD cents and exceptions through a local dashboard or a reproducible snapshot.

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
