/**
 * Unit tests for the release documentation gate module
 * (skill/ship/scripts/release/doc-gate.js).
 *
 * Authored test-first against the contract in SA-0MXKAJC83003ZUAT
 * (Features 1-2). Every boundary is injected, so no test touches the live
 * worklog, the live docs, a real git repository or the network.
 *
 * Contract pinned here:
 *   - DOC_GATE_EXIT_CODE === 15; DEFAULT_AUTHOR_MODEL === 'Local Proxy/author'.
 *   - classifyItemVerdict(item, evidence) returns
 *       { id, verdict: 'documented'|'missing'|'partial'|'not-applicable',
 *         blocking, docFile, heading, anchor, reason }
 *     where `missing` and `partial` block, `not-applicable` requires a
 *     non-empty reason (never silently skipped), absent evidence classifies
 *     as `missing`, and an unknown verdict is rejected.
 *   - resolveAuthorModel({ model, env }) precedence:
 *       explicit model > env.DOC_REVIEW_MODEL > DEFAULT_AUTHOR_MODEL.
 *   - guardWorklogImmutability(worklog) delegates reads, item creation and
 *     comments, and throws WorklogImmutabilityError on any work-item title,
 *     description or acceptance-criteria mutation before the underlying
 *     worklog is called.
 *   - runDocGate({ version, getCandidateItemsFn, assessCompleteness,
 *       runDocReview, worklog, git, model, env, skipDocReview, logWarning }):
 *       * validates each item via assessCompleteness -> classifyItemVerdict;
 *       * passes the blocking gaps and the guarded worklog to runDocReview;
 *       * re-validates items that were blocking and fails with exit code 15
 *         when any blocking verdict remains;
 *       * a doc-review failure (including an unreachable author model), a
 *         refused worklog mutation or a failed push to dev is exit code 15,
 *         never a skipped pass;
 *       * a successful editing-pass commit is pushed fast-forward to dev
 *         (`git push origin HEAD:refs/heads/dev`, never main, never forced) so
 *         the release merge captures it;
 *       * returns { ok, exitCode, verdicts, hasBlockingItems, changed,
 *         changedFiles, commitHash, workItemId, pushed, error?, skipped?,
 *         warning? }.
 *
 * The runDocReview boundary returns the doc-review release report shape used
 * by `doc_review.py --release --json`:
 *   { changed, changed_files, commit: { hash } | null,
 *     work_item: { id } | null }.
 */

import { describe, it as nodeIt } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, writeFileSync } from 'node:fs';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';

import { makeTempDir } from '../../../tests/helpers/temp-dir.mjs';
import { hermeticGitEnv } from '../../../tests/helpers/hermeticGitEnv.mjs';

const __filename = fileURLToPath(import.meta.url);
const __dirname = dirname(__filename);
const MODULE_PATH = join(__dirname, '..', 'scripts', 'release', 'doc-gate.js');

// ── Test-first red guard (SA-0MXN5RNMS002LW7U) ───────────────────────────────
//
// `skill/ship/scripts/release/doc-gate.js` is delivered by the implementation
// children (SA-0MXN5RUOQ001KYE1, SA-0MXN5S1N0005SA16). Until it exists, the
// tests below still execute and fail RED, but are registered as `todo` so the
// dev suite stays green. The guard clears itself the moment the module lands,
// at which point every assertion is enforced normally.
let docGate = null;
let docGateImportError = null;
try {
  docGate = await import(MODULE_PATH);
} catch (err) {
  docGateImportError = err;
}
const RED_FIRST = docGate === null;

/** Register a test that runs red-first (todo) until doc-gate.js exists. */
function it(name, fn) {
  return nodeIt(name, { todo: RED_FIRST }, fn);
}

function api() {
  if (!docGate) {
    throw new Error(
      `doc-gate.js is not implemented yet (${docGateImportError?.message || 'module missing'})`,
    );
  }
  return docGate;
}

const classifyItemVerdict = (...args) => api().classifyItemVerdict(...args);
const guardWorklogImmutability = (...args) => api().guardWorklogImmutability(...args);
const resolveAuthorModel = (...args) => api().resolveAuthorModel(...args);
const runDocGate = (...args) => api().runDocGate(...args);

// ── Fixtures ─────────────────────────────────────────────────────────────────

const FEATURE_ITEM = {
  id: 'SA-DOCFEAT1',
  title: 'Add the release documentation gate',
  issueType: 'feature',
  description:
    '## Impact\n\nReleases stop when a shipped feature has no documentation entry.',
  acceptanceCriteria: [
    'Per-item verdicts are reported',
    'Missing entries block the release',
  ],
  impact: 'Releases stop when a shipped feature has no documentation entry.',
};

const CHORE_ITEM = {
  id: 'SA-DOCCHORE1',
  title: 'Bump an upstream dependency',
  issueType: 'chore',
  description: 'Dependency bump with no user-visible behaviour.',
  acceptanceCriteria: [],
};

const DOCUMENTED_EVIDENCE = {
  verdict: 'documented',
  docFile: 'README.md',
  heading: 'Release documentation gate',
  anchor: '#release-documentation-gate',
};

/** Clean environment for model resolution (no ambient DOC_REVIEW_MODEL). */
function cleanEnv(overrides = {}) {
  const env = { ...hermeticGitEnv(), ...overrides };
  if (!('DOC_REVIEW_MODEL' in overrides)) delete env.DOC_REVIEW_MODEL;
  return env;
}

// ── Verdict classification ───────────────────────────────────────────────────

