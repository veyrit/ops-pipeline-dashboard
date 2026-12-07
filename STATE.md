# Flagship 3 state

## Completed

Huawei Step 2 R2 completed at `a40543af2a8ab469d7e068b0b10299f48cf533fd`
with parent `960588dbf1fc44781a312c25fa275b62bd4f0ac3`. The operator
transcript records 44 tests, 24 mutation kills, a three-packet CLEAR covering
11 changed paths, and completion of the commit-hook and history gates.
Huawei Step 3 completed at `69daadf378888c95b87434d06cd56627ea8923f8`
with parent `a40543af2a8ab469d7e068b0b10299f48cf533fd`. The operator
reported 59 tests, 35 mutation kills and the Huawei returns checkpoint PASS.
Step 3 added return records, per-order reconciliation, and net units and value.

Huawei Step 4 completed at `7cc099e471ebb0d915d518ff6cb35c263c1365ca`
with parent `69daadf378888c95b87434d06cd56627ea8923f8`. The operator
reported 77 tests, 44 mutation kills and the Huawei batch runner checkpoint
PASS. The runner commits the four feeds and an immutable receipt together.

Huawei Step 5 completed at `010379b2f41b593081061a10649d5e04904f7057`
with parent `7cc099e471ebb0d915d518ff6cb35c263c1365ca`. The operator
reported 84 tests, 52 mutation kills and the interactive dashboard checkpoint
PASS. Both the saved and served HTML support alert filtering and drill-down.

The Step 6 candidate adds tests for rejected feeds and a benchmark that
compares each measured run with independently calculated results.

## Verified

The Step 2 receipt lives under `.git/flagship3-step2/<root-commit>/receipt.json`.
Before changing the checkout, the Step 3 harness checks the actual Step 2
commit, tree, prepared and final receipts, gate logs and wheel identity.
The reported Step 3 receipt is
`.git/flagship3-step3/a40543af2a8ab469d7e068b0b10299f48cf533fd/receipt.json`.
The Step 4 harness checks that receipt, its prepared copy, its evidence logs,
the incremental bundle, the parent commit and the Step 3 wheel digest before
changing the checkout. The reported Step 4 receipt is
`.git/flagship3-step4/69daadf378888c95b87434d06cd56627ea8923f8/receipt.json`.
Step 5 checks the parent commit, its tree, the Step 4 receipt, its bound logs
and the wheel digest. The operator reported the Step 5 receipt at
`.git/flagship3-step5/7cc099e471ebb0d915d518ff6cb35c263c1365ca/receipt.json`.
Step 6 verifies that evidence before it stages the changes. A passing Step 6
records its observations in `.git/flagship3-step6/<step5-commit>/receipt.json`.
The receipt identifies the attempt containing `benchmark.log`, which holds
the input and output hashes, environment and individual timing samples.
Batch receipts in SQLite describe ingestions. Git step receipts describe
engineering checkpoints.
Hosted Actions, the Lenovo run and release publication have separate gates.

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
Externally converted WAL files require separate handling. Gross order value
includes flagged orders. Net value deducts only reconciled return quantities
at the original order price. Returns contain quantities. Cash refunds, tax,
restocking fees, inventory restocking and bank settlement are outside this
model. A cumulative over-return withholds the complete group for that order
until the underlying discrepancy is resolved outside this slice.

## Exact next atomic step

After Step 6 passes on Huawei, prepare the release wheel, case-study README,
source-generated architecture SVG and dashboard visuals. Use measured
Huawei data from the accepted receipt and identify the workload and host.
The planned 12 steps are:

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

The local HTTP service reads live committed data on request. A future public
snapshot must identify its data vintage. Hosted refresh has a separate gate.
