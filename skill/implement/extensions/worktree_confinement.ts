/**
 * Pi extension: pre-edit worktree confinement (SA-0MX0G2AL0007WKPX).
 *
 * Blocks `write`/`edit` tool calls whose target resolves outside the driven
 * child's declared worktree (`IMPLEMENT_WORKTREE_PATH`), *before* the write
 * lands in the shared main checkout or a sibling item's worktree.
 *
 * The judgement lives in `worktree_confinement.js` (no pi imports, driven by
 * the plain-Node harness) and defers the actual verdict to
 * `implement.py confinement-check`; this file only wires the `tool_call`
 * handler into Pi, using `isToolCallEventType` to narrow `write`/`edit`.
 *
 * `--no-extensions` in the driven child spawner (`_default_session_spawner`,
 * `_pane_session_spawner`) disables extension *discovery*, but Pi still loads
 * an explicit `-e <path>` — which is how the driver loads this file.
 */

import { isToolCallEventType } from "@earendil-works/pi-coding-agent";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { checkWriteTarget } from "./worktree_confinement.js";

export default function (pi: ExtensionAPI) {
	pi.on("tool_call", async (event, ctx) => {
		if (
			!isToolCallEventType("write", event) &&
			!isToolCallEventType("edit", event)
		) {
			return undefined;
		}
		return checkWriteTarget(event.toolName, event.input.path, ctx?.cwd);
	});
}