describe('classifyItemVerdict', () => {
  it('classifies a documented item with its doc file, heading and anchor', () => {
    const result = classifyItemVerdict(FEATURE_ITEM, DOCUMENTED_EVIDENCE);

    assert.equal(result.id, FEATURE_ITEM.id);
    assert.equal(result.verdict, 'documented');
    assert.equal(result.blocking, false);
    assert.equal(result.docFile, 'README.md');
    assert.equal(result.heading, 'Release documentation gate');
    assert.equal(result.anchor, '#release-documentation-gate');
  });

  it('classifies a missing item as blocking and keeps the reason', () => {
    const result = classifyItemVerdict(FEATURE_ITEM, {
      verdict: 'missing',
      reason: 'no user-facing entry reachable from README.md',
    });

    assert.equal(result.id, FEATURE_ITEM.id);
    assert.equal(result.verdict, 'missing');
    assert.equal(result.blocking, true);
    assert.equal(result.reason, 'no user-facing entry reachable from README.md');
  });

  it('classifies a partial item as blocking with the failing doc location', () => {
    const result = classifyItemVerdict(FEATURE_ITEM, {
      verdict: 'partial',
      docFile: 'README.md',
      heading: 'Ship',
      anchor: '#ship',
      reason: 'developer reference in docs/dev is missing',
    });

    assert.equal(result.verdict, 'partial');
    assert.equal(result.blocking, true);
    assert.equal(result.docFile, 'README.md');
    assert.equal(result.heading, 'Ship');
    assert.equal(result.anchor, '#ship');
    assert.match(result.reason, /developer reference/);
  });

  it('classifies an explicitly exempt item as not-applicable with its reason', () => {
    const result = classifyItemVerdict(CHORE_ITEM, {
      verdict: 'not-applicable',
      reason: 'dependency bump with no user-visible behaviour',
    });

    assert.equal(result.id, CHORE_ITEM.id);
    assert.equal(result.verdict, 'not-applicable');
    assert.equal(result.blocking, false);
    assert.equal(result.reason, 'dependency bump with no user-visible behaviour');
  });

  it('refuses a not-applicable verdict without a reason (never silently skipped)', () => {
    assert.throws(
      () => classifyItemVerdict(CHORE_ITEM, { verdict: 'not-applicable' }),
      /reason/i,
    );
    assert.throws(
      () => classifyItemVerdict(CHORE_ITEM, { verdict: 'not-applicable', reason: '   ' }),
      /reason/i,
    );
  });

  it('treats absent completeness evidence as a blocking missing verdict', () => {
    const result = classifyItemVerdict(FEATURE_ITEM, null);

    assert.equal(result.verdict, 'missing');
    assert.equal(result.blocking, true);
    assert.ok(result.reason && result.reason.length > 0);
  });

  it('rejects an unknown verdict value', () => {
    assert.throws(
      () => classifyItemVerdict(FEATURE_ITEM, { verdict: 'maybe-documented' }),
      /verdict/i,
    );
  });

  it('exposes the release documentation gate exit code 15', () => {
    assert.equal(api().DOC_GATE_EXIT_CODE, 15);
  });
});

// ── Author model resolution ──────────────────────────────────────────────────

describe('resolveAuthorModel', () => {
  it('defaults to Local Proxy/author', () => {
    assert.equal(api().DEFAULT_AUTHOR_MODEL, 'Local Proxy/author');
    assert.equal(resolveAuthorModel({ env: cleanEnv() }), 'Local Proxy/author');
  });

  it('honours the DOC_REVIEW_MODEL environment override', () => {
    assert.equal(
      resolveAuthorModel({ env: cleanEnv({ DOC_REVIEW_MODEL: 'Fixture/author' }) }),
      'Fixture/author',
    );
  });

  it('honours an explicit --model override over the environment', () => {
    assert.equal(
      resolveAuthorModel({
        model: 'CLI/author',
        env: cleanEnv({ DOC_REVIEW_MODEL: 'Fixture/author' }),
      }),
      'CLI/author',
    );
  });
});

// ── Worklog filing argv (SA-0MY0PA10G0066IQZ, SA-0MYASQVO9009HJ5V) ──────────

// The release doc gate used to build `wl create <title>` with a positional
// title; the real CLI takes only `-t/--title`, so creation failed and the gate
// exited 15. Filing now goes through the shared identity-aware helper CLI
// (finding_filing.py), identified per project/scope so a repeated filing
// resolves the existing item instead of creating a same-titled twin. The
// detailed filing behaviour is pinned in test_doc_gate_filing.mjs.
describe('buildWorklogCreateArgv', () => {
  it('invokes the shared filing helper CLI with --title, never positionally', () => {
    const argv = api().buildWorklogCreateArgv({ title: 'Release documentation review' });
    assert.equal(argv[0], 'python3');
    assert.match(argv[1], /finding_filing\.py$/);
    assert.ok(argv.includes('--title'));
    assert.equal(argv[argv.indexOf('--title') + 1], 'Release documentation review');
    assert.equal(argv[argv.indexOf('--code') + 1], 'DOC-REVIEW-RELEASE');
    assert.equal(argv[argv.indexOf('--file') + 1], 'README.md');
    assert.equal(argv[argv.indexOf('--issue-type') + 1], 'task');
    assert.ok(argv.includes('--json'));
    assert.ok(!argv.includes('create'), 'no bare `wl create` argv');
  });

  it('defaults the release title and carries an explicit issue type and message', () => {
    const argv = api().buildWorklogCreateArgv({
      issueType: 'chore',
      message: 'Gap summary',
    });
    assert.equal(argv[argv.indexOf('--title') + 1], 'Release documentation review');
    assert.equal(argv[argv.indexOf('--issue-type') + 1], 'chore');
    assert.equal(argv[argv.indexOf('--message') + 1], 'Gap summary');
  });
});

// ── Worklog immutability guard ───────────────────────────────────────────────

/** Spy worklog boundary: records every call so refusal is proven by count. */
function makeSpyWorklog() {
  const calls = { get: 0, createItem: 0, comment: 0, update: 0, updateItem: 0 };
  return {
    calls,
    get(id) {
      calls.get += 1;
      return { id, title: 'Fixture' };
    },
    createItem(payload) {
      calls.createItem += 1;
      return { id: 'SA-DOCWORK1', ...payload };
    },
    comment(id, text) {
      calls.comment += 1;
      return { id, text };
    },
    update(...args) {
      calls.update += 1;
      return { updated: true, args };
    },
    updateItem(...args) {
      calls.updateItem += 1;
      return { updated: true, args };
    },
  };
}

