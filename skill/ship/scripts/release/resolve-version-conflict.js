#!/usr/bin/env node

/**
 * resolve-version-conflict.js — version-file conflict resolution for the
 * dev→main release merge (SA-0MXCF749C003S2S5).
 *
 * merge-dev-to-main.sh used to settle a version-file conflict with
 * `git checkout --ours "$VERSION_FILE"`, taking the release branch's file
 * wholesale — which discarded EVERY change dev made to the version file since
 * main (npm scripts, fields, key order), not just the version line the
 * resolution is meant to settle.
 *
 * This script takes dev's side of the merge instead (index stage 3, "theirs")
 * and re-applies the release branch's bumped version on top of it, reusing
 * bump-version.js's scoped writers so dev's content survives:
 *   - package.json   → writeVersion (JSON round-trip: dev's fields, scripts
 *                      and key order are preserved; only `version` changes)
 *   - pyproject.toml → replaceProjectVersion (line-based, [project]-scoped:
 *                      every other byte — comments, quoting, line endings —
 *                      is preserved)
 *
 * Fail closed: any problem (file not in conflict, dev side unparseable, no
 * `[project].version`, bad arguments) exits non-zero WITHOUT touching the
 * working tree or the index, so the merge's unresolved-conflict check in
 * merge-dev-to-main.sh still aborts the release. On success the resolved file
 * is written to the working tree but NOT staged — the caller stages it with
 * `git add` once this script exits 0.
 *
 * Usage:
 *   node resolve-version-conflict.js --version-file <path> --version <newVersion> [--repo-root <path>]
 *
 * Options:
 *   --version-file <path>   The conflicted version file (package.json or
 *                           pyproject.toml), relative to the repo root.
 *   --version <version>     The bumped version the release branch computed.
 *   --repo-root <path>      Repository root (default: the current directory).
 *   -h, --help              Show this help message.
 *
 * Exit codes:
 *   0  Resolved — the working tree carries dev's file with the bumped version
 *      (the new version is also printed to stdout); the caller stages it.
 *   1  Error — nothing was resolved; the conflict stands.
 */

import { execFileSync } from 'node:child_process';
import { readFileSync, writeFileSync, mkdtempSync, rmSync, realpathSync } from 'node:fs';
import { basename, join, resolve } from 'node:path';
import { tmpdir } from 'node:os';
import { fileURLToPath } from 'node:url';
import { writeResolvedVersion } from './bump-version.js';

// ── resolveVersionConflictContent ───────────────────────────────────────────

/**
 * Map a version-file path to the version source kind its writer expects.
 *
 * @param {string} versionFile - Path (or bare name) of the version file.
 * @returns {'package.json'|'pyproject.toml'} The writeResolvedVersion kind.
 * @throws {Error} If the file is neither supported version source.
 */
function versionSourceKind(versionFile) {
  const name = basename(versionFile);
  if (name === 'package.json' || name === 'pyproject.toml') return name;
  throw new Error(
    `Unsupported version file '${versionFile}': expected package.json or pyproject.toml.`,
  );
}

/**
 * Return *content* — dev's side of the merge — with the bumped version
 * re-applied, preserving every other dev-side change.
 *
 * The transformation runs in a scratch file through bump-version.js's scoped
 * writers (writeResolvedVersion → writeVersion / writePyprojectVersionFile),
 * so both version sources are handled exactly as the release bump handles
 * them and a failure can never leave a partial write behind.
 *
 * @param {string} content - The dev-side ("theirs") file content.
 * @param {string} versionFile - The version file's path or bare name.
 * @param {string} newVersion - The bumped version to write.
 * @returns {string} The resolved content.
 * @throws {Error} If the version is invalid, the file unsupported, or the
 *   content cannot carry a version (unparseable, no `[project].version`).
 */
