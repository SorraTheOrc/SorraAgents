/**
 * Tests for resolve-version-conflict.js (SA-0MXCF749C003S2S5) — version-file
 * conflict resolution for the dev→main release merge.
 *
 * The regression these lock down: merge-dev-to-main.sh used to settle a
 * version-file conflict with `git checkout --ours`, discarding EVERY dev-side
 * change to the version file (npm scripts, fields, key order), not just the
 * version line. The fixture repos below replay the release pipeline shape —
 * main has an old version file, dev adds a script/field, the release branch
 * bumps — and assert the dev addition survives and the version equals the
 * bumped value, for both version sources (package.json, pyproject.toml).
 *
 * Fixtures are throwaway git repos in tmpdir driven through the same git
 * plumbing the shell script uses. No network, no live worklog.
 */

import { describe, test, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdtempSync, readFileSync, writeFileSync, rmSync } from 'node:fs';
import { join, dirname } from 'node:path';
import { tmpdir } from 'node:os';
import { fileURLToPath } from 'node:url';
import { hermeticGitEnv } from '../../skill/shared/git_env.mjs';

const __filename = fileURLToPath(import.meta.url);
const RELEASE_DIR = join(dirname(__filename), '../../skill/ship/scripts/release');
const RESOLVE_SCRIPT = join(RELEASE_DIR, 'resolve-version-conflict.js');
const BUMP_SCRIPT = join(RELEASE_DIR, 'bump-version.js');

const { resolveVersionConflictContent } = await import(RESOLVE_SCRIPT);

// ── Helpers ─────────────────────────────────────────────────────────────────

const tempDirs = [];
after(() => {
  for (const dir of tempDirs) rmSync(dir, { recursive: true, force: true });
});

function git(dir, args, { ok = true } = {}) {
  // Hermetic: a fixture must never inherit the finish gate's GIT_INDEX_FILE
  // (SA-0MVYS34QF000AWQX) — it would write into the gate's index.
  const res = spawnSync('git', args, { cwd: dir, encoding: 'utf-8', env: hermeticGitEnv() });
  if (ok && res.status !== 0) throw new Error(`git ${args.join(' ')} failed: ${res.stderr}`);
  return res;
}

/** Run a release script against a fixture repo (hermetic env, fixture cwd). */
function releaseNode(script, args, dir) {
  return spawnSync('node', [script, ...args], { cwd: dir, encoding: 'utf-8', env: hermeticGitEnv() });
}

function makeRepo() {
  const dir = mkdtempSync(join(tmpdir(), 'resolve-version-conflict-'));
  tempDirs.push(dir);
  git(dir, ['init']);
  git(dir, ['checkout', '-b', 'main']);
  git(dir, ['config', 'user.email', 'fixture@example.com']);
  git(dir, ['config', 'user.name', 'Fixture']);
  return dir;
}

function commitAll(dir, message) {
  git(dir, ['add', '-A']);
  git(dir, ['commit', '-m', message]);
}

/**
 * Cut a release branch from main and bump the version with the real
 * bump-version.js (the same step merge-dev-to-main.sh performs before the
 * merge). Returns the bumped version.
 */
function bumpReleaseBranch(dir, bump) {
  git(dir, ['checkout', '-b', 'release/dev-to-main-fixture', 'main']);
  const bumpResult = releaseNode(BUMP_SCRIPT, ['--bump', bump], dir);
  assert.equal(bumpResult.status, 0, `bump failed: ${bumpResult.stderr}`);
  const newVersion = bumpResult.stdout.trim();
  git(dir, ['add', '-A']);
  git(dir, ['commit', '-m', `Bump version to v${newVersion}`]);
  return newVersion;
}

/** Merge dev into the release branch, tolerating a conflict (as the script does). */
function mergeDev(dir) {
  return git(dir, ['merge', '--no-ff', 'dev', '-m', 'Merge origin/dev into main (automated)'], { ok: false });
}

/** Run the resolver and stage the file, mirroring merge-dev-to-main.sh. */
function resolveAndStage(dir, versionFile, newVersion) {
  const res = releaseNode(RESOLVE_SCRIPT, ['--version-file', versionFile, '--version', newVersion], dir);
  if (res.status === 0) git(dir, ['add', versionFile]);
  return res;
}

// ── resolveVersionConflictContent (pure) ────────────────────────────────────

