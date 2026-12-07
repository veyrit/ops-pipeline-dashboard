# Flagship 3 state

## Completed

The operator reported the Huawei Step 1 PASS. Its local receipt binds the root
commit to the orders/pricing checkpoint. The Step 2 harness verifies that
receipt and the exact root tree before accepting a parent. The Step 2 candidate
adds daily inventory, three inventory exception codes and offline dashboard
coverage while retaining the two-feed interfaces.

## Verified

For the Huawei Step 1 evidence use .git/flagship3-step1/receipt.json.
For a completed Huawei Step 2 use .git/flagship3-step2/<root-commit>/receipt.json.
The Step 2 receipt identifies the actual parent, child, staged tree, regression
and mutation counts, wheel digest and reviewed packets. A candidate checkout
on its own establishes none of those run results. Hosted Actions, the Lenovo
clean-room check and release publication have their own later gates.

### Step 2 first review

The Huawei operator transcript records a FINDINGS verdict for candidate tree
`58ab59b2f60f89d58e07f4fd27ee6e27bb34ce1e`. Its first packet reported
that the header check reused an earlier result based on file metadata and
that regular WAL sidecars could pass the path check. The run stopped before
the inventory checkpoint. The revised candidate reads the header afresh and
checks both WAL sidecar names. Its Huawei result belongs in its own verified
receipt. The earlier transcript stays with the original candidate.

## Known edge cases

An order has one SKU, an integer quantity and a USD price in cents. Inventory
is a single daily count per SKU across the synthetic operation. There are no
locations, reservation quantities or intraday corrections. The latest available
date per SKU determines stock status. Missing dates or quantities fail input
validation. An ordered SKU absent from all inventory snapshots has unknown
stock. The supported SQLite file format uses the default rollback journal.
Externally converted WAL files require separate handling. Gross order value includes flagged orders and excludes returns.

## Exact next atomic step

After the Step 2 Huawei checkpoint passes, add returns as the fourth feed.
Reconcile return quantities to orders and verify net units and net value
through the CLI and dashboard. The planned 12 steps are:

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
