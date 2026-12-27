# job-status-updates — pi client extension

Injects a visible status update into the Pi session that launched a watched
long-running job, every 15 minutes by default. This is the delivery half of
SA-0MXGQ6IQT0081OLO: the operator can tell whether a job is healthy or stuck
without opening a second session.

## Behaviour

- **Session-scoped.** On `session_start` the extension starts its timer; on
  `session_shutdown` it clears it. Each tick reads only the watcher record
  belonging to this session (`ctx.sessionManager.getSessionId()`) and injects
  only there. With no active watcher it stays silent.
- **Four-part update.** Each update states (a) completed steps, (b) the
  currently running step, (c) remaining steps and (d) an ETA per remaining
  major step. Job-supplied and extrapolated ETAs are labelled distinctly
  (`job-supplied` vs `extrapolated`), with compact durations (`45s`, `5m`,
  `10m`).
- **Hybrid data source.** A structured progress record (published through
  `skill/shared/job_progress.py`) takes precedence. When no structured steps
  exist, the extension renders a deterministic log/state summary from the
  watcher record and the tail of the job log. Optionally it can add one
  rate-limited model-generated summary per interval via `ctx.modelRegistry`,
  degrading silently to the deterministic summary when no model is available
  or the call fails.
- **Stops with the wait.** Updates stop as soon as the watcher record
  disappears — when `wait_for_job.py` removes it on job completion, timeout or
  interruption. The status widget is cleared at that point.
- **Dedupe and interval.** Identical consecutive renders are suppressed without
  consuming the interval; a changed render emits at most once per interval
  boundary.

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `PI_JOB_STATUS_INTERVAL_SECONDS` | `900` (15 min) | Update interval in seconds; shorten in tests. Invalid or non-positive values fall back to 900. |
| `PI_JOB_STATUS_MODEL_SUMMARY` | off | Opt in to one model-generated summary per interval (`1`/`true`/`yes`/`on`). Falls back to the deterministic summary when no model is available or the call fails. |
| `WORKLOG_JOB_PROGRESS_DIR` | `<cwd>/.worklog/tmp/job-progress` | Progress-store root (shared with `job_progress.py` / `wait_for_job.py`); useful for tests or custom layouts. |

A job opts in simply by being waited on with `PI_SESSION_ID` set (see
`skill/shared/wait_for_job.py`): the waiter publishes the session watcher
record and removes it when the wait ends. Jobs publish richer updates with
`skill/shared/job_progress.py` (`set`/`step`/`update`/`complete`).

## Injection channel — why not `sendUserMessage`

Updates use only the documented **non-turn-starting** channels:

- `ctx.ui.setWidget` and `ctx.ui.notify` — immediate visibility while the
  blocking wait tool call is still running;
- `pi.appendEntry` plus a custom entry renderer (`registerEntryRenderer`) —
  durable transcript record that does **not** enter LLM context.

`pi.sendUserMessage` is never called. Sending a user message would start a new
turn (or, mid-run, require a delivery mode that steers/restarts the in-flight
run) — the status update must be an observation, never an action on the job or
the agent.

## Files

- `index.ts` — thin `ExtensionAPI` adapter (events + entry renderer)
- `controller.js` — timer lifecycle, hybrid data source, optional model
  summary, injection
- `renderer.js` — pure four-part rendering and interval/dedupe gate
- `watcher.js` — session-scoped watcher/progress reader and log tail

## Install

`scripts/install_pi.sh` symlinks every `pi-client/*` directory containing an
`index.ts` into `~/.pi/agent/extensions/`, so this extension is wired with no
script change. Run `/reload` inside pi (or restart pi) to load it; `/extensions`
should list `job-status-updates`.

Unit tests run in the project suite (`tests/node/test-job-status-renderer.mjs`,
`tests/node/test-job-status-updates.mjs`).
