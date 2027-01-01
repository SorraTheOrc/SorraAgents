/**
 * Release-gate work-item filing tests (SA-0MYASQVO9009HJ5V).
 *
 * The gate used to build `wl create --title "Release documentation review"`
 * unconditionally, so every release doc review minted a same-titled twin. It
 * now files through the shared identity-aware helper CLI
 * (`skill/shared/finding_filing.py`), identified per project/scope: a repeated
 * filing resolves the existing item and appends an occurrence comment instead
 * of creating another.
 *
 * The argv-shape tests use a fake command runner; the repeat-filing test
 * drives the real helper CLI against a throw-away `wl` store (nothing touches
 * the live worklog).
 */

import { describe, it } from 'node:test';
import assert from 'node:assert/strict';
import { execFileSync, execSync } from 'node:child_process';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

import { makeTempDir } from '../../../tests/helpers/temp-dir.mjs';

const __filename = fileURLToPath(import.meta.url);
const __dirname = dirname(__filename);
const MODULE_PATH = join(__dirname, '..', 'scripts', 'release', 'doc-gate.js');

const docGate = await import(MODULE_PATH);
const { buildWorklogCreateArgv, defaultWorklogBoundary } = docGate;

const REAL_WL = (() => {
  try {
    return execSync('command -v wl', { encoding: 'utf-8' }).trim() || null;
  } catch {
    return null;
  }
})();

function flagValue(argv, name) {
  const index = argv.indexOf(name);
  return index >= 0 ? argv[index + 1] : undefined;
}

function cleanEnv() {
  const env = { ...process.env, GIT_CONFIG_NOSYSTEM: '1' };
  for (const key of Object.keys(env)) {
    if (/^(GIT_|IMPLEMENT_|PI_|WL_)/.test(key)) delete env[key];
  }
  return env;
}

describe('buildWorklogCreateArgv (shared helper CLI filing)', () => {
  it('invokes the finding_filing.py helper CLI with the release review identity', () => {
    const argv = buildWorklogCreateArgv({ title: 'Release documentation review' });

    assert.equal(argv[0], 'python3');
    assert.match(argv[1], /skill\/shared\/finding_filing\.py$/);
    assert.equal(flagValue(argv, '--code'), 'DOC-REVIEW-RELEASE');
    assert.equal(flagValue(argv, '--file'), 'README.md');
    assert.equal(flagValue(argv, '--title'), 'Release documentation review');
    assert.equal(flagValue(argv, '--issue-type'), 'task');
    assert.ok(argv.includes('--json'));
    // Never a bare `wl create` with an unconditional title.
    assert.ok(!(argv[0] === 'wl' && argv[1] === 'create'));
  });

  it('honours a custom identity/title payload for a scoped review', () => {
    const argv = buildWorklogCreateArgv({
      code: 'DOC-REVIEW',
      file: 'docs',
      title: 'Documentation review',
      issueType: 'chore',
      message: 'scoped review',
    });

    assert.equal(flagValue(argv, '--code'), 'DOC-REVIEW');
    assert.equal(flagValue(argv, '--file'), 'docs');
    assert.equal(flagValue(argv, '--title'), 'Documentation review');
    assert.equal(flagValue(argv, '--issue-type'), 'chore');
    assert.equal(flagValue(argv, '--message'), 'scoped review');
  });
});

describe('defaultWorklogBoundary().createItem', () => {
  it('files through the helper CLI and surfaces the resolved item id', () => {
    const argvSeen = [];
    const boundary = defaultWorklogBoundary({
      runCommand: (argv) => {
        argvSeen.push(argv);
        return JSON.stringify({
          identity: 'DOC-REVIEW-RELEASE:README.md',
          item_id: 'SA-0FILED1',
          created: true,
          outcome: 'created',
          item: { id: 'SA-0FILED1', title: 'Release documentation review' },
        });
      },
    });

    const item = boundary.createItem({ title: 'Release documentation review' });

    assert.equal(argvSeen.length, 1);
    assert.equal(flagValue(argvSeen[0], '--code'), 'DOC-REVIEW-RELEASE');
    assert.equal(item.id, 'SA-0FILED1');
    assert.equal(item.title, 'Release documentation review');
    assert.equal(item.created, true);
    assert.equal(item.outcome, 'created');
  });

  it('creates one item and reuses it on repeated filing against a real wl store', async (t) => {
    if (!REAL_WL) {
      t.skip('requires the real wl CLI on PATH for the throwaway worklog store');
      return;
    }
    const root = makeTempDir('doc-gate-filing-');
    const store = join(root, '.worklog');
    const env = cleanEnv();
    execFileSync(
      REAL_WL,
      [
        'init', '--worklog-dir', store, '--prefix', 'DG',
        '--project-name', 'doc gate filing fixture',
        '--auto-export', 'no', '--auto-sync', 'no',
        '--agents-template', 'skip', '--json',
      ],
      { cwd: root, env, encoding: 'utf-8' },
    );

    const boundary = defaultWorklogBoundary({
      runCommand: (argv) => execFileSync(argv[0], argv.slice(1), {
        cwd: root,
        env,
        encoding: 'utf-8',
      }),
    });

    const first = boundary.createItem({});
    const second = boundary.createItem({});

    assert.ok(first.id, 'the first filing creates the review item');
    assert.equal(first.created, true);
    assert.equal(second.id, first.id, 'a repeated filing reuses the same item');
    assert.equal(second.created, false);
    assert.equal(second.outcome, 'reused');

    const items = JSON.parse(execFileSync(
      REAL_WL,
      ['--worklog-dir', store, 'list', '--deleted', '--json'],
      { cwd: root, env, encoding: 'utf-8' },
    )).workItems || [];
    assert.equal(items.length, 1, 'repeated filing must create zero new items');
    assert.equal(items[0].title, 'Release documentation review');
    assert.equal(items[0].findingKey, 'DOC-REVIEW-RELEASE:README.md');

    const comments = JSON.parse(execFileSync(
      REAL_WL,
      ['--worklog-dir', store, 'comment', 'list', first.id, '--json'],
      { cwd: root, env, encoding: 'utf-8' },
    )).comments || [];
    assert.ok(
      comments.some((c) => String(c.comment || '').includes(
        'Finding occurrence: DOC-REVIEW-RELEASE:README.md',
      )),
      'the repeat filing must append an occurrence comment',
    );
  });
});