export function resolveVersionConflictContent(content, versionFile, newVersion) {
  if (!newVersion || typeof newVersion !== 'string') {
    throw new Error('Invalid new version: must be a non-empty string');
  }
  const kind = versionSourceKind(versionFile);
  const scratch = mkdtempSync(join(tmpdir(), 'resolve-version-conflict-'));
  try {
    const scratchPath = join(scratch, basename(versionFile));
    writeFileSync(scratchPath, content, 'utf-8');
    writeResolvedVersion({ kind, path: scratchPath }, newVersion);
    return readFileSync(scratchPath, 'utf-8');
  } finally {
    rmSync(scratch, { recursive: true, force: true });
  }
}

// ── resolveVersionConflict ──────────────────────────────────────────────────

/**
 * Resolve the version-file conflict in an in-progress merge.
 *
 * Takes dev's side of the merge (index stage 3, "theirs" — dev's copy when
 * the release branch is merging origin/dev into itself) and writes it back
 * with the bumped version re-applied. The file is left UNSTAGED; the caller
 * stages it with `git add` on success.
 *
 * @param {object} options
 * @param {string} [options.repoRoot=process.cwd()] - Repository root.
 * @param {string} options.versionFile - Conflicted version file, relative
 *   to the repo root (package.json or pyproject.toml).
 * @param {string} options.newVersion - The bumped version to write.
 * @returns {string} The resolved content.
 * @throws {Error} On any problem — the working tree and index are left
 *   untouched, so the conflict stands and the release fails closed.
 */
export function resolveVersionConflict({ repoRoot = process.cwd(), versionFile, newVersion } = {}) {
  if (!versionFile) {
    throw new Error('A version file is required (--version-file).');
  }

  // Refuse to resolve anything that is not actually in conflict.
  const unmerged = execFileSync('git', ['ls-files', '-u', '--', versionFile], {
    cwd: repoRoot,
    encoding: 'utf-8',
  });
  if (!unmerged.trim()) {
    throw new Error(`${versionFile} is not in a merge conflict — refusing to resolve.`);
  }

  // Stage 3 is the "theirs" side of the merge: dev's copy of the file.
  const devContent = execFileSync('git', ['show', `:3:${versionFile}`], {
    cwd: repoRoot,
    encoding: 'utf-8',
  });

  // Transform fully before touching the working tree: a failure here leaves
  // the conflicted file (and the unmerged index) exactly as the merge left it.
  const resolved = resolveVersionConflictContent(devContent, versionFile, newVersion);
  writeFileSync(resolve(repoRoot, versionFile), resolved, 'utf-8');
  return resolved;
}

// ── CLI Entry Point ─────────────────────────────────────────────────────────

function printUsage() {
  console.error(`
Usage: node resolve-version-conflict.js [options]

Options:
  --version-file <path>   The conflicted version file (package.json or
                          pyproject.toml), relative to the repo root.
  --version <version>     The bumped version the release branch computed.
  --repo-root <path>      Repository root (default: the current directory).
  -h, --help              Show this help message.
`);
}

function parseArgs(argv) {
  const options = { versionFile: null, newVersion: null, repoRoot: process.cwd() };
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    switch (arg) {
      case '--version-file':
        options.versionFile = argv[++i];
        break;
      case '--version':
        options.newVersion = argv[++i];
        break;
      case '--repo-root':
        options.repoRoot = argv[++i];
        break;
      case '-h':
      case '--help':
        printUsage();
        process.exit(0);
        break;
      default:
        throw new Error(`Unknown argument: ${arg}`);
    }
  }
  if (!options.versionFile) {
    throw new Error('Missing required argument: --version-file');
  }
  if (!options.newVersion) {
    throw new Error('Missing required argument: --version');
  }
  return options;
}

function main() {
  let options;
  try {
    options = parseArgs(process.argv.slice(2));
  } catch (err) {
    console.error(err.message);
    printUsage();
    process.exit(1);
  }

  try {
    resolveVersionConflict(options);
    console.log(options.newVersion);
  } catch (err) {
    console.error(`Version conflict resolution failed: ${err.message}`);
    process.exit(1);
  }
}

// Allow both import (ESM) and direct CLI execution. realpathSync on both
// sides handles symlinked install paths (same pattern as bump-version.js).
const isMainModule = process.argv[1] &&
  (realpathSync(fileURLToPath(import.meta.url)) === realpathSync(resolve(process.argv[1])));

if (isMainModule) {
  main();
}