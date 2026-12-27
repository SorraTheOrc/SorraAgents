/**
 * Tests for resolve-version-conflict.js (SA-0MXCF749C003S2S5) — mirrored,
 * skill-local copy of tests/node/test-resolve-version-conflict.mjs.
 *
 * The ship skill ships its own concise test copies so the skill can be
 * validated standalone (CI runs the authoritative copy under tests/node/).
 * Covers the regression these lock down: the dev→main merge used to settle a
 * version-file conflict with `git checkout --ours`, discarding every dev-side
 * change (scripts, fields, key order). Fixture repos replay the release
 * pipeline shape — main old version, dev adds a script/field, release bumps —
 * and assert the dev addition survives with the bumped version, for both
 * version sources, plus the fail-closed paths.
 *
 * Fixtures are throwaway git repos in tmpdir. No network, no live worklog.
 */

import { describe, test, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { mkdtempSync, readFileSync, writeFileSync, rmSync } from 'node:fs';
import { join, dirname } from 'node:path';
import { tmpdir } from 'node:os';
import { fileURLToPath } from 'node:url';
import { hermeticGitEnv } from '../../shared/git_env.mjs';

const __filename = fileURLToPath(import.meta.url);
const RELEASE_DIR = join(dirname(__filename), '..', 'scripts', 'release');
const RESOLVE_SCRIPT = join(RELEASE_DIR, 'resolve-version-conflict.js');
const BUMP_SCRIPT = join(RELEASE_DIR, 'bump-version.js');

const { resolveVersionConflictContent } = await import(RESOLVE_SCRIPT);

const tempDirs = [];
after(() => {
  for (const dir of tempDirs) rmSync(dir, { recursive: true, force: true });
});

function git(dir, args, { ok = true } = {}) {
  const res = spawnSync('git', args, { cwd: dir, encoding: 'utf-8', env: hermeticGitEnv() });
  if (ok && res.status !== 0) throw new Error(`git ${args.join(' ')} failed: ${res.stderr}`);
  return res;
}

function releaseNode(script, args, dir) {
  return spawnSync('node', [script, ...args], { cwd: dir, encoding: 'utf-8', env: hermeticGitEnv() });
}

function makeRepo() {
  const dir = mkdtempSync(join(tmpdir(), 'resolve-version-conflict-skill-'));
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

/** Cut a release branch from main and bump with the real bump-version.js. */
function bumpReleaseBranch(dir, bump) {
  git(dir, ['checkout', '-b', 'release/dev-to-main-fixture', 'main']);
  const bumpResult = releaseNode(BUMP_SCRIPT, ['--bump', bump], dir);
  assert.equal(bumpResult.status, 0, `bump failed: ${bumpResult.stderr}`);
  const newVersion = bumpResult.stdout.trim();
  git(dir, ['add', '-A']);
  git(dir, ['commit', '-m', `Bump version to v${newVersion}`]);
  return newVersion;
}

function mergeDev(dir) {
  return git(dir, ['merge', '--no-ff', 'dev', '-m', 'Merge origin/dev into main (automated)'], { ok: false });
}

describe('resolveVersionConflictContent', () => {
  test('rewrites only the [project].version line in pyproject.toml', () => {
    const content = '# fixture\n[project]\nname = "x"\nversion = "0.1.1"\ndependencies = []\n';
    assert.equal(
      resolveVersionConflictContent(content, 'pyproject.toml', '0.2.0'),
      '# fixture\n[project]\nname = "x"\nversion = "0.2.0"\ndependencies = []\n',
    );
  });

  test('rejects an empty version and unsupported files', () => {
    assert.throws(() => resolveVersionConflictContent('{}', 'package.json', ''), /version/i);
    assert.throws(() => resolveVersionConflictContent('x', 'Cargo.toml', '1.0.0'), /package\.json or pyproject\.toml/);
  });
});

describe('fixture-repo regression (AC 1–4)', () => {
  test('package.json: dev-side scripts/fields survive with the bumped version', () => {
    const dir = makeRepo();
    writeFileSync(join(dir, 'package.json'), `${JSON.stringify({ name: 'fixture', version: '0.1.0' }, null, 2)}\n`);
    commitAll(dir, 'base');

    git(dir, ['checkout', '-b', 'dev']);
    writeFileSync(join(dir, 'package.json'), `${JSON.stringify({
      name: 'fixture',
      version: '0.1.1',
      license: 'MIT',
      scripts: { 'test:e2e:changed': 'echo changed' },
    }, null, 2)}\n`);
    commitAll(dir, 'dev: add script and license');

    git(dir, ['checkout', 'main']);
    const newVersion = bumpReleaseBranch(dir, 'minor');
    assert.notEqual(mergeDev(dir).status, 0, 'the version line should conflict');

    const res = releaseNode(RESOLVE_SCRIPT, ['--version-file', 'package.json', '--version', newVersion], dir);
    assert.equal(res.status, 0, `resolution failed: ${res.stderr}`);
    git(dir, ['add', 'package.json']);
    git(dir, ['commit', '--no-edit']);

    const merged = JSON.parse(readFileSync(join(dir, 'package.json'), 'utf-8'));
    assert.equal(merged.version, '0.2.0');
    assert.equal(merged.license, 'MIT');
    assert.equal(merged.scripts['test:e2e:changed'], 'echo changed');
  });

  test('pyproject.toml: dev-side changes survive with the bumped version', () => {
    const dir = makeRepo();
    writeFileSync(join(dir, 'pyproject.toml'), '[project]\nname = "fixture"\nversion = "0.1.0"\n');
    commitAll(dir, 'base');

    git(dir, ['checkout', '-b', 'dev']);
    writeFileSync(join(dir, 'pyproject.toml'), '# fixture\n[project]\nname = "fixture"\nversion = "0.1.1"\ndependencies = ["requests>=2.0"]\n');
    commitAll(dir, 'dev: add dependency');

    git(dir, ['checkout', 'main']);
    const newVersion = bumpReleaseBranch(dir, 'minor');
    assert.notEqual(mergeDev(dir).status, 0);

    const res = releaseNode(RESOLVE_SCRIPT, ['--version-file', 'pyproject.toml', '--version', newVersion], dir);
    assert.equal(res.status, 0, `resolution failed: ${res.stderr}`);
    git(dir, ['add', 'pyproject.toml']);
    git(dir, ['commit', '--no-edit']);

    const merged = readFileSync(join(dir, 'pyproject.toml'), 'utf-8');
    assert.match(merged, /version = "0\.2\.0"/);
    assert.match(merged, /dependencies = \["requests>=2\.0"\]/);
    assert.match(merged, /^# fixture$/m);
  });

  test('a non-version conflict is never resolved (fail closed)', () => {
    const dir = makeRepo();
    writeFileSync(join(dir, 'package.json'), `${JSON.stringify({ name: 'fixture', version: '0.1.0' }, null, 2)}\n`);
    writeFileSync(join(dir, 'README.md'), '# base\n');
    commitAll(dir, 'base');

    git(dir, ['checkout', '-b', 'dev']);
    writeFileSync(join(dir, 'README.md'), '# dev version\n');
    commitAll(dir, 'dev: readme only');

    // main diverges from dev on the same file, so the release branch (cut
    // from main) conflicts with dev on README.md — a non-version file.
    git(dir, ['checkout', 'main']);
    writeFileSync(join(dir, 'README.md'), '# main version\n');
    commitAll(dir, 'main: change readme too');

    const newVersion = bumpReleaseBranch(dir, 'patch');
    assert.notEqual(mergeDev(dir).status, 0, 'README should conflict');

    const res = releaseNode(RESOLVE_SCRIPT, ['--version-file', 'package.json', '--version', newVersion], dir);
    assert.notEqual(res.status, 0, 'resolver must refuse a non-conflicted file');
    assert.match(git(dir, ['ls-files', '-u']).stdout, /README\.md/);
  });

  test('dev untouched version file: merge auto-resolves, byte-identical', () => {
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

    assert.equal(mergeDev(dir).status, 0, 'no conflict expected');
    assert.equal(readFileSync(join(dir, 'package.json'), 'utf-8'), bumpedBytes);
    assert.equal(JSON.parse(readFileSync(join(dir, 'package.json'), 'utf-8')).version, newVersion);
  });
});