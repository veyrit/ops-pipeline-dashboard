# Flagship 3 state

## Completed

Step 1 candidate contains the orders and pricing ingestion slice, two
reconciliation alerts, offline dashboard, package builder, local commit hook
and hosted workflow definitions. Release status is pre-release.

## Verified

A successful local Step 1 run leaves .git/flagship3-step1/receipt.json with
the root commit, reviewed tree, gate evidence and wheel digest. Compare the
receipt with HEAD before citing the result. This tracked file is part of the
candidate reviewed before commit. It contains no claim that Huawei, hosted CI
or the Lenovo clean-room has run.

## Known edge cases

Each order has one SKU. Catalog prices are immutable within this slice. A
later first price can resolve a missing-price alert in the next report. Changed
values for an existing key require a future versioning contract. Gross uses
observed order prices, includes alerted orders and excludes future returns.
Inputs use USD integer cents. Dashboards report the current warehouse snapshot.
This fixture establishes correctness for its declared cases. Throughput and
production-scale latency require later measured workloads.

## Exact next atomic step

After Step 1 passes on Huawei, add inventory snapshots and deterministic stock
exceptions, with boundary fixtures and isolated mutation checks. Keep the
first slice green. The planned 12 steps are:

1. Orders + prices → SQLite → reconciliation → local dashboard checkpoint.
2. Inventory ingestion and stock exceptions.
3. Returns ingestion, cross-source reconciliation and net metrics.
4. Scheduled, bounded local ETL with atomic batch receipts and retry behavior.
5. Interactive offline filters and accessible drill-down with DOM checks.
6. Adversarial feeds, measured synthetic workload and repeatable benchmarks.
7. Release wheel, case-study README, generated architecture SVG and visual assets.
8. Authorized GitHub publication, hosted CI and hosted static snapshot.
9. Independent Debian 13 clone at /home/sysop/Projects/veyrit/ops-pipeline-dashboard.
10. Isolated 45–60 s Huawei OBS walkthrough and FFmpeg verification.
11. Claims audit, release tag and anonymous asset-download verification.
12. Local closeout ref, SHA equality check and one-page specialist briefing.

Public static snapshots have an explicit data vintage. The local HTTP service
reads live committed data on request. Treat hosted refresh as a separate gate.