describe('guardWorklogImmutability', () => {
  it('refuses title/description/AC mutations before they reach the worklog', () => {
    const worklog = makeSpyWorklog();
    const guarded = guardWorklogImmutability(worklog);

    for (const call of [
      () => guarded.update('SA-DOCFEAT1', { description: 'tampered' }),
      () => guarded.updateItem('SA-DOCFEAT1', { title: 'tampered' }),
    ]) {
      assert.throws(call, (err) => {
        assert.ok(err instanceof api().WorklogImmutabilityError);
        assert.match(err.message, /immutab/i);
        assert.match(err.message, /title|description|acceptance/i);
        return true;
      });
    }

    assert.equal(worklog.calls.update, 0, 'no update call may reach the worklog');
    assert.equal(worklog.calls.updateItem, 0, 'no updateItem call may reach the worklog');
  });

  it('still allows reads, item creation and comments', () => {
    const worklog = makeSpyWorklog();
    const guarded = guardWorklogImmutability(worklog);

    assert.equal(guarded.get('SA-DOCFEAT1').id, 'SA-DOCFEAT1');
    assert.equal(guarded.createItem({ title: 'Release doc review' }).id, 'SA-DOCWORK1');
    assert.equal(guarded.comment('SA-DOCWORK1', 'commit deadbeef').id, 'SA-DOCWORK1');

    assert.equal(worklog.calls.get, 1);
    assert.equal(worklog.calls.createItem, 1);
    assert.equal(worklog.calls.comment, 1);
  });
});

// ── runDocGate orchestration ─────────────────────────────────────────────────

const HEADING = 'Release documentation gate';

function readmeIncludesHeading(dir) {
  return readFileSync(join(dir, 'README.md'), 'utf8').includes(`### ${HEADING}`);
}

/**
 * Build a hermetic fake documentation workspace: a temp README, an injected
 * completeness boundary, an injected doc-review release pass, and spy
 * worklog/git boundaries. No live worklog, docs or repository is touched.
 */
function makeWorkspace({ version = '1.2.3', model = null, env = cleanEnv() } = {}) {
  const dir = makeTempDir('doc-gate-test-');
  const readmePath = join(dir, 'README.md');
  writeFileSync(readmePath, '# Project\n');

  const workspace = {
    dir,
    version,
    model,
    env,
    modelSeen: [],
    gapsSeen: [],
    assessedItems: [],
    gitCommits: [],
    pushes: [],
    createdItems: [],
    comments: [],
    updateCalls: 0,
    warnings: [],
  };

  workspace.git = {
    commit({ message, files }) {
      const commit = {
        hash: `deadbeef${workspace.gitCommits.length + 1}`,
        message,
        files,
      };
      workspace.gitCommits.push(commit);
      return commit;
    },
    pushToDev(hash) {
      workspace.pushes.push(hash);
      return { ref: 'refs/heads/dev' };
    },
  };

  workspace.worklog = {
    get(id) {
      return { id };
    },
    createItem(payload) {
      const item = { id: 'SA-DOCWORK1', ...payload };
      workspace.createdItems.push(item);
      return item;
    },
    comment(id, text) {
      workspace.comments.push({ id, text });
      return { id, text };
    },
    update(...args) {
      workspace.updateCalls += 1;
      return { updated: true, args };
    },
    updateItem(...args) {
      workspace.updateCalls += 1;
      return { updated: true, args };
    },
  };

  workspace.assessCompleteness = (item) => {
    workspace.assessedItems.push(item);
    if (item.issueType === 'chore') {
      return {
        verdict: 'not-applicable',
        reason: 'dependency bump with no user-visible behaviour',
      };
    }
    if (readmeIncludesHeading(dir)) {
      return DOCUMENTED_EVIDENCE;
    }
    return {
      verdict: 'missing',
      reason: 'no documentation entry reachable from README.md',
    };
  };

  // Fake doc-review release pass: writes the missing section once, then is a
  // no-op on a second consecutive run (idempotent).
  workspace.invokeDocReview = async ({ gaps, model, worklog, version }) => {
    workspace.modelSeen.push(model);
    workspace.gapsSeen.push(gaps);
    if (readmeIncludesHeading(dir)) {
      return { changed: false, changed_files: [], commit: null, work_item: null };
    }
    const current = readFileSync(readmePath, 'utf8');
    writeFileSync(
      readmePath,
      `${current}\n### ${HEADING}\n\nThe release documentation gate checks every shipped item.\n`,
    );
    const workItem = worklog.createItem({
      title: `Release documentation review for v${version}`,
      issueType: 'task',
    });
    const commit = workspace.git.commit({
      message: `docs: release documentation review for v${version}`,
      files: ['README.md'],
    });
    worklog.comment(workItem.id, `commit ${commit.hash}`);
    return {
      changed: true,
      changed_files: ['README.md'],
      commit,
      work_item: { id: workItem.id, created: true },
    };
  };

  workspace.runGate = (overrides = {}) =>
    runDocGate({
      version: workspace.version,
      getCandidateItemsFn: () => [FEATURE_ITEM],
      assessCompleteness: workspace.assessCompleteness,
      runDocReview: workspace.invokeDocReview,
      worklog: workspace.worklog,
      git: workspace.git,
      model: workspace.model,
      env: workspace.env,
      logWarning: (message) => workspace.warnings.push(String(message)),
      ...overrides,
    });

  return workspace;
}

