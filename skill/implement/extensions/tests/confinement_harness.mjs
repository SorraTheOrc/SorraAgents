/**
 * Node harness for the worktree confinement logic
 * (SA-0MX0G2AL0007WKPX).
 *
 * Drives the real `checkWriteTarget` from `worktree_confinement.js` for one
 * scenario. The `confinement-check` boundary is a stub executable supplied
 * through `IMPLEMENT_CONFINEMENT_CHECK`, so the harness needs neither a git
 * worktree nor the Python policy (that rule is tested once, in Python — the
 * extension only maps the exit code to a block).
 *
 * Usage:
 *   node confinement_harness.mjs --tool write --path <raw path> --cwd <cwd>
 *
 * Prints exactly one JSON line:
 *   {"result": <handler return value or null>, "error": <message or null>}
 *
 * Exit code is 0 whenever the handler ran (blocked or not) and 1 when the
 * harness itself failed, so pytest can tell an extension bug from a block.
 */

import { join } from "node:path";
import { fileURLToPath } from "node:url";

const here = fileURLToPath(new URL(".", import.meta.url));
const { checkWriteTarget } = await import(
	join(here, "..", "worktree_confinement.js")
);

/** @param {string[]} argv */
function parseArgs(argv) {
	/** @type {Record<string, string>} */
	const parsed = { tool: "write", path: "", cwd: process.cwd() };
	for (let index = 0; index < argv.length; index += 1) {
		const token = argv[index];
		if (token === "--tool" || token === "--path" || token === "--cwd") {
			parsed[token.slice(2)] = argv[index + 1] ?? "";
			index += 1;
		}
	}
	return parsed;
}

const args = parseArgs(process.argv.slice(2));

try {
	const result = await checkWriteTarget(args.tool, args.path, args.cwd);
	process.stdout.write(
		`${JSON.stringify({ result: result ?? null, error: null })}\n`,
	);
} catch (error) {
	process.stdout.write(
		`${JSON.stringify({
			result: null,
			error: error instanceof Error ? error.message : String(error),
		})}\n`,
	);
	process.exitCode = 1;
}
