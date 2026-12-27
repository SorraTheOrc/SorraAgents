/**
 * job-status-updates — pi client extension
 *
 * Injects a visible four-part status update into the Pi session that launched
 * a long-running watched job, every 15 minutes by default (configurable):
 *   (a) completed steps, (b) the current running step, (c) remaining steps and
 *   (d) an ETA per remaining major step (job-supplied vs extrapolated labelled).
 *
 * Thin `ExtensionAPI` adapter; all behaviour lives in the dependency-free
 * modules next to it (unit tested with node:test):
 *   - `renderer.js`  — pure four-part rendering and interval/dedupe gate
 *   - `watcher.js`   — session-scoped watcher/progress reader and log tailing
 *   - `controller.js`— timer lifecycle, hybrid data source, optional model
 *                      summary, non-turn-starting injection
 *
 * Injection is deliberately NOT `pi.sendUserMessage`: updates must never start
 * a turn, restart or steer an in-flight run. Immediate visibility uses
 * `ctx.ui.setWidget` + `ctx.ui.notify` (works during the blocking tool call);
 * transcript durability uses `pi.appendEntry` with a custom entry renderer.
 *
 * Install: wired automatically by `scripts/install_pi.sh` (`pi-client/*` glob
 * — the directory is symlinked into `~/.pi/agent/extensions/`). Run `/reload`
 * inside pi to load it in an existing session.
 */

import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { Text } from "@earendil-works/pi-tui";
import {
  ENTRY_TYPE,
  createStatusUpdateController,
  resolveConfig,
} from "./controller.js";

interface JobStatusEntryData {
  text?: string;
  timestamp?: number;
  jobId?: string;
  sessionId?: string;
}

export default function jobStatusUpdatesExtension(pi: ExtensionAPI): void {
  const config = resolveConfig(process.env);
  const controller = createStatusUpdateController({ pi, config });

  pi.registerEntryRenderer(ENTRY_TYPE, (entry, { expanded }, theme) => {
    const data = (entry.data ?? {}) as JobStatusEntryData;
    const text =
      typeof data.text === "string" && data.text.length > 0
        ? data.text
        : "(no status update)";
    const body = expanded ? text : text.split("\n").slice(0, 2).join("\n");
    return new Text(`${theme.fg("accent", "[job-status]")} ${body}`, 0, 0);
  });

  pi.on("session_start", (_event, ctx) => {
    controller.start(ctx);
  });

  pi.on("session_shutdown", () => {
    controller.stop();
  });
}