describe('runDocGate', () => {
  it('validates the item surface, resolves the default author model and records commit + work item', async () => {
    const workspace = makeWorkspace();

    const result = await workspace.runGate();

    assert.equal(result.ok, true);
    assert.equal(result.exitCode, 0);
    assert.equal(result.hasBlockingItems, false);
    assert.equal(result.changed, true);
    assert.equal(result.commitHash, 'deadbeef1');
    assert.equal(result.workItemId, 'SA-DOCWORK1');
    assert.equal(result.pushed, true);

    // The item's own description/ACs/Impact were assessed (not the docs).
    assert.equal(workspace.assessedItems[0].id, FEATURE_ITEM.id);
    assert.equal(workspace.assessedItems[0].description, FEATURE_ITEM.description);
    assert.deepEqual(workspace.assessedItems[0].acceptanceCriteria, FEATURE_ITEM.acceptanceCriteria);
    assert.equal(workspace.assessedItems[0].impact, FEATURE_ITEM.impact);

    // Gaps fed the editing pass, which ran on the resolved author model.
    assert.equal(workspace.modelSeen[0], 'Local Proxy/author');
    assert.equal(workspace.gapsSeen[0].length, 1);
    assert.equal(workspace.gapsSeen[0][0].verdict, 'missing');

    // One release-scoped work item and commit, commit hash recorded on it.
    assert.equal(workspace.createdItems.length, 1);
    assert.equal(workspace.createdItems[0].issueType, 'task');
    assert.equal(workspace.gitCommits.length, 1);
    assert.match(workspace.gitCommits[0].message, /release documentation review for v1\.2\.3/);
    assert.ok(
      workspace.comments.some((c) => c.id === 'SA-DOCWORK1' && c.text.includes('deadbeef1')),
      'commit hash should be recorded on the release docs work item',
    );
    assert.deepEqual(
      workspace.pushes,
      ['deadbeef1'],
      'the release doc commit must be pushed to dev before the merge',
    );

    // The re-validated verdict for the gap item is documented.
    const verdict = result.verdicts.find((v) => v.id === FEATURE_ITEM.id);
    assert.equal(verdict.verdict, 'documented');
  });

  it('honours the DOC_REVIEW_MODEL env override and an explicit model', async () => {
    const fromEnv = makeWorkspace({
      env: cleanEnv({ DOC_REVIEW_MODEL: 'Fixture/author' }),
    });
    await fromEnv.runGate();
    assert.equal(fromEnv.modelSeen[0], 'Fixture/author');

    const explicit = makeWorkspace({
      model: 'CLI/author',
      env: cleanEnv({ DOC_REVIEW_MODEL: 'Fixture/author' }),
    });
    await explicit.runGate();
    assert.equal(explicit.modelSeen[0], 'CLI/author');
  });

  it('reports documented and explicitly exempt not-applicable verdicts without blocking', async () => {
    const workspace = makeWorkspace();
    const items = [
      { ...FEATURE_ITEM, issueType: 'feature' },
      CHORE_ITEM,
    ];

    const result = await workspace.runGate({
      getCandidateItemsFn: () => items,
      assessCompleteness: (item) =>
        item.issueType === 'chore'
          ? { verdict: 'not-applicable', reason: 'dependency bump with no user-visible behaviour' }
          : DOCUMENTED_EVIDENCE,
      runDocReview: async () => ({
        changed: false,
        changed_files: [],
        commit: null,
        work_item: null,
      }),
    });

    assert.equal(result.ok, true);
    assert.equal(result.exitCode, 0);
    assert.equal(result.hasBlockingItems, false);
    const byId = Object.fromEntries(result.verdicts.map((v) => [v.id, v]));
    assert.equal(byId[FEATURE_ITEM.id].verdict, 'documented');
    assert.equal(byId[FEATURE_ITEM.id].docFile, 'README.md');
    assert.equal(byId[FEATURE_ITEM.id].heading, 'Release documentation gate');
    assert.equal(byId[FEATURE_ITEM.id].anchor, '#release-documentation-gate');
    assert.equal(byId[CHORE_ITEM.id].verdict, 'not-applicable');
    assert.match(byId[CHORE_ITEM.id].reason, /no user-visible behaviour/);
    assert.equal(result.changed, false);
    assert.equal(result.commitHash, null);
    assert.equal(result.workItemId, null);
  });

  it('keeps blocking and exits 15 when the editing pass does not resolve a gap', async () => {
    const workspace = makeWorkspace();

    const result = await workspace.runGate({
      runDocReview: async () => ({
        changed: false,
        changed_files: [],
        commit: null,
        work_item: null,
      }),
    });

    assert.equal(result.ok, false);
    assert.equal(result.exitCode, 15);
    assert.equal(result.hasBlockingItems, true);
    const verdict = result.verdicts.find((v) => v.id === FEATURE_ITEM.id);
    assert.equal(verdict.verdict, 'missing');
    assert.equal(verdict.blocking, true);
    assert.equal(workspace.gitCommits.length, 0);
    assert.equal(workspace.createdItems.length, 0);
    assert.equal(workspace.pushes.length, 0, 'a failed gate must not push docs to dev');
  });

  it('is idempotent: a second consecutive run makes no commit, no work item and no diff', async () => {
    const workspace = makeWorkspace();

    const first = await workspace.runGate();
    assert.equal(first.ok, true);
    assert.equal(first.changed, true);
    assert.equal(workspace.gitCommits.length, 1);
    assert.equal(workspace.createdItems.length, 1);
    assert.equal(workspace.comments.length, 1);
    const readmeAfterFirstRun = readFileSync(join(workspace.dir, 'README.md'), 'utf8');

    const second = await workspace.runGate();

    assert.equal(second.ok, true);
    assert.equal(second.exitCode, 0);
    assert.equal(second.changed, false);
    assert.equal(second.commitHash, null);
    assert.equal(second.workItemId, null);
    assert.equal(workspace.gitCommits.length, 1, 'second run must not create a commit');
    assert.equal(workspace.createdItems.length, 1, 'second run must not create a work item');
    assert.equal(workspace.comments.length, 1, 'second run must not re-record a commit');
    assert.equal(workspace.pushes.length, 1, 'second run must not push again');
    assert.equal(
      readFileSync(join(workspace.dir, 'README.md'), 'utf8'),
      readmeAfterFirstRun,
      'second run must leave the docs unchanged (no diff)',
    );
  });

  it('refuses a worklog mutation attempted by the editing pass (no update reaches the worklog)', async () => {
    const workspace = makeWorkspace();
    let refusal = null;

    const result = await workspace.runGate({
      runDocReview: async ({ worklog }) => {
        try {
          await worklog.update(FEATURE_ITEM.id, { description: 'tampered during release' });
        } catch (err) {
          refusal = err;
          throw err;
        }
        return { changed: false, changed_files: [], commit: null, work_item: null };
      },
    });

    assert.ok(refusal instanceof api().WorklogImmutabilityError, 'the guard must refuse the mutation');
    assert.match(refusal.message, /immutab/i);
    assert.equal(workspace.updateCalls, 0, 'no wl update call may reach the worklog');
    assert.equal(result.ok, false);
    assert.equal(result.exitCode, 15);
    assert.match(result.error, /immutab/i);
    assert.equal(workspace.gitCommits.length, 0);
    assert.equal(workspace.createdItems.length, 0);
  });

  it('exits 15 when the author model is unreachable (never skips the pass)', async () => {
    const workspace = makeWorkspace();

    const result = await workspace.runGate({
      runDocReview: async () => {
        throw Object.assign(
          new Error('author model unreachable: Local Proxy/author'),
          { code: 'MODEL_UNREACHABLE' },
        );
      },
    });

    assert.equal(result.ok, false);
    assert.equal(result.exitCode, 15);
    assert.match(result.error, /unreachable/i);
    assert.equal(workspace.gitCommits.length, 0);
    assert.equal(workspace.createdItems.length, 0);
  });

  it('fails the gate with exit 15 when pushing the docs commit to dev fails', async () => {
    const workspace = makeWorkspace();
    workspace.git.pushToDev = () => {
      throw new Error('push rejected: non-fast-forward');
    };

    const result = await workspace.runGate();

    assert.equal(result.ok, false);
    assert.equal(result.exitCode, 15);
    assert.match(result.error, /push rejected/);
  });

  it('default git boundary pushes the doc commit fast-forward to dev (never main, never forced)', async () => {
    const workspace = makeWorkspace();
    const binDir = makeTempDir('doc-gate-git-bin-');
    const logPath = join(binDir, 'git.log');
    writeFileSync(
      join(binDir, 'git'),
      `#!/usr/bin/env bash\nprintf '%s\\n' "$*" >> "${logPath}"\nexit 0\n`,
      { mode: 0o755 },
    );
    const originalPath = process.env.PATH;
    process.env.PATH = `${binDir}:${originalPath}`;
    try {
      const result = await runDocGate({
        version: workspace.version,
        getCandidateItemsFn: () => [FEATURE_ITEM],
        assessCompleteness: workspace.assessCompleteness,
        runDocReview: workspace.invokeDocReview,
        worklog: workspace.worklog,
        env: workspace.env,
      });
      assert.equal(result.ok, true, `expected gate ok, got ${JSON.stringify(result)}`);
    } finally {
      process.env.PATH = originalPath;
    }

    const commands = readFileSync(logPath, 'utf8').trim().split('\n');
    assert.equal(commands.length, 1, `expected one git call, got: ${commands.join(' | ')}`);
    assert.equal(commands[0], 'push origin HEAD:refs/heads/dev');
    assert.doesNotMatch(commands[0], /--force|-f\b/);
    assert.doesNotMatch(commands[0], /\bmain\b/);
  });

  it('--skip-doc-review logs a loud emergency-only warning and skips validation and the editing pass', async () => {
    const workspace = makeWorkspace();
    let assessCalls = 0;
    let reviewCalls = 0;

    const result = await workspace.runGate({
      skipDocReview: true,
      assessCompleteness: () => {
        assessCalls += 1;
        return { verdict: 'missing' };
      },
      runDocReview: async () => {
        reviewCalls += 1;
        return { changed: false, changed_files: [], commit: null, work_item: null };
      },
    });

    assert.equal(result.ok, true);
    assert.equal(result.exitCode, 0);
    assert.equal(result.skipped, true);
    assert.equal(assessCalls, 0, 'validation must not run under --skip-doc-review');
    assert.equal(reviewCalls, 0, 'editing pass must not run under --skip-doc-review');
    const warning = workspace.warnings.join('\n');
    assert.match(warning, /skip-doc-review/i);
    assert.match(warning, /emergency/i);
    assert.match(warning, /⚠|warning/i);
  });
});