describe('resolveVersionConflictContent', () => {
  test('rewrites only the [project].version line in pyproject.toml', () => {
    const content = '# fixture\n[project]\nname = "x"\nversion = "0.1.1"\ndependencies = []\n';
    const out = resolveVersionConflictContent(content, 'pyproject.toml', '0.2.0');
    assert.equal(out, '# fixture\n[project]\nname = "x"\nversion = "0.2.0"\ndependencies = []\n');
  });

  test('package.json: keeps dev fields, scripts and key order, bumps version', () => {
    const content = [
      '{',
      '  "name": "x",',
      '  "version": "0.1.1",',
      '  "license": "MIT",',
      '  "scripts": { "test:e2e:changed": "echo changed" }',
      '}',
      '',
    ].join('\n');
    const out = resolveVersionConflictContent(content, 'package.json', '0.2.0');
    const parsed = JSON.parse(out);
    assert.equal(parsed.version, '0.2.0');
    assert.equal(parsed.license, 'MIT');
    assert.equal(parsed.scripts['test:e2e:changed'], 'echo changed');
    assert.deepEqual(Object.keys(parsed), ['name', 'version', 'license', 'scripts']);
  });

  test('rejects an empty or non-string version', () => {
    assert.throws(() => resolveVersionConflictContent('{}', 'package.json', ''), /version/i);
    assert.throws(() => resolveVersionConflictContent('{}', 'package.json', null), /version/i);
  });

  test('rejects an unsupported version file', () => {
    assert.throws(() => resolveVersionConflictContent('x', 'Cargo.toml', '1.0.0'), /package\.json or pyproject\.toml/);
  });

  test('propagates a parse failure for an unparseable package.json', () => {
    assert.throws(() => resolveVersionConflictContent('{ broken', 'package.json', '1.0.0'));
  });
});

// ── Fixture-repo regression tests (AC 1–4) ──────────────────────────────────

describe('package.json conflict resolution (AC 1, 3)', () => {
  test('keeps every dev-side change and the bumped version', () => {
    const dir = makeRepo();
    writeFileSync(join(dir, 'package.json'), `${JSON.stringify({ name: 'fixture', version: '0.1.0' }, null, 2)}\n`);
    commitAll(dir, 'base');

    git(dir, ['checkout', '-b', 'dev']);
    writeFileSync(join(dir, 'package.json'), `${JSON.stringify({
      name: 'fixture',
      version: '0.1.1',
      license: 'MIT',
      scripts: { 'test:e2e:changed': 'echo changed', 'test:e2e:llm': 'echo llm' },
    }, null, 2)}\n`);
    commitAll(dir, 'dev: add e2e scripts and license');

    git(dir, ['checkout', 'main']);
    const newVersion = bumpReleaseBranch(dir, 'minor');
    assert.equal(newVersion, '0.2.0');

    const merge = mergeDev(dir);
    assert.notEqual(merge.status, 0, 'the version line should conflict');

    const res = resolveAndStage(dir, 'package.json', newVersion);
    assert.equal(res.status, 0, `resolution failed: ${res.stderr}`);
    git(dir, ['commit', '--no-edit']);

    const merged = JSON.parse(readFileSync(join(dir, 'package.json'), 'utf-8'));
    assert.equal(merged.version, '0.2.0', 'version must equal the bumped value');
    assert.equal(merged.license, 'MIT', 'dev-side license must survive');
    assert.equal(merged.scripts['test:e2e:changed'], 'echo changed', 'dev-side script must survive');
    assert.equal(merged.scripts['test:e2e:llm'], 'echo llm', 'dev-side script must survive');
    assert.equal(merged.name, 'fixture');
  });
});

