/**
 * worktree_confinement.js
 *
 * Pre-edit worktree confinement for driven child sessions (SA-0MX0G2AL0007WKPX).
 *
 * `implement.py` refuses a driven child at its next command when that command
 * resolves outside the child's declared worktree (`IMPLEMENT_WORKTREE_PATH`,
 * enforced by the `_main` chokepoint). That is too late for a stray
 * `write`/`edit` tool call: it never passes through `implement.py`, so it can
 * dirty the shared main checkout (or a sibling item's worktree) before the
 * after-the-fact placement scan notices — stalling every other session's
 * `finish`. This module judges a write target *before* the write happens.
 *
 * It deliberately holds **no path policy of its own**. It normalises the tool
 * input's target (relative paths resolve against the session cwd, exactly as
 * the built-in tools resolve them) and asks the one authority:
 *
 *     python3 <skill>/implement/scripts/implement.py confinement-check --path <target>
 *
 * `confinement-check` prints the JSON verdict and exits non-zero when the path
 * is outside the declared worktree, so the rule is implemented and tested once
 * in Python (`_confinement_verdict`). Fail modes:
 *
 * - `IMPLEMENT_WORKTREE_PATH` unset → no-op (non-driven sessions are
 *   unchanged, and the checker is never spawned).
 * - set but unusable, or the checker cannot run → **fail closed** (block): a
 *   declaration that cannot be verified must never silently disable the guard.
 * - `bash` tool calls are **not** inspected: a shell redirect cannot be
 *   classified reliably. The after-the-fact `_child_main_checkout_violation`
 *   scan and the finish gate remain the backstop for that route.
 *
 * This module has NO pi imports, so it can be driven by plain Node in the
 * harness (`extensions/tests/confinement_harness.mjs`) — the same split as
 * `pi-client/proxy-sse-signals` (`index.ts` wiring + `sse-signals.js` logic).
 */

import { execFile } from "node:child_process";
import { homedir } from "node:os";
import { dirname, isAbsolute, join, resolve as resolvePath } from "node:path";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";

const execFileAsync = promisify(execFile);

/** The driven child's declared worktree (exported by `phase_drive`). */
export const WORKTREE_ENV = "IMPLEMENT_WORKTREE_PATH";

/**
 * Test seam: an executable used instead of `python3 <implement.py>`.
 *
 * The node harness points this at a stub `confinement-check` so the tests
 * never need a real git worktree; production leaves it unset.
 */
export const CHECKER_ENV = "IMPLEMENT_CONFINEMENT_CHECK";

/** Starlette-style tools whose target this module inspects. */
export const INSPECTED_TOOLS = ["write", "edit"];

/** Bounds the check so a hung interpreter cannot wedge a turn. */
const CHECK_TIMEOUT_MS = 15_000;

/** Unicode spaces the built-in tools normalise before resolving a path. */
const UNICODE_SPACES = /[\u00A0\u2000-\u200A\u202F\u205F\u3000]/g;

/** The bundled policy query, resolved relative to this module's directory. */
export function implementScriptPath() {
	return resolvePath(
		dirname(fileURLToPath(import.meta.url)),
		"..",
		"scripts",
		"implement.py",
	);
}

/**
 * Resolve a tool's `path` input the way the built-in write/edit tools do:
 * normalise unicode spaces, strip a leading `@` (file mention), expand `~`,
 * accept `file://` URLs and resolve relative paths against the session cwd.
 *
 * @param {string} raw
 * @param {string} cwd
 * @returns {string} absolute target path
 */
export function resolveTarget(raw, cwd) {
	let value = raw.replace(UNICODE_SPACES, " ");
	if (value.startsWith("@")) value = value.slice(1);
	if (value === "~") value = homedir();
	else if (value.startsWith("~/")) value = join(homedir(), value.slice(2));
	else if (value.startsWith("file://")) value = fileURLToPath(value);
	return isAbsolute(value) ? resolvePath(value) : resolvePath(cwd, value);
}

/**
 * @param {string | undefined} text
 * @returns {object | null}
 */
function parseVerdict(text) {
	if (!text) return null;
	try {
		const parsed = JSON.parse(text);
		return parsed && typeof parsed === "object" ? parsed : null;
	} catch {
		return null;
	}
}

/**
 * Ask the single policy authority; any failure is a refusal (fail closed).
 *
 * @param {string} target
 * @returns {Promise<{allowed: boolean, verdict: object | null, detail: string}>}
 */
async function classify(target) {
	const override = process.env[CHECKER_ENV];
	const command = override || "python3";
	const argv = override
		? ["confinement-check", "--path", target]
		: [implementScriptPath(), "confinement-check", "--path", target];
	try {
		const { stdout } = await execFileAsync(command, argv, {
			encoding: "utf8",
			timeout: CHECK_TIMEOUT_MS,
		});
		return { allowed: true, verdict: parseVerdict(stdout), detail: "" };
	} catch (error) {
		const failure = error || {};
		const detail = String(
			failure.stderr ||
				failure.stdout ||
				failure.message ||
				"the confinement check failed",
		)
			.trim()
			.split("\n")
			.slice(-4)
			.join(" ");
		return { allowed: false, verdict: parseVerdict(failure.stdout), detail };
	}
}

/**
 * The refusal: names the declared worktree *and* the refused target.
 *
 * @param {string} target
 * @param {{verdict: object | null, detail: string}} outcome
 * @returns {string}
 */
export function refusalReason(target, outcome) {
	const declared =
		outcome.verdict?.worktree || process.env[WORKTREE_ENV] || "(unset)";
	const refused = outcome.verdict?.cwd || target;
	const why =
		outcome.verdict?.reason ||
		outcome.detail ||
		"confinement-check refused the path";
	return (
		`Driven-child confinement: this session is confined to its worktree ` +
		`${declared}, so ${refused} must not be written. ${why}. ` +
		`Re-target the edit inside ${declared} — never the main checkout, a ` +
		`sibling item's worktree, or a path outside it.`
	);
}

/**
 * True when a tool call's target should be inspected.
 *
 * @param {string | undefined} toolName
 * @returns {boolean}
 */
export function handlesToolCall(toolName) {
	return INSPECTED_TOOLS.includes(toolName);
}

/**
 * Judge one tool call's target. Returns `undefined` to allow the call.
 *
 * @param {string | undefined} toolName
 * @param {unknown} rawPath  the tool input's `path`
 * @param {string | undefined} cwd  the session cwd (relative targets)
 * @returns {Promise<{block: true, reason: string} | undefined>}
 */
export async function checkWriteTarget(toolName, rawPath, cwd) {
	if (!handlesToolCall(toolName)) return undefined;
	// Non-driven session: unchanged behaviour, and no subprocess spawn.
	if (process.env[WORKTREE_ENV] === undefined) return undefined;

	if (typeof rawPath !== "string" || rawPath.length === 0) {
		return {
			block: true,
			reason:
				`Driven-child confinement: cannot determine this ${toolName} ` +
				`target, and this session is confined to ` +
				`${process.env[WORKTREE_ENV]}. Pass an explicit path inside the worktree.`,
		};
	}

	const target = resolveTarget(rawPath, cwd || process.cwd());
	const outcome = await classify(target);
	if (outcome.allowed) return undefined;
	return { block: true, reason: refusalReason(target, outcome) };
}