// ── Explicit `## Documentation` declarations for gameplay items ──────────────

const DOC_LINK_NODES = [
  {
    path: 'README.md',
    hop: 0,
    headings: [{ level: 1, text: 'Project hub', line: 1, anchor: 'project-hub' }],
  },
  {
    path: 'docs/dev/guide.md',
    hop: 2,
    headings: [
      { level: 1, text: 'Guide', line: 1, anchor: 'guide' },
      { level: 2, text: 'Bot behaviour', line: 12, anchor: 'bot-behaviour' },
    ],
  },
  {
    path: 'docs/dev/too-far.md',
    hop: 3,
    headings: [{ level: 1, text: 'Too far', line: 1, anchor: 'too-far' }],
  },
];

const CAPABILITY_REPORT = {
  verdicts: [
    {
      id: 'script:perf-sweep',
      name: 'perf-sweep',
      verdict: 'partial',
      source: 'scripts/perf-sweep.mjs',
      reason: 'missing: developer-reference',
      evidence: { file: 'docs/PERFORMANCE.md', heading: 'Sweep', anchor: 'sweep' },
    },
    {
      id: 'npm:record',
      name: 'record',
      verdict: 'documented',
      source: 'package.json',
      reason: 'user-facing entry and developer reference found',
      evidence: { file: 'docs/dev/recording.md', heading: 'Record', anchor: 'record' },
    },
  ],
  nodes: DOC_LINK_NODES,
};

const gameplayItem = (id, description) => ({
  id,
  title: 'Salvage mineral value',
  issueType: 'feature',
  description,
  acceptanceCriteria: [],
});

describe('extractDocumentationRefs', () => {
  it('returns absent when the item has no ## Documentation section', () => {
    const result = api().extractDocumentationRefs({ description: '## Problem\n\nText.' });
    assert.deepEqual(result, { present: false, refs: [] });
  });

  it('parses repo-relative paths and optional lowercased anchors', () => {
    const result = api().extractDocumentationRefs({
      description: [
        '## Documentation',
        '',
        '- `./docs/dev/guide.md#Bot-Behaviour` — why the bot behaves this way',
        '* docs/dev/guide.md',
        '',
        '## Impact',
        'Players see the change.',
      ].join('\n'),
    });
    assert.equal(result.present, true);
    assert.deepEqual(result.refs, [
      {
        raw: '`./docs/dev/guide.md#Bot-Behaviour` — why the bot behaves this way',
        path: 'docs/dev/guide.md',
        anchor: 'bot-behaviour',
      },
      { raw: 'docs/dev/guide.md', path: 'docs/dev/guide.md', anchor: null },
    ]);
  });

  it('parses a backtick-quoted path containing spaces and its anchor', () => {
    const result = api().extractDocumentationRefs({
      description: [
        '## Documentation',
        '- `docs/Game Design Document.md#plans-per-sortie-equip-and-upgrades` — equip rules',
      ].join('\n'),
    });
    assert.equal(result.present, true);
    assert.deepEqual(result.refs, [
      {
        raw: '`docs/Game Design Document.md#plans-per-sortie-equip-and-upgrades` — equip rules',
        path: 'docs/Game Design Document.md',
        anchor: 'plans-per-sortie-equip-and-upgrades',
      },
    ]);
  });

  it('marks an empty section present with no refs', () => {
    const result = api().extractDocumentationRefs({
      description: '## Documentation\n\n## Impact\nPlayers see the change.',
    });
    assert.equal(result.present, true);
    assert.deepEqual(result.refs, []);
  });
});

