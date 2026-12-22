# Local-preference rollout: the headless-safe extension allow-list

Rollout notes for the headless-safe ContextHub/SorraAgents extension
allow-list (parent epic SA-0MXXYFQ2A005MPIS; loader SA-0MXXZO5Y200553MX;
hermetic tests SA-0MXXZNOOZ008QT6A; docs and live verification
SA-0MXXZOL01007K5BL). The ContextHub-side contract of the extension itself
lives in the ContextHub repo
(`packages/tui/extensions/README.md`, "Per-turn Local Preference and Route
Log"); this document describes **which allow-list the headless runners
load** and how to operate it.

## Why an allow-list at all

The headless audit runner (`skill/audit/scripts/audit_runner.py::_call_pi`)
and the implement-skill driven-child spawners
(`skill/implement/scripts/implement.py`) run Pi with `--no-extensions` so no
extension-provided `turn_end` handler can trip Pi core's boundary dispatch
(SA-0MUY9PYBD009Y7J5). Bare `--no-extensions` also disabled extension
*discovery* wholesale — including the ContextHub `local-preference`
extension — so headless sessions sent no `X-Local-Preference` header even
when `HERDR_LOCAL_PREFERENCE=local-preferred` was in their environment, and
the proxy treated them as `remote-ok`: 601 headerless requests across 64
`audit-*` sessions and 2,918 across 58 driven-child Pi-UUID sessions in the
2026-12-21 proxy window, while the 22 herdr-dispatched pane sessions carried
the preference correctly.

`--no-extensions` disables extension **discovery** only — a repeatable
`-e <path>` still loads a named extension explicitly — so both runners now
carry a small, curated, headless-safe allow-list via explicit `-e` flags,
without re-enabling discovery.

## The allow-list

Single shared definition: [`skill/shared/headless_extensions.py`](../../skill/shared/headless_extensions.py).

| Runner | Explicit `-e` flags |
|---|---|
| Driven child (`_default_session_spawner`, `_pane_session_spawner`, plan child) | SorraAgents `worktree_confinement` (bundled, driven-children only) + ContextHub `local-preference` (resolved) |
| Audit calls (`_call_pi`) | ContextHub `local-preference` (resolved) only |

The `local-preference` extension
(`<ContextHub checkout>/packages/tui/extensions/local-preference/index.ts`):

- injects `X-Local-Preference` on every proxied request from the
  `HERDR_LOCAL_PREFERENCE` knob (`local-preferred` | `remote-ok`);
- logs `X-Local-Route` decisions to `<cwd>/.worklog/local-route.log`;
- performs a bounded `before_provider_request` admission wait
  (`POST /llama/local/reserve` with `dry_run: true`) so a
  `local-preferred` session waits out a local refusal instead of failing
  with a 429;
- registers **no** `turn_end` hook and is fail-open when the knob is unset —
  with no knob the request path is byte-identical to a headerless session.

**Forbidden modules** (`FORBIDDEN_HEADLESS_EXTENSION_MARKERS`): anything
registering a `turn_end` handler — the ContextHub `Worklog`
recovery/leaked-tool-call extensions and `proxy-sse-signals` — must never
ride a headless child's `-e` flags.

## Deployment configuration

1. **`HERDR_CONTEXTHUB_ROOT`** — export in the runner environment (the
   driving session for driven children; the audit runner process) the
   absolute path of the ContextHub checkout carrying the extension (the
   `HERDR_BIN_PATH` precedent — an env override, never a
   sibling-checkout guess). **Fail-open:** unset, or a checkout lacking the
   extension file, skips the `-e` pair with a log line and preserves all
   isolation flags — a missing checkout is never a hard failure, but the
   runner then sends no preference header (the pre-feature behaviour).
2. **`HERDR_LOCAL_PREFERENCE`** — the per-session knob. Herdr sets it per
   pane spawn (`downtimeLocalPreference`, default `local-preferred` since
   WL-0MXNWTM1O000V03P). The implement driver forwards it to pane children
   via `PANE_CHILD_ENV_KEYS` (`pane split --env` allow-list) and it rides
   the inherited environment on the headless path. The retired `local-only`
   value is treated exactly like an absent knob.
3. **`HERDR_LOCAL_ADMISSION_MAX_WAIT_S`** (default 300 s) — bounds the
   extension's per-request admission wait. Runner budgets stay above it:
   the driven-child default (3,600 s) subsumes it; a custom
   `IMPLEMENT_DRIVE_CHILD_TIMEOUT` below the bound warns (never clamps);
   the audit stall-abort threshold is floored to it **only** when the
   extension is loaded, and the per-call budgets (1,080 s / 2,400 s) already
   subsume it.

## Expected behaviour

- **Local-preferred run** (`HERDR_LOCAL_PREFERENCE=local-preferred`,
  checkout declared): requests carry `X-Local-Preference:
  local-preferred`; the proxy logs
  `local_preference_resolved preference=local-preferred ... session=<pi
  session id>` per request; on local contention the session defers (bounded
  by the admission wait) instead of failing with a 429.
- **Remote-ok / unset run**: no header (or `remote-ok`); the proxy applies
  its default (`remote-ok`); no admission wait; byte-identical request path
  to a headerless session.
- **No run regresses the boundary crash**: the allow-list carries no
  `turn_end` registrant, so no `Extension error (<boundary>): turn_end ...`
  line may appear in any headless child or audit stderr — the live-verification
  guard pinned for SA-0MXXZOL01007K5BL.

## References

- `docs/dev/implement-skill-reference.md` — "Headless-safe extension
  allow-list and local preference" (driven-child contract, env propagation,
  budget accounting).
- `docs/dev/audit-skill-reference.md` — "Headless-safe extension allow-list
  and local preference" (audit `_call_pi` contract, stall floor).
- ContextHub `packages/tui/extensions/README.md` and
  `docs/dev/downtime-dispatcher.md` — the extension's own contract and the
  dispatch-side policy knob.
- Live-verification evidence (proxy-log excerpts, run ids): comment thread
  on work item SA-0MXXZOL01007K5BL.