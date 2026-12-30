# Batched dev-push gate: merge queue design note

Work item: **SA-0MXP8JZKW001CBSW** (parent epic SA-0MXP8JCSX00503G9).

## Operator decision (AC1)

**APPROVED** by the operator on 2026-12-18 (recorded as a comment on the work
item): the dev-push gate is batched into a serialised merge queue — **one
full-suite gate run per landed batch** of finished branches instead of one per
item.

## Contract change (approved)

Previously each `finish` pushed its own branch to `dev` and ran the full gate
for that one item (82 gates in 20 days, 24-minute median). Under the approved
contract:

1. **Enqueue, not push.** With `IMPLEMENT_MERGE_QUEUE=1`, `finish` commits the
   item and enqueues its branch + commit in `.worklog/merge-queue.json`
   instead of pushing to `dev`. The per-item full-suite pre-resolution is
   skipped (`_prelock_full_suite_skip_reason` returns
   `merge_queue_deferred`); the fast changed-scope validation still runs.
2. **Status while queued.** Items keep their current status
   (`in-progress`) until the batch verdict is known. The queue owns landing and
   the terminal transition.
3. **Green batch.** The serialised lander (`skill/implement/scripts/merge_queue.py
   drain`) merges the queued commits onto `origin/dev` in deterministic order
   (arrival time, then item id), runs the full suite **once** against the
   merged result, pushes the merged commit to `dev`, asserts the landed tree
   hash equals the gated tree hash, and then marks **every** queued item
   `in_review` with a comment recording the batch id, gated tree, landed tree
   and gate-run count.
4. **Red batch.** The failing item is identified deterministically by prefix
   replay/bisect over the deterministic batch order. **Only** that item is
   reset to `open`; the remaining items are re-merged, re-gated and landed.
5. **Merged-result correctness.** The tree that gates green must equal the tree
   that lands on `dev` (asserted against the recorded tree hash). A mismatch
   fails closed: nothing is marked `in_review` and the entries stay queued.
6. **Quality guardrail.** The same full-suite commands run with the same
   assertions and the same gate verdict; no test is skipped for a changed
   input, no refusal is weakened and no mandatory gate is removed. Any
   precondition that cannot be proven fails closed.

## Measurements (AC5)

`merge_queue.summarise_runs` reports `gate_runs_per_landed_item` from the queue
run history. On a 12-item hermetic sample
(`skill/implement/tests/test_merge_queue.py::test_measurement_gate_runs_per_landed_item_on_twelve_item_sample`)
one full gate run landed all 12 items (1 gate / 12 items = 0.083 per item,
versus ~1 per item before).

## Usage

```bash
# Inside finish (per item):
IMPLEMENT_MERGE_QUEUE=1 python3 skill/implement/scripts/implement.py finish <id>

# Drain the queue (serialised lander):
python3 skill/implement/scripts/merge_queue.py --json drain
python3 skill/implement/scripts/merge_queue.py --json status
```

## Deferred-test batch remediation (SA-0MY1K58OI0007OPT)

For a remediation batch where the operator wants one full-suite verification at
the end, finish every item with `IMPLEMENT_MERGE_QUEUE=1` and drain once after
the last item. Each finish commits the item and runs only its fast
changed-scope gate; the full-suite pre-resolution is skipped
(`skipped_reason=merge_queue_deferred`), so no per-item full suite executes.
The drain's merged worktree is provisioned with the main checkout's
`node_modules` link farm (plus nested links / workspace shared build when
applicable), its full-suite gate runs with `--fingerprint <gated-tree>` so the
verdict is tree-keyed and reused by the pre-push hook, the push checks out an
ephemeral non-protected branch so branch policy passes without a bypass, and
the worklog transitions use valid `wl ... --json` calls.