describe('assessDeclaredDocumentation', () => {
  it('accepts a reachable document and matching anchor', () => {
    const evidence = api().assessDeclaredDocumentation(
      {
        present: true,
        refs: [{ raw: 'docs/dev/guide.md#bot-behaviour', path: 'docs/dev/guide.md', anchor: 'bot-behaviour' }],
      },
      DOC_LINK_NODES,
    );
    assert.equal(evidence.verdict, 'documented');
    assert.equal(evidence.docFile, 'docs/dev/guide.md');
    assert.equal(evidence.heading, 'Bot behaviour');
    assert.equal(evidence.anchor, 'bot-behaviour');
  });

  it('accepts a reachable document without an anchor using its first heading', () => {
    const evidence = api().assessDeclaredDocumentation(
      {
        present: true,
        refs: [{ raw: 'docs/dev/guide.md', path: 'docs/dev/guide.md', anchor: null }],
      },
      DOC_LINK_NODES,
    );
    assert.equal(evidence.verdict, 'documented');
    assert.equal(evidence.heading, 'Guide');
    assert.equal(evidence.anchor, 'guide');
  });

  it('blocks an empty declaration section with a clear reason', () => {
    const evidence = api().assessDeclaredDocumentation({ present: true, refs: [] }, DOC_LINK_NODES);
    assert.equal(evidence.verdict, 'missing');
    assert.match(evidence.reason, /empty ## Documentation section/);
  });

  it('blocks unreachable, too-deep, escaping and bad-anchor entries', () => {
    const cases = [
      { ref: { raw: 'docs/missing.md', path: 'docs/missing.md', anchor: null }, pattern: /not reachable from README\.md/ },
      { ref: { raw: 'docs/dev/too-far.md', path: 'docs/dev/too-far.md', anchor: null }, pattern: /3 link hops/ },
      { ref: { raw: '../outside.md', path: '../outside.md', anchor: null }, pattern: /repo-relative/ },
      { ref: { raw: 'docs/dev/guide.md#nope', path: 'docs/dev/guide.md', anchor: 'nope' }, pattern: /no matching heading anchor/ },
    ];
    for (const { ref, pattern } of cases) {
      const evidence = api().assessDeclaredDocumentation({ present: true, refs: [ref] }, DOC_LINK_NODES);
      assert.equal(evidence.verdict, 'missing', `expected missing for ${ref.raw}`);
      assert.match(evidence.reason, pattern);
    }
  });
});

describe('runDocGate default assessor with declared documentation', () => {
  function baseOptions(items, report, overrides = {}) {
    let loads = 0;
    const worklog = {
      get: () => ({}),
      createItem: () => { throw new Error('no work item expected'); },
      comment: () => ({}),
      update: () => ({}),
      updateItem: () => ({}),
    };
    return {
      loads: () => loads,
      options: {
        version: '1.2.3',
        projectRoot: '/fixture-root',
        getCandidateItemsFn: () => items,
        loadCompletenessReportFn: () => {
          loads += 1;
          return typeof report === 'function' ? report() : report;
        },
        runDocReview: async () => ({
          changed: false, changed_files: [], commit: null, work_item: null,
        }),
        worklog,
        env: cleanEnv({}),
        logWarning: () => {},
        ...overrides,
      },
    };
  }

  it('records a gameplay item as documented from a valid declaration, overriding a partial capability match', async () => {
    const item = gameplayItem(
      'SA-GAMEPLAY1',
      [
        '## Problem',
        'The perf-sweep tooling note is unrelated, but its capability name appears here.',
        '',
        '## Documentation',
        '- docs/dev/guide.md#bot-behaviour',
      ].join('\n'),
    );
    const { options, loads } = baseOptions([item], CAPABILITY_REPORT);

    const result = await runDocGate(options);

    assert.equal(result.ok, true, JSON.stringify(result));
    assert.equal(result.exitCode, 0);
    assert.equal(loads(), 1, 'completeness report loaded once per gate run');
    const verdict = result.verdicts.find((v) => v.id === 'SA-GAMEPLAY1');
    assert.equal(verdict.verdict, 'documented');
    assert.equal(verdict.blocking, false);
    assert.equal(verdict.docFile, 'docs/dev/guide.md');
    assert.equal(verdict.anchor, 'bot-behaviour');
  });

  it('blocks a gameplay item with no declaration and no capability match (exit 15)', async () => {
    const item = gameplayItem(
      'SA-GAMEPLAY2',
      '## Problem\n\nSalvage bounty drops should be worth three minerals.\n\n## Impact\nPlayers earn more.',
    );
    const { options } = baseOptions([item], CAPABILITY_REPORT);

    const result = await runDocGate(options);

    assert.equal(result.ok, false);
    assert.equal(result.exitCode, 15);
    const verdict = result.verdicts.find((v) => v.id === 'SA-GAMEPLAY2');
    assert.equal(verdict.verdict, 'missing');
    assert.equal(verdict.blocking, true);
    assert.match(verdict.reason, /no documentation reachable from README\.md/);
  });

  it('does not let an incidental capability word match rescue an invalid declaration', async () => {
    const item = gameplayItem(
      'SA-GAMEPLAY3',
      [
        '## Problem',
        'The record capability is documented, so the word record appears here.',
        '',
        '## Documentation',
        '- docs/dev/guide.md#does-not-exist',
      ].join('\n'),
    );
    const { options } = baseOptions([item], CAPABILITY_REPORT);

    const result = await runDocGate(options);

    assert.equal(result.ok, false);
    assert.equal(result.exitCode, 15);
    const verdict = result.verdicts.find((v) => v.id === 'SA-GAMEPLAY3');
    assert.equal(verdict.verdict, 'missing');
    assert.match(verdict.reason, /no matching heading anchor/);
  });

  it('keeps existing capability matching for tooling items without a declaration', async () => {
    const item = {
      id: 'SA-TOOL1',
      title: 'Record sessions',
      issueType: 'feature',
      description: '## Problem\n\nRecord a session with record.',
      acceptanceCriteria: [],
    };
    const { options } = baseOptions([item], CAPABILITY_REPORT);

    const result = await runDocGate(options);

    assert.equal(result.ok, true, JSON.stringify(result));
    const verdict = result.verdicts.find((v) => v.id === 'SA-TOOL1');
    assert.equal(verdict.verdict, 'documented');
    assert.equal(verdict.docFile, 'docs/dev/recording.md');
  });

  it('re-reads the completeness report after the editing pass changed docs', async () => {
    const item = gameplayItem(
      'SA-GAMEPLAY4',
      '## Documentation\n- docs/dev/guide.md#bot-behaviour\n',
    );
    let pass = 0;
    const { options, loads } = baseOptions([item], () => {
      pass += 1;
      return pass === 1
        ? { verdicts: [], nodes: [] }
        : { verdicts: [], nodes: DOC_LINK_NODES };
    }, {
      runDocReview: async () => ({
        changed: true,
        changed_files: ['docs/dev/guide.md'],
        commit: { hash: 'feedface1' },
        work_item: { id: 'SA-DOCWORK2' },
      }),
      git: {
        commit: () => ({ hash: 'feedface1' }),
        pushToDev: () => ({ ref: 'refs/heads/dev' }),
      },
    });

    const result = await runDocGate(options);

    assert.equal(result.ok, true, JSON.stringify(result));
    assert.equal(loads(), 2, 'the report is re-read after the editing pass');
    const verdict = result.verdicts.find((v) => v.id === 'SA-GAMEPLAY4');
    assert.equal(verdict.verdict, 'documented');
  });
});

// ── Pre-release dry-run and author-path self-check (SA-0MY1K5BQ50086T39) ─────

function okSelfCheck() {
  return {
    ok: true,
    checks: [
      { id: 'wl-create', ok: true, detail: 'wl create --title ok' },
      { id: 'author-json', ok: true, detail: 'author JSON ok' },
      { id: 'commit-permissions', ok: true, detail: 'commit permissions ok' },
    ],
  };
}

function makeRunGit(responses) {
  return (args) => {
    const key = args.join(' ');
    const value = responses[key];
    if (value instanceof Error) throw value;
    return value !== undefined ? value : '';
  };
}

const GOOD_GIT_RESPONSES = {
  'rev-parse --is-inside-work-tree': 'true\n',
  'rev-parse --abbrev-ref HEAD': 'dev\n',
  'config user.name': 'Test Author\n',
  'config user.email': 'author@example.com\n',
  'push --dry-run origin HEAD:refs/heads/dev': '',
};

describe('runDocGate dry-run (pre-release, read-only)', () => {
  it('assesses gaps without invoking the editing pass or mutating worklog/git', async () => {
    const workspace = makeWorkspace();
    let reviewCalls = 0;

    const result = await workspace.runGate({
      dryRun: true,
      runSelfCheck: () => okSelfCheck(),
      runDocReview: async () => {
        reviewCalls += 1;
        return { changed: true };
      },
    });

    assert.equal(reviewCalls, 0, 'dry-run must never invoke the doc-review editing pass');
    assert.equal(result.ok, false);
    assert.equal(result.exitCode, 15);
    assert.equal(result.dryRun, true);
    assert.equal(result.wouldAuthor, true);
    assert.equal(result.changed, false);
    assert.equal(result.pushed, false);
    assert.equal(result.verdicts[0].verdict, 'missing');
    assert.match(result.message, /dry-run/i);
    assert.match(result.message, /authoring pass/i);
    assert.deepEqual(result.selfCheck, okSelfCheck());

    // No live worklog, commit or push mutation was attempted.
    assert.equal(workspace.createdItems.length, 0);
    assert.equal(workspace.comments.length, 0);
    assert.equal(workspace.updateCalls, 0);
    assert.equal(workspace.gitCommits.length, 0);
    assert.equal(workspace.pushes.length, 0);
  });

  it('passes clean documentation in dry-run and reports the author-path self-check', async () => {
    const workspace = makeWorkspace();
    writeFileSync(
      join(workspace.dir, 'README.md'),
      `# Project\n\n### ${HEADING}\n\nDocumented.\n`,
    );

    const result = await workspace.runGate({
      dryRun: true,
      runSelfCheck: () => okSelfCheck(),
    });

    assert.equal(result.ok, true, JSON.stringify(result));
    assert.equal(result.exitCode, 0);
    assert.equal(result.dryRun, true);
    assert.equal(result.wouldAuthor, false);
    assert.equal(result.changed, false);
    assert.equal(result.pushed, false);
    assert.equal(result.commitHash, null);
    assert.equal(result.workItemId, null);
    assert.deepEqual(result.selfCheck, okSelfCheck());
    assert.equal(workspace.createdItems.length, 0);
    assert.equal(workspace.gitCommits.length, 0);
    assert.equal(workspace.pushes.length, 0);
  });

  it('fails the dry-run gate when the author-path self-check fails even if docs are clean', async () => {
    const workspace = makeWorkspace();
    writeFileSync(
      join(workspace.dir, 'README.md'),
      `# Project\n\n### ${HEADING}\n\nDocumented.\n`,
    );

    const failedCheck = {
      ok: false,
      checks: [
        { id: 'wl-create', ok: true, detail: 'ok' },
        { id: 'author-json', ok: false, detail: 'author parser broke' },
        { id: 'commit-permissions', ok: true, detail: 'ok' },
      ],
    };
    const result = await workspace.runGate({
      dryRun: true,
      runSelfCheck: () => failedCheck,
    });

    assert.equal(result.ok, false);
    assert.equal(result.exitCode, 15);
    assert.equal(result.dryRun, true);
    assert.deepEqual(result.selfCheck, failedCheck);
    assert.match(result.message, /self-check failed/i);
    assert.match(result.message, /author-json: author parser broke/);
  });
});

describe('runDocGateSelfCheck (pre-Code-Freeze author path)', () => {
  const selfCheck = (...args) => api().runDocGateSelfCheck(...args);
  const checkWlCreatePath = (...args) => api().checkWlCreatePath(...args);
  const checkCommitPermissions = (...args) => api().checkCommitPermissions(...args);
  const defaultAuthorPathCheck = (...args) => api().defaultAuthorPathCheck(...args);

  it('passes when wl create, the author path and commit permissions all validate', () => {
    const result = selfCheck({
      runWlHelp: () => 'Options:\n  --code CODE  --file FILE  --title TITLE\n',
      runAuthorCheck: () => ({ ok: true, detail: 'author ok' }),
      runGit: makeRunGit(GOOD_GIT_RESPONSES),
    });

    assert.equal(result.ok, true, JSON.stringify(result));
    assert.deepEqual(result.checks.map((c) => c.id), ['wl-create', 'author-json', 'commit-permissions']);
    assert.ok(result.checks.every((c) => c.ok));
  });

  it('fails wl-create when the title is positional or the CLI does not advertise --title', () => {
    const positional = checkWlCreatePath({
      buildCreateArgv: () => ['create', 'Release documentation review', '--json'],
      runWlHelp: () => '--code CODE  --file FILE  --title TITLE',
    });
    assert.equal(positional.ok, false);
    assert.match(positional.detail, /--title/);

    const missingFlag = checkWlCreatePath({
      runWlHelp: () => 'Usage: wl create [options]',
    });
    assert.equal(missingFlag.ok, false);
    assert.match(missingFlag.detail, /does not advertise --title/);

    const ok = checkWlCreatePath({
      runWlHelp: () => '--code CODE  --file FILE  --title TITLE',
    });
    assert.equal(ok.ok, true, ok.detail);
  });

  it('default author-path probe accepts plain/fenced/prose author JSON and resolves model/timeout', () => {
    const result = defaultAuthorPathCheck({ env: cleanEnv() });
    assert.equal(result.ok, true, result.detail);
    assert.match(result.detail, /plain\/fenced\/prose/);
    assert.match(result.detail, /Local Proxy\/author/);
    assert.match(result.detail, /timeout/);
  });

  it('commit permissions fail on a non-dev checkout, missing identity or refused push', () => {
    const good = checkCommitPermissions({ runGit: makeRunGit(GOOD_GIT_RESPONSES) });
    assert.equal(good.ok, true, good.detail);

    const wrongBranch = checkCommitPermissions({
      runGit: makeRunGit({ ...GOOD_GIT_RESPONSES, 'rev-parse --abbrev-ref HEAD': 'feature/wip\n' }),
    });
    assert.equal(wrongBranch.ok, false);
    assert.match(wrongBranch.detail, /expected "dev"/);

    const noIdentity = checkCommitPermissions({
      runGit: makeRunGit({ ...GOOD_GIT_RESPONSES, 'config user.email': '' }),
    });
    assert.equal(noIdentity.ok, false);
    assert.match(noIdentity.detail, /user\.email/);

    const pushDenied = new Error('push rejected');
    pushDenied.stderr = 'remote: permission denied';
    const refused = checkCommitPermissions({
      runGit: makeRunGit({
        ...GOOD_GIT_RESPONSES,
        'push --dry-run origin HEAD:refs/heads/dev': pushDenied,
      }),
    });
    assert.equal(refused.ok, false);
    assert.match(refused.detail, /push permission probe/);
    assert.match(refused.detail, /permission denied/);
  });

  it('aggregates failures from every check without throwing', () => {
    const result = selfCheck({
      runWlHelp: () => 'Usage: wl create [options]',
      runAuthorCheck: () => ({ ok: false, detail: 'author parser broke' }),
      runGit: makeRunGit({ ...GOOD_GIT_RESPONSES, 'rev-parse --abbrev-ref HEAD': 'main\n' }),
    });

    assert.equal(result.ok, false);
    const byId = Object.fromEntries(result.checks.map((c) => [c.id, c]));
    assert.equal(byId['wl-create'].ok, false);
    assert.equal(byId['author-json'].ok, false);
    assert.match(byId['author-json'].detail, /parser broke/);
    assert.equal(byId['commit-permissions'].ok, false);
  });
});

describe('pre-release dry-run documentation contract', () => {
  const shipSkillPath = join(__dirname, '..', 'SKILL.md');
  const referencePath = join(__dirname, '..', '..', '..', 'docs', 'dev', 'ship-skill-reference.md');
  const skillText = readFileSync(shipSkillPath, 'utf-8');
  const referenceText = readFileSync(referencePath, 'utf-8');

  it('SKILL.md documents the pre-release dry-run before the gating checks and records verdicts on a work item', () => {
    const dryRunIndex = skillText.indexOf('## Pre-release dry-run check');
    const gatingIndex = skillText.indexOf('## Gating');
    assert.ok(dryRunIndex > 0, 'SKILL.md must document a pre-release dry-run section');
    assert.ok(gatingIndex > dryRunIndex, 'the dry-run section must precede the gating checks');

    const section = skillText.slice(dryRunIndex, skillText.indexOf('\n## ', dryRunIndex + 3));
    assert.match(section, /run-release\.js --dry-run/);
    assert.match(section, /full gate ordering/i);
    assert.match(section, /documentation gate/i);
    assert.match(section, /doc-gate author-path self-check/i);
    assert.match(section, /non-mutating|untouched/i);
    assert.match(section, /wl comment add/);
    assert.match(section, /verdict/i);
  });

  it('the reference documents the dry-run ordering, non-mutation and author-path self-check', () => {
    assert.match(referenceText, /### Pre-release dry-run and doc-gate author-path self-check/);
    assert.match(referenceText, /renderDryRunReport/);
    assert.match(referenceText, /runDocGateSelfCheck/);
    assert.match(referenceText, /--self-check/);
    assert.match(referenceText, /--dry-run/);
  });

  it('run-release usage describes --dry-run as read-only full-gate traversal', async () => {
    const runReleasePath = join(__dirname, '..', 'scripts', 'run-release.js');
    const { WRAPPER_USAGE } = await import(runReleasePath);
    const dryRunLine = WRAPPER_USAGE.split('\n').find((line) => line.includes('--dry-run'));
    assert.ok(dryRunLine, 'usage must document --dry-run');
    assert.match(WRAPPER_USAGE, /Read-only pre-release dry-run/i);
    assert.match(WRAPPER_USAGE, /leave the live worklog, checkout and branches untouched/i);
  });
});