describe('pyproject.toml conflict resolution (AC 2)', () => {
  test('keeps dev-side changes and the bumped version', () => {
    const dir = makeRepo();
    writeFileSync(join(dir, 'pyproject.toml'), '[project]\nname = "fixture"\nversion = "0.1.0"\n');
    commitAll(dir, 'base');

    git(dir, ['checkout', '-b', 'dev']);
    writeFileSync(join(dir, 'pyproject.toml'), [
      '# fixture project',
      '[project]',
      'name = "fixture"',
      'version = "0.1.1"',
      'dependencies = ["requests>=2.0"]',
      '',
    ].join('\n'));
    commitAll(dir, 'dev: add dependency and comment');

    git(dir, ['checkout', 'main']);
    const newVersion = bumpReleaseBranch(dir, 'minor');
    assert.equal(newVersion, '0.2.0');

    const merge = mergeDev(dir);
    assert.notEqual(merge.status, 0, 'the version line should conflict');

    const res = resolveAndStage(dir, 'pyproject.toml', newVersion);
    assert.equal(res.status, 0, `resolution failed: ${res.stderr}`);
    git(dir, ['commit', '--no-edit']);

    const merged = readFileSync(join(dir, 'pyproject.toml'), 'utf-8');
    assert.match(merged, /version = "0\.2\.0"/, 'version must equal the bumped value');
    assert.match(merged, /dependencies = \["requests>=2\.0"\]/, 'dev-side dependency must survive');
    assert.match(merged, /^# fixture project$/m, 'dev-side comment must survive');
  });
});

describe('fail-closed behaviour (AC 3)', () => {
  test('a conflict on a non-version file is never resolved', () => {
    const dir = makeRepo();
    writeFileSync(join(dir, 'package.json'), `${JSON.stringify({ name: 'fixture', version: '0.1.0' }, null, 2)}\n`);
    writeFileSync(join(dir, 'README.md'), '# base\n');
    commitAll(dir, 'base');

    git(dir, ['checkout', '-b', 'dev']);
    writeFileSync(join(dir, 'README.md'), '# dev version\n');
    commitAll(dir, 'dev: change readme only');

    // main diverges from dev on the same file, so the release branch (cut
    // from main) conflicts with dev on README.md — a non-version file.
    git(dir, ['checkout', 'main']);
    writeFileSync(join(dir, 'README.md'), '# main version\n');
    commitAll(dir, 'main: change readme too');

    const newVersion = bumpReleaseBranch(dir, 'patch');

    const merge = mergeDev(dir);
    assert.notEqual(merge.status, 0, 'README should conflict');
    // The version file auto-merged (dev never touched it) — the resolver must
    // refuse to "resolve" a file that is not in conflict.
    const res = releaseNode(RESOLVE_SCRIPT, ['--version-file', 'package.json', '--version', newVersion], dir);
    assert.notEqual(res.status, 0, 'resolver must refuse a non-conflicted file');

    const unmerged = git(dir, ['ls-files', '-u']).stdout;
    assert.match(unmerged, /README\.md/, 'the non-version conflict must stand');
    assert.doesNotMatch(unmerged, /package\.json/);
  });

  test('an unparseable dev-side version file leaves the conflict standing', () => {
    const dir = makeRepo();
    writeFileSync(join(dir, 'package.json'), '{\n  "name": "fixture",\n  "version": "0.1.0"\n}\n');
    commitAll(dir, 'base');

    git(dir, ['checkout', '-b', 'dev']);
    writeFileSync(join(dir, 'package.json'), '{\n  "name": "fixture",\n  "version": "0.1.1",\n  broken:\n}\n');
    commitAll(dir, 'dev: broken json');

    git(dir, ['checkout', 'main']);
    const newVersion = bumpReleaseBranch(dir, 'minor');

    const merge = mergeDev(dir);
    assert.notEqual(merge.status, 0);

    const res = releaseNode(RESOLVE_SCRIPT, ['--version-file', 'package.json', '--version', newVersion], dir);
    assert.notEqual(res.status, 0, 'resolution must fail closed on unparseable content');

    const unmerged = git(dir, ['ls-files', '-u']).stdout;
    assert.match(unmerged, /package\.json/, 'the conflict must remain unresolved');
    const worktree = readFileSync(join(dir, 'package.json'), 'utf-8');
    assert.match(worktree, /<{7}/, 'the conflicted working tree must be left untouched');
  });

  test('the CLI rejects missing arguments', () => {
    const dir = makeRepo();
    const res = releaseNode(RESOLVE_SCRIPT, ['--version', '1.0.0'], dir);
    assert.notEqual(res.status, 0);
    assert.match(res.stderr, /--version-file/i);
  });
});

describe('no dev change to the version file (AC 4)', () => {
  test('the merge auto-resolves and the file is byte-identical to the bump', () => {
    const dir = makeRepo();
    writeFileSync(join(dir, 'package.json'), `${JSON.stringify({ name: 'fixture', version: '0.1.0' }, null, 2)}\n`);
    writeFileSync(join(dir, 'README.md'), '# base\n');
    commitAll(dir, 'base');

    git(dir, ['checkout', '-b', 'dev']);
    writeFileSync(join(dir, 'README.md'), '# base\ndev notes\n');
    commitAll(dir, 'dev: docs only');

    git(dir, ['checkout', 'main']);
    const newVersion = bumpReleaseBranch(dir, 'patch');
    const bumpedBytes = readFileSync(join(dir, 'package.json'), 'utf-8');

    const merge = mergeDev(dir);
    assert.equal(merge.status, 0, 'no conflict expected — the resolver is never invoked');
    assert.equal(readFileSync(join(dir, 'package.json'), 'utf-8'), bumpedBytes,
      'byte-identical to today\u2019s behaviour (the release bump alone)');
    assert.equal(JSON.parse(readFileSync(join(dir, 'package.json'), 'utf-8')).version, newVersion);
  });
});