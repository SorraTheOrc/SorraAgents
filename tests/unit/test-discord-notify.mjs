/**
 * Unit tests for skill/ship/scripts/discord-notify.js
 *
 * Covers AC1–AC6 of SA-0MSQ6K7Z1002H14Z and AC1–AC9 of SA-0MUF833QL001WJXD:
 *  - AC1/AC4: changelog extraction, embed payload shape, 4096-char truncation
 *  - AC2: config precedence (private → project → global) + skip-when-unset
 *  - AC2/AC4 (SA-0MUF833QL001WJXD): gitignored private file + example template
 *  - AC3: non-blocking failure behaviour (release exit code unchanged)
 *  - run-release.js hook placement (post merge-verification, never on dry-run)
 *  - AC6/AC7: SKILL.md / reference docs document the feature and private layer
 *
 * All config reads use injected temp paths and every send uses an injected
 * fetchFn — the suite never touches the live home config or the network.
 */

import { test, describe, beforeEach, afterEach } from 'node:test';
import assert from 'node:assert/strict';
import { existsSync, readFileSync, mkdirSync, writeFileSync } from 'node:fs';
import { spawnSync } from 'node:child_process';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import { makeTempDir } from '../helpers/temp-dir.mjs';

const __filename = fileURLToPath(import.meta.url);
const REPO_ROOT = join(dirname(__filename), '..', '..');
const DISCORD_NOTIFY_PATH = join(REPO_ROOT, 'skill', 'ship', 'scripts', 'discord-notify.js');
const RUN_RELEASE_PATH = join(REPO_ROOT, 'skill', 'ship', 'scripts', 'run-release.js');
const SKILL_MD_PATH = join(REPO_ROOT, 'skill', 'ship', 'SKILL.md');
const REFERENCE_PATH = join(REPO_ROOT, 'docs', 'dev', 'ship-skill-reference.md');
const SHIP_REFERENCE_PATH = join(REPO_ROOT, 'skill', 'ship', 'docs', 'dev', 'ship-skill-reference.md');
const EXAMPLE_PATH = join(REPO_ROOT, '.worklog', 'config.private.yaml.example');

const WEBHOOK_PROJECT = 'https://discord.com/api/webhooks/PROJECT/token';
const WEBHOOK_GLOBAL = 'https://discord.com/api/webhooks/GLOBAL/token';
const WEBHOOK_PRIVATE = 'https://discord.com/api/webhooks/PRIVATE/token';

// Gitignore path — repo root
const GITIGNORE_PATH = join(REPO_ROOT, '.gitignore');

const SAMPLE_CHANGELOG = `# Changelog

## v1.2.3 (2026-01-15)

### Features

- Added something (SA-ABC1)

### Bug Fixes

- Fixed a bug (SA-ABC2)

## v1.2.2 (2025-12-20)

### Features

- Older feature (SA-OLD)
`;

/** Create a temp project dir with a .worklog/ folder. */
function makeTempProject() {
  const dir = makeTempDir('discord-notify-test-');
  mkdirSync(join(dir, '.worklog'), { recursive: true });
  return dir;
}

/** Write a config file with a discord.webhook_url at a given path. */
function writeWebhookConfig(path, webhookUrl) {
  mkdirSync(dirname(path), { recursive: true });
  writeFileSync(
    path,
    `projectName: Test Project\nprefix: TP\ndiscord:\n  webhook_url: ${webhookUrl}\n`,
  );
}

// ---------------------------------------------------------------------------
// Module shape
// ---------------------------------------------------------------------------
describe('discord-notify: module exports', () => {
  test('discord-notify.js exists and exports the expected functions', async () => {
    assert.ok(
      existsSync(DISCORD_NOTIFY_PATH),
      'skill/ship/scripts/discord-notify.js should exist',
    );
    const mod = await import(DISCORD_NOTIFY_PATH);
    for (const fn of [
      'resolveDiscordWebhookUrl',
      'readProjectNameFromConfig',
      'resolveProjectName',
      'readCtaFromConfig',
      'resolveCta',
      'extractChangelogSection',
      'truncateForDiscord',
      'buildDiscordPayload',
      'sendReleaseNotification',
    ]) {
      assert.equal(typeof mod[fn], 'function', `discord-notify.js should export ${fn}`);
    }
  });
});

// ---------------------------------------------------------------------------
// AC2 — config precedence (private → project → global) and skip-when-unset
// ---------------------------------------------------------------------------
describe('discord-notify: config resolution (AC2)', () => {
  test('private config takes precedence over project and global', async () => {
    const dir = makeTempProject();
    writeWebhookConfig(join(dir, '.worklog', 'config.private.yaml'), WEBHOOK_PRIVATE);
    writeWebhookConfig(join(dir, '.worklog', 'config.yaml'), WEBHOOK_PROJECT);
    const globalDir = makeTempProject();
    writeWebhookConfig(join(globalDir, 'config.yaml'), WEBHOOK_GLOBAL);

    const mod = await import(DISCORD_NOTIFY_PATH);
    const url = mod.resolveDiscordWebhookUrl(dir, {
      globalConfigPath: join(globalDir, 'config.yaml'),
    });
    assert.equal(url, WEBHOOK_PRIVATE);
  });

  test('project config takes precedence over the global fallback when private is absent', async () => {
    const dir = makeTempProject();
    writeWebhookConfig(join(dir, '.worklog', 'config.yaml'), WEBHOOK_PROJECT);
    const globalDir = makeTempProject();
    writeWebhookConfig(join(globalDir, 'config.yaml'), WEBHOOK_GLOBAL);

    const mod = await import(DISCORD_NOTIFY_PATH);
    const url = mod.resolveDiscordWebhookUrl(dir, {
      globalConfigPath: join(globalDir, 'config.yaml'),
    });
    assert.equal(url, WEBHOOK_PROJECT);
  });

  test('falls back to the global config when private and project configs have no webhook', async () => {
    const dir = makeTempProject();
    writeFileSync(join(dir, '.worklog', 'config.yaml'), 'projectName: Test\nprefix: TP\n');
    const globalDir = makeTempProject();
    writeWebhookConfig(join(globalDir, 'config.yaml'), WEBHOOK_GLOBAL);

    const mod = await import(DISCORD_NOTIFY_PATH);
    const url = mod.resolveDiscordWebhookUrl(dir, {
      globalConfigPath: join(globalDir, 'config.yaml'),
    });
    assert.equal(url, WEBHOOK_GLOBAL);
  });

  test('missing private config file is a no-op — falls through to project config', async () => {
    const dir = makeTempProject();
    writeWebhookConfig(join(dir, '.worklog', 'config.yaml'), WEBHOOK_PROJECT);

    const mod = await import(DISCORD_NOTIFY_PATH);
    const url = mod.resolveDiscordWebhookUrl(dir, {
      privateConfigPath: join(dir, '.worklog', 'nonexistent.yaml'),
    });
    assert.equal(url, WEBHOOK_PROJECT);
  });

  test('returns null when neither config sets discord.webhook_url', async () => {
    const dir = makeTempProject();
    writeFileSync(join(dir, '.worklog', 'config.yaml'), 'projectName: Test\nprefix: TP\n');
    const globalDir = makeTempProject();
    writeFileSync(join(globalDir, 'config.yaml'), 'someOtherKey: value\n');

    const mod = await import(DISCORD_NOTIFY_PATH);
    const url = mod.resolveDiscordWebhookUrl(dir, {
      globalConfigPath: join(globalDir, 'config.yaml'),
    });
    assert.equal(url, null);
  });

  test('tolerates missing config files (returns null)', async () => {
    const dir = makeTempProject();
    const mod = await import(DISCORD_NOTIFY_PATH);
    const url = mod.resolveDiscordWebhookUrl(dir, {
      globalConfigPath: join(dir, 'no-such-config.yaml'),
    });
    assert.equal(url, null);
  });

  test('private config webhook_url is a secret — never read from tracked file', async () => {
    // Simulate: a project config.yaml accidentally has a discord webhook,
    // but the private file takes precedence and the real secret is in private.
    const dir = makeTempProject();
    // Tracked config has a DIFFERENT (stale/wrong) webhook — private wins.
    writeWebhookConfig(join(dir, '.worklog', 'config.yaml'), WEBHOOK_PROJECT);
    writeWebhookConfig(join(dir, '.worklog', 'config.private.yaml'), WEBHOOK_PRIVATE);

    const mod = await import(DISCORD_NOTIFY_PATH);
    const url = mod.resolveDiscordWebhookUrl(dir);
    assert.equal(url, WEBHOOK_PRIVATE,
      'the private config must take precedence, never returning the project (tracked) value');
  });
});

// ---------------------------------------------------------------------------
// AC1 — changelog section extraction
// ---------------------------------------------------------------------------
describe('discord-notify: changelog extraction (AC1)', () => {
  test('extracts the requested version section with its date, stopping at the next section', async () => {
    const mod = await import(DISCORD_NOTIFY_PATH);
    const section = mod.extractChangelogSection(SAMPLE_CHANGELOG, '1.2.3');

    assert.ok(section, 'the v1.2.3 section should be found');
    assert.equal(section.date, '2026-01-15');
    assert.ok(section.text.includes('Added something (SA-ABC1)'));
    assert.ok(section.text.includes('Fixed a bug (SA-ABC2)'));
    assert.ok(
      !section.text.includes('Older feature'),
      'the section must not bleed into the next release section',
    );
  });

  test('returns null when the version section is absent', async () => {
    const mod = await import(DISCORD_NOTIFY_PATH);
    assert.equal(mod.extractChangelogSection(SAMPLE_CHANGELOG, '9.9.9'), null);
  });

  test('handles an empty changelog gracefully', async () => {
    const mod = await import(DISCORD_NOTIFY_PATH);
    assert.equal(mod.extractChangelogSection('', '1.2.3'), null);
  });
});

// ---------------------------------------------------------------------------
// AC4 — embed description truncation (Discord 4096-char limit)
// ---------------------------------------------------------------------------
describe('discord-notify: description truncation (AC4)', () => {
  test('leaves short text unchanged', async () => {
    const mod = await import(DISCORD_NOTIFY_PATH);
    const text = '### Features\n- Short changelog entry';
    assert.equal(mod.truncateForDiscord(text), text);
  });

  test('truncates over-long text to ≤ 4096 chars with an ellipsis marker', async () => {
    const mod = await import(DISCORD_NOTIFY_PATH);
    const long = 'x'.repeat(5000);
    const truncated = mod.truncateForDiscord(long);

    assert.ok(truncated.length <= 4096, 'truncated text must respect the Discord limit');
    assert.ok(
      truncated.includes('…') || truncated.includes('...'),
      'truncation should leave an ellipsis marker',
    );
    assert.ok(!truncated.includes('x'.repeat(4097)), 'over-long tail must be removed');
  });
});

// ---------------------------------------------------------------------------
// AC1 — embed payload shape
// ---------------------------------------------------------------------------
describe('discord-notify: embed payload shape (AC1)', () => {
  test('buildDiscordPayload includes version, tag, date, PR URL and a bounded description', async () => {
    const mod = await import(DISCORD_NOTIFY_PATH);
    const longChangelog = '### Features\n- entry\n'.repeat(800); // well over 4096 chars

    const payload = mod.buildDiscordPayload({
      version: '1.2.3',
      tag: 'v1.2.3',
      date: '2026-01-15',
      prUrl: 'https://github.com/org/repo/pull/42',
      changelog: longChangelog,
      projectName: 'TestProject',
    });

    assert.ok(Array.isArray(payload.embeds) && payload.embeds.length === 1);
    const embed = payload.embeds[0];
    assert.equal(embed.title, 'TestProject Release v1.2.3');
    assert.ok(
      embed.description.length <= 4096,
      'embed description must respect Discord limits',
    );

    const fields = Object.fromEntries(embed.fields.map((f) => [f.name, f.value]));
    assert.equal(fields.Version, '1.2.3');
    assert.equal(fields.Tag, 'v1.2.3');
    assert.equal(fields.Date, '2026-01-15');
    assert.equal(fields['Pull Request'], 'https://github.com/org/repo/pull/42');
  });

  test('buildDiscordPayload tolerates missing inputs without throwing', async () => {
    const mod = await import(DISCORD_NOTIFY_PATH);
    const payload = mod.buildDiscordPayload({});
    const embed = payload.embeds[0];
    assert.ok(embed.title, 'payload should still have a title');
    assert.ok(embed.description, 'payload should still have a description');
    assert.equal(embed.title, 'Release vunknown', 'title falls back when projectName is absent (AC3)');
  });

  test('buildDiscordPayload includes the project name in the title when supplied (AC1)', async () => {
    const mod = await import(DISCORD_NOTIFY_PATH);
    const payload = mod.buildDiscordPayload({ version: '2.0.0', projectName: 'ContextHub' });
    assert.equal(payload.embeds[0].title, 'ContextHub Release v2.0.0');
  });

  test('buildDiscordPayload includes the project name and version in the description (AC4)', async () => {
    const mod = await import(DISCORD_NOTIFY_PATH);
    const payload = mod.buildDiscordPayload({
      version: '1.2.3',
      changelog: '### Features\n- Added something\n',
      projectName: 'ContextHub',
    });
    const description = payload.embeds[0].description;
    assert.ok(description.includes('ContextHub v1.2.3'), 'description should name the project and version');
    assert.ok(description.includes('Added something'), 'description should still carry the changelog');
    assert.ok(
      description.length <= 4096,
      'the project header must not push the description past the Discord limit',
    );
  });

  test('buildDiscordPayload omits the project header from the description when projectName is absent (AC3/AC4)', async () => {
    const mod = await import(DISCORD_NOTIFY_PATH);
    const payload = mod.buildDiscordPayload({ version: '1.2.3', changelog: '### Features\n- X\n' });
    assert.ok(!payload.embeds[0].description.includes('**'), 'no header markdown without a project name');
  });
});

// ---------------------------------------------------------------------------
// AC3 — non-blocking notification (release exit code unchanged)
// ---------------------------------------------------------------------------
describe('discord-notify: non-blocking notification (AC3)', () => {
  test('skips without calling fetch when no webhook is configured (AC2)', async () => {
    const dir = makeTempProject();
    writeFileSync(join(dir, '.worklog', 'config.yaml'), 'projectName: Test\nprefix: TP\n');
    const mod = await import(DISCORD_NOTIFY_PATH);

    let fetchCalls = 0;
    const result = await mod.sendReleaseNotification(
      { version: '1.2.3', prUrl: 'https://github.com/o/r/pull/1', projectRoot: dir },
      {
        globalConfigPath: join(dir, 'no-global.yaml'),
        fetchFn: async () => { fetchCalls += 1; return { ok: true }; },
      },
    );

    assert.equal(result.success, true, 'a skipped notification is not a failure');
    assert.equal(result.notified, false);
    assert.equal(result.skipped, true);
    assert.equal(fetchCalls, 0, 'fetch must not be called when no webhook is configured');
  });

  test('posts the payload to the resolved webhook and reports success', async () => {
    const dir = makeTempProject();
    writeWebhookConfig(join(dir, '.worklog', 'config.yaml'), WEBHOOK_PROJECT);
    writeFileSync(join(dir, 'CHANGELOG.md'), SAMPLE_CHANGELOG);
    const mod = await import(DISCORD_NOTIFY_PATH);

    let postedUrl = null;
    let body = null;
    const fetchFn = async (url, opts) => {
      postedUrl = url;
      body = JSON.parse(opts.body);
      return { ok: true, status: 204, statusText: 'No Content' };
    };

    const result = await mod.sendReleaseNotification(
      { version: '1.2.3', prUrl: 'https://github.com/o/r/pull/1', projectRoot: dir },
      { fetchFn },
    );

    assert.equal(result.success, true);
    assert.equal(result.notified, true);
    assert.equal(postedUrl, WEBHOOK_PROJECT);
    // The config's projectName ('Test Project') is included in the title (AC1).
    assert.equal(body.embeds[0].title, 'Test Project Release v1.2.3');
    assert.ok(
      body.embeds[0].description.includes('Added something (SA-ABC1)'),
      'the posted changelog should be the released version section',
    );
  });

  test('a rejected fetch is a logged warning, not a release failure', async () => {
    const dir = makeTempProject();
    writeWebhookConfig(join(dir, '.worklog', 'config.yaml'), WEBHOOK_PROJECT);
    const mod = await import(DISCORD_NOTIFY_PATH);

    const result = await mod.sendReleaseNotification(
      { version: '1.2.3', prUrl: 'https://github.com/o/r/pull/1', projectRoot: dir },
      { fetchFn: async () => { throw new Error('network down'); } },
    );

    assert.equal(result.success, true, 'a notification failure must never fail the release');
    assert.equal(result.notified, false);
    assert.ok(result.error.includes('network down'));
  });

  test('an HTTP error status is a logged warning, not a release failure', async () => {
    const dir = makeTempProject();
    writeWebhookConfig(join(dir, '.worklog', 'config.yaml'), WEBHOOK_PROJECT);
    const mod = await import(DISCORD_NOTIFY_PATH);

    const result = await mod.sendReleaseNotification(
      { version: '1.2.3', prUrl: null, projectRoot: dir },
      { fetchFn: async () => ({ ok: false, status: 429, statusText: 'Too Many Requests' }) },
    );

    assert.equal(result.success, true);
    assert.equal(result.notified, false);
    assert.ok(result.error.includes('429'));
  });

  test('falls back to the current date and sends without a changelog when the section is missing', async () => {
    const dir = makeTempProject();
    writeWebhookConfig(join(dir, '.worklog', 'config.yaml'), WEBHOOK_PROJECT);
    writeFileSync(
      join(dir, 'CHANGELOG.md'),
      '# Changelog\n\n## v9.9.9 (2030-01-01)\n\n### Features\n- other\n',
    );
    const mod = await import(DISCORD_NOTIFY_PATH);

    let body = null;
    const result = await mod.sendReleaseNotification(
      { version: '1.2.3', prUrl: 'https://github.com/o/r/pull/9', projectRoot: dir },
      {
        fetchFn: async (url, opts) => { body = JSON.parse(opts.body); return { ok: true }; },
        now: () => new Date('2026-02-02T00:00:00Z'),
      },
    );

    assert.equal(result.notified, true);
    const dateField = body.embeds[0].fields.find((f) => f.name === 'Date');
    assert.equal(dateField.value, '2026-02-02');
  });
});

// ---------------------------------------------------------------------------
// Hook placement in run-release.js — post-verification, never on dry-run
// ---------------------------------------------------------------------------
describe('discord-notify: run-release.js hook', () => {
  test('run-release.js imports sendReleaseNotification from discord-notify.js', () => {
    const content = readFileSync(RUN_RELEASE_PATH, 'utf-8');
    assert.ok(
      content.includes("import { sendReleaseNotification } from './discord-notify.js'"),
      'run-release.js should import sendReleaseNotification from discord-notify.js',
    );
  });

  test('the notification call site sits after merge verification succeeds', () => {
    const content = readFileSync(RUN_RELEASE_PATH, 'utf-8');
    const verifyIdx = content.indexOf('const mergeVerification = verifyReleaseMerge(version)');
    const notifyIdx = content.indexOf('sendReleaseNotification(');
    assert.ok(verifyIdx >= 0, 'run-release.js should call verifyReleaseMerge');
    assert.ok(
      notifyIdx > verifyIdx,
      'the notification must run only after the release merge is verified',
    );
  });

  test('the notification call site sits after the dry-run early return', () => {
    const content = readFileSync(RUN_RELEASE_PATH, 'utf-8');
    const dryRunReturnIdx = content.indexOf('Dry-run complete');
    const notifyIdx = content.indexOf('sendReleaseNotification(');
    assert.ok(dryRunReturnIdx >= 0, 'run-release.js should have a dry-run early return');
    assert.ok(
      notifyIdx > dryRunReturnIdx,
      'a dry-run must never trigger a notification',
    );
  });
});

// ---------------------------------------------------------------------------
// AC2 — gitignore (private file must never be tracked)
// ---------------------------------------------------------------------------
describe('discord-notify: gitignore (AC2)', () => {
  test('.gitignore explicitly ignores .worklog/config.private.yaml', async () => {
    const content = readFileSync(GITIGNORE_PATH, 'utf-8');
    const lines = content.split('\n').map((l) => l.trim());
    assert.ok(
      lines.includes('.worklog/config.private.yaml'),
      '.gitignore must contain an explicit ignore entry for .worklog/config.private.yaml',
    );
    assert.ok(
      !lines.includes('!.worklog/config.private.yaml'),
      '.worklog/config.private.yaml must not be re-included (it is a secret)',
    );
  });

  test('.gitignore re-includes the example template so it can be committed', async () => {
    const content = readFileSync(GITIGNORE_PATH, 'utf-8');
    assert.ok(
      content.includes('!.worklog/config.private.yaml.example'),
      '.gitignore must re-include .worklog/config.private.yaml.example so the template is trackable',
    );
  });

  test('.worklog/config.yaml is still tracked (un-ignore present)', async () => {
    const content = readFileSync(GITIGNORE_PATH, 'utf-8');
    assert.ok(
      content.includes('!.worklog/config.yaml'),
      '.gitignore must un-ignore .worklog/config.yaml so it remains tracked',
    );
  });

  test('git reports .worklog/config.private.yaml as ignored', () => {
    const res = spawnSync('git', ['check-ignore', '.worklog/config.private.yaml'], {
      cwd: REPO_ROOT,
      encoding: 'utf-8',
    });
    assert.equal(res.status, 0, `git check-ignore should report the private file as ignored: ${res.stderr}`);
    assert.ok(
      res.stdout.includes('.worklog/config.private.yaml'),
      'git check-ignore should name the private config file',
    );
  });

  test('git does NOT ignore the example template', () => {
    const res = spawnSync('git', ['check-ignore', '.worklog/config.private.yaml.example'], {
      cwd: REPO_ROOT,
      encoding: 'utf-8',
    });
    assert.equal(res.status, 1, 'the example template must not be ignored (green addable)');
  });

  test('git does NOT ignore the tracked .worklog/config.yaml', () => {
    const res = spawnSync('git', ['check-ignore', '.worklog/config.yaml'], {
      cwd: REPO_ROOT,
      encoding: 'utf-8',
    });
    assert.equal(res.status, 1, '.worklog/config.yaml must remain tracked (not ignored)');
  });

  test('git still ignores .worklog runtime files (e.g. worklog.db)', () => {
    const res = spawnSync('git', ['check-ignore', '.worklog/worklog.db'], {
      cwd: REPO_ROOT,
      encoding: 'utf-8',
    });
    assert.equal(res.status, 0, '.worklog/worklog.db must stay ignored after the .worklog/* change');
  });

  test('git tracks plugin config yaml but ignores plugin code', () => {
    const yamlRes = spawnSync('git', ['check-ignore', '.worklog/plugins/example/plugin.yaml'], {
      cwd: REPO_ROOT,
      encoding: 'utf-8',
    });
    assert.equal(yamlRes.status, 1, 'plugin config yaml should be trackable');

    const codeRes = spawnSync('git', ['check-ignore', '.worklog/plugins/example/plugin.js'], {
      cwd: REPO_ROOT,
      encoding: 'utf-8',
    });
    assert.equal(codeRes.status, 0, 'plugin code must stay ignored');
  });
});

// ---------------------------------------------------------------------------
// AC4 — committed example template (placeholder, no real token)
// ---------------------------------------------------------------------------
describe('discord-notify: example template (AC4)', () => {
  test('.worklog/config.private.yaml.example exists and shows the expected shape', async () => {
    assert.ok(existsSync(EXAMPLE_PATH), '.worklog/config.private.yaml.example should exist');
    const content = readFileSync(EXAMPLE_PATH, 'utf-8');
    assert.ok(content.includes('discord:'), 'example should document the discord config block');
    assert.ok(
      content.includes('webhook_url:'),
      'example should document the discord.webhook_url key',
    );
    assert.ok(
      content.includes('<webhook_id>') || content.includes('<id>') || content.includes('<token>'),
      'example must use a placeholder, not a real token',
    );
  });

  test('the example contains no real Discord token URL', async () => {
    const content = readFileSync(EXAMPLE_PATH, 'utf-8');
    // A real token is a long numeric id + alphanumeric secret; placeholders use <...>.
    const realTokenLike = /api\/webhooks\/\d+\/[A-Za-z0-9_-]{20,}/;
    assert.ok(
      !realTokenLike.test(content),
      'the example must not contain a real Discord webhook token',
    );
  });
});

// ---------------------------------------------------------------------------
// AC6 — documentation
// ---------------------------------------------------------------------------
describe('discord-notify: documentation (AC6)', () => {
  test('SKILL.md documents the Discord notification and its config schema', () => {
    const content = readFileSync(SKILL_MD_PATH, 'utf-8');
    assert.ok(
      content.includes('discord.webhook_url'),
      'SKILL.md should document the discord.webhook_url config key',
    );
    assert.ok(
      /discord/i.test(content),
      'SKILL.md should mention Discord',
    );
    assert.ok(
      content.includes('non-blocking'),
      'SKILL.md should document the non-blocking notification semantics',
    );
    assert.ok(
      content.includes('config.private.yaml'),
      'SKILL.md should document the private config file layer',
    );
  });

  test('ship-skill-reference.md documents the module, hook point and config schema', () => {
    const content = readFileSync(REFERENCE_PATH, 'utf-8');
    assert.ok(
      content.includes('discord-notify.js'),
      'the reference doc should list the new discord-notify.js module',
    );
    assert.ok(
      content.includes('discord.webhook_url'),
      'the reference doc should document the discord.webhook_url config key',
    );
    assert.ok(
      content.includes('config.private.yaml'),
      'docs/dev/ship-skill-reference.md should document the private config layer',
    );
    assert.ok(
      /globalConfigPath|global fallback/i.test(content),
      'the reference doc should document the global fallback',
    );
  });

  test('skill/ship/docs/dev/ship-skill-reference.md documents the private layer and precedence', () => {
    const content = readFileSync(SHIP_REFERENCE_PATH, 'utf-8');
    assert.ok(
      content.includes('config.private.yaml'),
      'skill/ship/docs/dev/ship-skill-reference.md should document the private config layer',
    );
    assert.ok(
      content.includes('discord.webhook_url'),
      'skill/ship/docs/dev/ship-skill-reference.md should document the webhook key',
    );
  });

  test('skill/ship/SKILL.md documents the gitignore requirement for the private file', () => {
    const content = readFileSync(SKILL_MD_PATH, 'utf-8');
    assert.ok(
      /gitignor/i.test(content),
      'SKILL.md should state the private file is gitignored',
    );
  });
});

// ---------------------------------------------------------------------------
// SA-0MUVWL09T001N5P4 — project pitch + release focus composition
// ---------------------------------------------------------------------------

/** A fetch stub returning a fixed assistant message (injected LLM boundary). */
function stubLlmFetch(content) {
  return async () => ({
    ok: true,
    json: async () => ({ choices: [{ message: { content } }] }),
  });
}

/** Write a config with a webhook and an optional projectDescription. */
function writeCompositionConfig(path, { webhookUrl = WEBHOOK_PROJECT, description } = {}) {
  mkdirSync(dirname(path), { recursive: true });
  let yaml = `projectName: Test Project\nprefix: TP\ndiscord:\n  webhook_url: ${webhookUrl}\n`;
  if (description) yaml += `projectDescription: ${description}\n`;
  writeFileSync(path, yaml);
}

describe('discord-notify: project description + pitch (SA-0MUVWL09T001N5P4)', () => {
  const LLM_ENV_KEYS = [
    'DEEPSEEK_API_KEY', 'LLM_BASE_URL', 'LLM_MODEL', 'LLM_API_KEY_ENV',
    'LLM_API_KEY', 'LLM_TIMEOUT_MS',
  ];
  let savedEnv;
  beforeEach(() => {
    savedEnv = {};
    for (const key of LLM_ENV_KEYS) {
      savedEnv[key] = process.env[key];
      delete process.env[key];
    }
  });
  afterEach(() => {
    for (const key of LLM_ENV_KEYS) {
      if (savedEnv[key] === undefined) delete process.env[key];
      else process.env[key] = savedEnv[key];
    }
  });

  test('extractReadmePitch returns the leading prose before the first ## heading', async () => {
    const mod = await import(DISCORD_NOTIFY_PATH);
    const readme = '# Project\n\nA great tool for testing.\n\n## Install\n\nnpm i\n';
    assert.equal(mod.extractReadmePitch(readme), '# Project\n\nA great tool for testing.');
  });

  test('extractReadmePitch caps the prose at ~1000 characters', async () => {
    const mod = await import(DISCORD_NOTIFY_PATH);
    assert.equal(mod.extractReadmePitch('a'.repeat(5000)).length, 1000);
  });

  test('resolveProjectDescription uses the same precedence as projectName', async () => {
    const mod = await import(DISCORD_NOTIFY_PATH);
    const dir = makeTempProject();
    const globalDir = makeTempProject();
    writeFileSync(join(globalDir, 'config.yaml'), 'projectDescription: global desc\n');
    const globalPath = join(globalDir, 'config.yaml');

    assert.equal(mod.resolveProjectDescription(dir, { globalConfigPath: globalPath }), 'global desc');

    writeFileSync(join(dir, '.worklog', 'config.yaml'), 'projectDescription: project desc\n');
    assert.equal(mod.resolveProjectDescription(dir, { globalConfigPath: globalPath }), 'project desc');

    writeFileSync(join(dir, '.worklog', 'config.private.yaml'), 'projectDescription: private desc\n');
    assert.equal(mod.resolveProjectDescription(dir, { globalConfigPath: globalPath }), 'private desc');
  });

  test('resolveProjectDescription returns null when unset everywhere', async () => {
    const mod = await import(DISCORD_NOTIFY_PATH);
    const dir = makeTempProject();
    assert.equal(mod.resolveProjectDescription(dir, { globalConfigPath: join(dir, 'none.yaml') }), null);
  });

  test('resolveProjectPitch prefers the configured description over README generation', async () => {
    process.env.DEEPSEEK_API_KEY = 'test-key';
    const mod = await import(DISCORD_NOTIFY_PATH);
    const dir = makeTempProject();
    writeFileSync(join(dir, '.worklog', 'config.yaml'), 'projectDescription: A configured pitch.\n');
    const pitch = await mod.resolveProjectPitch(dir, {
      globalConfigPath: join(dir, 'none.yaml'),
      readmeContent: '# X\n\nsome readme prose',
      llmFetchFn: stubLlmFetch('Should not be used.'),
    });
    assert.equal(pitch, 'A configured pitch.');
  });

  test('resolveProjectPitch generates the pitch from README prose when unset', async () => {
    process.env.DEEPSEEK_API_KEY = 'test-key';
    const mod = await import(DISCORD_NOTIFY_PATH);
    const dir = makeTempProject();
    const pitch = await mod.resolveProjectPitch(dir, {
      globalConfigPath: join(dir, 'none.yaml'),
      readmeContent: '# Project\n\nA tool for testing releases.',
      llmFetchFn: stubLlmFetch('Project is a tool for testing releases.'),
    });
    assert.equal(pitch, 'Project is a tool for testing releases.');
  });

  test('resolveProjectPitch clamps an over-long generated pitch to three sentences', async () => {
    process.env.DEEPSEEK_API_KEY = 'test-key';
    const mod = await import(DISCORD_NOTIFY_PATH);
    const dir = makeTempProject();
    const pitch = await mod.resolveProjectPitch(dir, {
      globalConfigPath: join(dir, 'none.yaml'),
      readmeContent: '# Project\n\nProse.',
      llmFetchFn: stubLlmFetch('One. Two. Three. Four.'),
    });
    assert.equal(pitch, 'One. Two. Three.');
  });

  test('resolveProjectPitch generates the pitch via the local proxy author model (SA-0MX10FLAI002LEBE)', async () => {
    process.env.LLM_BASE_URL = 'http://localhost:8000/v1';
    process.env.LLM_MODEL = 'author';
    // No DEEPSEEK_API_KEY: the local proxy is keyless.
    const mod = await import(DISCORD_NOTIFY_PATH);
    const dir = makeTempProject();
    let requestUrl;
    const pitch = await mod.resolveProjectPitch(dir, {
      globalConfigPath: join(dir, 'none.yaml'),
      readmeContent: '# Project\n\nA tool for testing releases.',
      llmFetchFn: async (url) => {
        requestUrl = url;
        return {
          ok: true,
          json: async () => ({ choices: [{ message: { content: 'Project is a tool for testing releases.' } }] }),
        };
      },
    });
    assert.equal(requestUrl, 'http://localhost:8000/v1/chat/completions');
    assert.equal(pitch, 'Project is a tool for testing releases.');
  });

  test('resolveProjectPitch omits the pitch when generation is unavailable', async () => {
    delete process.env.DEEPSEEK_API_KEY;
    const mod = await import(DISCORD_NOTIFY_PATH);
    const dir = makeTempProject();
    const pitch = await mod.resolveProjectPitch(dir, {
      globalConfigPath: join(dir, 'none.yaml'),
      readmeContent: '# Project\n\nA tool.',
      llmFetchFn: stubLlmFetch('never'),
    });
    assert.equal(pitch, null);
  });

  test('resolveProjectPitch omits the pitch when there is no README prose', async () => {
    process.env.DEEPSEEK_API_KEY = 'test-key';
    const mod = await import(DISCORD_NOTIFY_PATH);
    const dir = makeTempProject();
    const pitch = await mod.resolveProjectPitch(dir, {
      globalConfigPath: join(dir, 'none.yaml'),
      readmePath: join(dir, 'missing.md'),
    });
    assert.equal(pitch, null);
  });
});

describe('discord-notify: release focus extraction (SA-0MUVWL09T001N5P4)', () => {
  test('extracts the marker and removes it from the body', async () => {
    const mod = await import(DISCORD_NOTIFY_PATH);
    const text = '> **Release focus:** Co-op mode lands.\n### Features\n- A\n';
    const { focus, body } = mod.extractReleaseFocus(text);
    assert.equal(focus, 'Co-op mode lands.');
    assert.ok(!body.includes('Release focus'), 'marker must be removed from the body');
    assert.ok(body.includes('### Features'), 'the rest of the section is preserved');
  });

  test('returns null focus and an unchanged body when the marker is absent', async () => {
    const mod = await import(DISCORD_NOTIFY_PATH);
    const { focus, body } = mod.extractReleaseFocus('### Features\n- A\n');
    assert.equal(focus, null);
    assert.equal(body, '### Features\n- A');
  });
});

describe('discord-notify: ordered description composition (SA-0MUVWL09T001N5P4)', () => {
  test('orders paragraphs pitch → focus → project/version line → changelog', async () => {
    const mod = await import(DISCORD_NOTIFY_PATH);
    const payload = mod.buildDiscordPayload({
      version: '1.2.3', projectName: 'TestProject',
      pitch: 'Pitch line.', focus: 'Focus line.',
      changelog: '### Features\n- A',
    });
    const d = payload.embeds[0].description;
    assert.ok(d.indexOf('Pitch line.') < d.indexOf('Focus line.'));
    assert.ok(d.indexOf('Focus line.') < d.indexOf('**TestProject v1.2.3**'));
    assert.ok(d.indexOf('**TestProject v1.2.3**') < d.indexOf('### Features'));
  });

  test('omits pitch and focus paragraphs when absent', async () => {
    const mod = await import(DISCORD_NOTIFY_PATH);
    const d = mod.buildDiscordPayload({ version: '1.2.3', projectName: 'P', changelog: '### Features' })
      .embeds[0].description;
    assert.ok(d.startsWith('**P v1.2.3**'), 'no leading paragraphs when pitch/focus are absent');
  });

  test('truncates the composed description to ≤ 4096 characters', async () => {
    const mod = await import(DISCORD_NOTIFY_PATH);
    const d = mod.buildDiscordPayload({
      version: '1.2.3', projectName: 'P', pitch: 'pitch', focus: 'focus',
      changelog: 'x'.repeat(9000),
    }).embeds[0].description;
    assert.ok(d.length <= 4096, 'composed description must respect the Discord limit');
  });
});

describe('discord-notify: notification composition integration (SA-0MUVWL09T001N5P4)', () => {
  test('includes the configured pitch and extracts the focus from the changelog section', async () => {
    const dir = makeTempProject();
    writeCompositionConfig(join(dir, '.worklog', 'config.yaml'), { description: 'A config pitch.' });
    writeFileSync(
      join(dir, 'CHANGELOG.md'),
      '# Changelog\n\n## v1.2.3 (2026-01-15)\n> **Release focus:** Co-op mode lands.\n### Features\n- Added something\n',
    );
    const mod = await import(DISCORD_NOTIFY_PATH);

    let body = null;
    const result = await mod.sendReleaseNotification(
      { version: '1.2.3', projectRoot: dir },
      {
        fetchFn: async (_url, opts) => { body = JSON.parse(opts.body); return { ok: true }; },
        globalConfigPath: join(dir, 'none.yaml'),
        readmePath: join(dir, 'none.md'),
      },
    );

    assert.equal(result.notified, true);
    const d = body.embeds[0].description;
    assert.ok(d.includes('A config pitch.'), 'configured pitch included');
    assert.ok(d.includes('Co-op mode lands.'), 'focus included');
    assert.ok(!d.includes('Release focus'), 'marker must not be duplicated');
    assert.ok(d.indexOf('A config pitch.') < d.indexOf('Co-op mode lands.'));
    assert.ok(d.indexOf('Co-op mode lands.') < d.indexOf('Added something'));
  });

  test('omits pitch and focus when unavailable and still sends the changelog', async () => {
    const dir = makeTempProject();
    writeWebhookConfig(join(dir, '.worklog', 'config.yaml'), WEBHOOK_PROJECT);
    writeFileSync(join(dir, 'CHANGELOG.md'), SAMPLE_CHANGELOG);
    const mod = await import(DISCORD_NOTIFY_PATH);

    let body = null;
    const result = await mod.sendReleaseNotification(
      { version: '1.2.3', projectRoot: dir },
      {
        fetchFn: async (_url, opts) => { body = JSON.parse(opts.body); return { ok: true }; },
        globalConfigPath: join(dir, 'none.yaml'),
        readmePath: join(dir, 'none.md'),
      },
    );

    assert.equal(result.notified, true);
    const d = body.embeds[0].description;
    assert.ok(d.includes('Added something (SA-ABC1)'));
    assert.ok(!d.includes('Release focus'));
  });
});

// ---------------------------------------------------------------------------
// SA-0MUVWL0SY005MEWS — projectDescription documentation
// ---------------------------------------------------------------------------
describe('docs: projectDescription documented (SA-0MUVWL0SY005MEWS)', () => {
  test('ship references document projectDescription and its README/LLM fallback', () => {
    for (const path of [REFERENCE_PATH, SHIP_REFERENCE_PATH]) {
      const content = readFileSync(path, 'utf-8');
      assert.ok(content.includes('projectDescription'), `${path} should document projectDescription`);
      assert.ok(/README/i.test(content), `${path} should document the README pitch fallback`);
    }
  });

  test('SKILL.md documents projectDescription and the description ordering', () => {
    const content = readFileSync(SKILL_MD_PATH, 'utf-8');
    assert.ok(content.includes('projectDescription'), 'SKILL.md should document projectDescription');
    assert.ok(/README/i.test(content), 'SKILL.md should document the README pitch fallback');
    assert.ok(/Release focus/i.test(content), 'SKILL.md should document the release-focus paragraph');
  });
});

// ---------------------------------------------------------------------------
// SA-0MUWCIFU2006K39K — project call-to-action (CTA) in the release report
// ---------------------------------------------------------------------------

/** Reproduces AI_Hell/.worklog/config.yaml (WL-0MUWCGF670087GAS). */
const AI_HELL_CTA =
  '[Play the alpha release](https://sorratheorc.github.io/AI_Hell/). ' +
  'Provide feedback in [Discord](https://discord.gg/gUKQTFkzQ4)';

/** Write a config with a webhook and an optional CTA. */
function writeCtaConfig(path, { webhookUrl = WEBHOOK_PROJECT, cta } = {}) {
  mkdirSync(dirname(path), { recursive: true });
  let yaml = `projectName: Test Project\nprefix: TP\ndiscord:\n  webhook_url: ${webhookUrl}\n`;
  if (cta !== undefined) yaml += `cta: "${cta}"\n`;
  writeFileSync(path, yaml);
}

describe('discord-notify: CTA config resolution (SA-0MUWCIFU2006K39K AC1)', () => {
  test('exports readCtaFromConfig and resolveCta', async () => {
    const mod = await import(DISCORD_NOTIFY_PATH);
    assert.equal(typeof mod.readCtaFromConfig, 'function');
    assert.equal(typeof mod.resolveCta, 'function');
  });

  test('readCtaFromConfig returns the top-level cta scalar verbatim (markdown preserved)', async () => {
    const mod = await import(DISCORD_NOTIFY_PATH);
    const dir = makeTempProject();
    const path = join(dir, '.worklog', 'config.yaml');
    writeCtaConfig(path, { cta: AI_HELL_CTA });
    assert.equal(mod.readCtaFromConfig(path), AI_HELL_CTA);
  });

  test('readCtaFromConfig returns null for missing file, absent/empty key and unreadable path', async () => {
    const mod = await import(DISCORD_NOTIFY_PATH);
    const dir = makeTempProject();
    assert.equal(mod.readCtaFromConfig(join(dir, 'missing.yaml')), null);

    const path = join(dir, '.worklog', 'config.yaml');
    writeFileSync(path, 'projectName: Test Project\n');
    assert.equal(mod.readCtaFromConfig(path), null);

    writeFileSync(path, 'cta: "   "\n');
    assert.equal(mod.readCtaFromConfig(path), null);

    // A directory cannot be read as a file — treated as absent (AC3).
    assert.equal(mod.readCtaFromConfig(join(dir, '.worklog')), null);
  });

  test('resolveCta uses the same three-layer precedence as projectName', async () => {
    const mod = await import(DISCORD_NOTIFY_PATH);
    const dir = makeTempProject();
    const globalDir = makeTempProject();
    writeCtaConfig(join(globalDir, 'config.yaml'), { cta: 'global cta' });
    const globalPath = join(globalDir, 'config.yaml');

    assert.equal(mod.resolveCta(dir, { globalConfigPath: globalPath }), 'global cta');

    writeCtaConfig(join(dir, '.worklog', 'config.yaml'), { cta: 'project cta' });
    assert.equal(mod.resolveCta(dir, { globalConfigPath: globalPath }), 'project cta');

    writeCtaConfig(join(dir, '.worklog', 'config.private.yaml'), { cta: 'private cta' });
    assert.equal(mod.resolveCta(dir, { globalConfigPath: globalPath }), 'private cta');
  });

  test('resolveCta returns null when unset everywhere and for a malformed cta key', async () => {
    const mod = await import(DISCORD_NOTIFY_PATH);
    const dir = makeTempProject();
    assert.equal(mod.resolveCta(dir, { globalConfigPath: join(dir, 'none.yaml') }), null);

    // A nested (non-scalar) cta is malformed — omitted, not thrown (AC3).
    writeFileSync(join(dir, '.worklog', 'config.yaml'), 'cta:\n  nested: value\n');
    assert.equal(mod.resolveCta(dir, { globalConfigPath: join(dir, 'none.yaml') }), null);
  });
});

describe('discord-notify: CTA embed composition (SA-0MUWCIFU2006K39K AC2/AC4)', () => {
  test('places the CTA after pitch/focus/version and immediately before the changelog', async () => {
    const mod = await import(DISCORD_NOTIFY_PATH);
    const d = mod.buildDiscordPayload({
      version: '1.2.3', projectName: 'AI Hell',
      pitch: 'Pitch line.', focus: 'Focus line.',
      cta: AI_HELL_CTA,
      changelog: '### Features\n- A',
    }).embeds[0].description;

    assert.ok(d.indexOf('Pitch line.') < d.indexOf('Focus line.'));
    assert.ok(d.indexOf('Focus line.') < d.indexOf('**AI Hell v1.2.3**'));
    assert.ok(d.indexOf('**AI Hell v1.2.3**') < d.indexOf(AI_HELL_CTA));
    assert.ok(d.indexOf(AI_HELL_CTA) < d.indexOf('### Features'));
  });

  test('preserves the markdown link syntax of the configured CTA verbatim', async () => {
    const mod = await import(DISCORD_NOTIFY_PATH);
    const d = mod.buildDiscordPayload({ version: '1.2.3', cta: AI_HELL_CTA, changelog: 'x' })
      .embeds[0].description;
    assert.ok(d.includes('[Play the alpha release](https://sorratheorc.github.io/AI_Hell/)'));
    assert.ok(d.includes(AI_HELL_CTA));
  });

  test('omits the CTA paragraph when absent, leaving the embed unchanged', async () => {
    const mod = await import(DISCORD_NOTIFY_PATH);
    const base = mod.buildDiscordPayload({
      version: '1.2.3', projectName: 'P', pitch: 'pitch', focus: 'focus', changelog: '### Features',
    }).embeds[0].description;
    const withNull = mod.buildDiscordPayload({
      version: '1.2.3', projectName: 'P', pitch: 'pitch', focus: 'focus', changelog: '### Features', cta: null,
    }).embeds[0].description;

    assert.equal(withNull, base);
    assert.ok(!base.includes('Play the alpha release'));
  });

  test('truncates the composed description including a long CTA to ≤ 4096 characters', async () => {
    const mod = await import(DISCORD_NOTIFY_PATH);
    const d = mod.buildDiscordPayload({
      version: '1.2.3', projectName: 'P',
      cta: 'cta '.repeat(2000),
      changelog: 'x'.repeat(9000),
    }).embeds[0].description;
    assert.ok(d.length <= 4096, 'composed description must respect the Discord limit');
    assert.ok(d.endsWith('…'), 'truncated description uses the ellipsis marker');
  });
});

describe('discord-notify: CTA notification integration (SA-0MUWCIFU2006K39K AC3/AC6)', () => {
  test('posts the AI_Hell-configured CTA in the composed embed description (AC6)', async () => {
    const dir = makeTempProject();
    // Reproduces AI_Hell/.worklog/config.yaml verbatim.
    writeFileSync(
      join(dir, '.worklog', 'config.yaml'),
      `projectName: AI Hell\nprefix: AH\nautoSync: false\ncta: "${AI_HELL_CTA}"\n`,
    );
    writeFileSync(
      join(dir, 'CHANGELOG.md'),
      '# Changelog\n\n## v1.0.0 (2026-01-15)\n### Features\n- Added something\n',
    );
    // AI_Hell keeps its webhook outside the tracked project config; inject one
    // so the simulated release actually sends (the CTA still comes from the
    // reproduced project config above).
    const globalPath = join(dir, 'global-config.yaml');
    writeFileSync(globalPath, `discord:\n  webhook_url: ${WEBHOOK_PROJECT}\n`);
    const mod = await import(DISCORD_NOTIFY_PATH);

    let body = null;
    const result = await mod.sendReleaseNotification(
      { version: '1.0.0', projectRoot: dir },
      {
        fetchFn: async (_url, opts) => { body = JSON.parse(opts.body); return { ok: true }; },
        globalConfigPath: globalPath,
        readmePath: join(dir, 'none.md'),
      },
    );

    assert.equal(result.notified, true);
    const d = body.embeds[0].description;
    assert.ok(d.includes('[Play the alpha release](https://sorratheorc.github.io/AI_Hell/)'));
    assert.ok(d.includes(AI_HELL_CTA), 'the full AI_Hell CTA is present verbatim');
    assert.ok(d.indexOf('**AI Hell v1.0.0**') < d.indexOf(AI_HELL_CTA));
    assert.ok(d.indexOf(AI_HELL_CTA) < d.indexOf('Added something'));
  });

  test('still sends and omits the CTA when the config is malformed (non-blocking, AC3)', async () => {
    const dir = makeTempProject();
    writeFileSync(
      join(dir, '.worklog', 'config.yaml'),
      `discord:\n  webhook_url: ${WEBHOOK_PROJECT}\ncta:\n  nested: value\n`,
    );
    writeFileSync(join(dir, 'CHANGELOG.md'), SAMPLE_CHANGELOG);
    const mod = await import(DISCORD_NOTIFY_PATH);

    let body = null;
    const result = await mod.sendReleaseNotification(
      { version: '1.2.3', projectRoot: dir },
      {
        fetchFn: async (_url, opts) => { body = JSON.parse(opts.body); return { ok: true }; },
        globalConfigPath: join(dir, 'none.yaml'),
        readmePath: join(dir, 'none.md'),
      },
    );

    assert.equal(result.success, true);
    assert.equal(result.notified, true);
    assert.ok(!body.embeds[0].description.includes('nested'));
  });
});

// ---------------------------------------------------------------------------
// SA-0MUWCIFU2006K39K AC7 — cta documented in the ship skill + references
// ---------------------------------------------------------------------------
describe('docs: cta documented (SA-0MUWCIFU2006K39K AC7)', () => {
  test('ship references document the cta key, precedence and placement', () => {
    for (const path of [REFERENCE_PATH, SHIP_REFERENCE_PATH]) {
      const content = readFileSync(path, 'utf-8');
      assert.ok(/cta/i.test(content), `${path} should document the cta config key`);
      assert.ok(
        /call-to-action/i.test(content),
        `${path} should describe the cta as a call-to-action`,
      );
    }
  });

  test('SKILL.md documents the cta key and its placement in the embed', () => {
    const content = readFileSync(SKILL_MD_PATH, 'utf-8');
    assert.ok(/cta/i.test(content), 'SKILL.md should document the cta config key');
    assert.ok(/call-to-action/i.test(content), 'SKILL.md should describe the cta');
  });
});

// ---------------------------------------------------------------------------
// SA-0MV0QEI3Q0063KH3 AC5 — release provenance guard (defence in depth)
// ---------------------------------------------------------------------------

/**
 * The 2026-10-09 incident: `run-release.js` treated a merge-script exit 0 as a
 * completed release, resolved the newest *reachable* tag (`v0.1.18`, already
 * shipped on 2026-10-06) via `git describe`, verified it (it genuinely exists
 * on `origin/main`) and announced it. AC5 requires the notifier itself to
 * independently refuse to send unless the version tag was newly created by
 * this run — a second guard beneath the wrapper's newly-created-tag gate.
 */
describe('discord-notify: release provenance guard (SA-0MV0QEI3Q0063KH3 AC5)', () => {
  test('exports the isVersionTagNew helper', async () => {
    const mod = await import(DISCORD_NOTIFY_PATH);
    assert.equal(typeof mod.isVersionTagNew, 'function');
  });

  test('isVersionTagNew: a pre-existing tag is never "new"', async () => {
    const mod = await import(DISCORD_NOTIFY_PATH);
    assert.equal(mod.isVersionTagNew('0.1.18', { preRunTags: new Set(['v0.1.18', 'v0.1.17']) }), false);
    assert.equal(mod.isVersionTagNew('0.1.18', { preRunTags: ['v0.1.18'] }), false);
    assert.equal(mod.isVersionTagNew('0.2.0', { preRunTags: new Set(['v0.1.18', 'v0.1.17']) }), true);
    assert.equal(mod.isVersionTagNew('0.2.0', { preRunTags: ['v0.1.18'] }), true);
  });

  test('isVersionTagNew: explicit flag and fail-closed snapshot semantics', async () => {
    const mod = await import(DISCORD_NOTIFY_PATH);
    assert.equal(mod.isVersionTagNew('0.2.0', { tagCreatedByThisRun: false }), false);
    assert.equal(mod.isVersionTagNew('0.2.0', { tagCreatedByThisRun: true }), true);
    // `null` snapshot means provenance could not be read — fail closed.
    assert.equal(mod.isVersionTagNew('0.2.0', { preRunTags: null }), false);
    // No provenance information supplied → guard not applicable (legacy callers).
    assert.equal(mod.isVersionTagNew('0.2.0'), true);
    // A stale snapshot wins over an optimistic explicit flag (conservative).
    assert.equal(
      mod.isVersionTagNew('0.1.18', { preRunTags: new Set(['v0.1.18']), tagCreatedByThisRun: true }),
      false,
    );
    // A missing/falsey version is never new.
    assert.equal(mod.isVersionTagNew(null, { preRunTags: new Set() }), false);
  });

  test('refuses to send (no fetch) when the version tag pre-existed the run', async () => {
    const dir = makeTempProject();
    writeWebhookConfig(join(dir, '.worklog', 'config.yaml'), WEBHOOK_PROJECT);
    writeFileSync(join(dir, 'CHANGELOG.md'), SAMPLE_CHANGELOG);
    const mod = await import(DISCORD_NOTIFY_PATH);

    let fetchCalls = 0;
    const result = await mod.sendReleaseNotification(
      { version: '0.1.18', prUrl: 'https://github.com/o/r/pull/1', projectRoot: dir },
      {
        preRunTags: new Set(['v0.1.18', 'v0.1.17']),
        fetchFn: async () => { fetchCalls += 1; return { ok: true }; },
      },
    );

    assert.equal(result.success, true, 'a refused notification is not a failure');
    assert.equal(result.notified, false);
    assert.equal(result.skipped, true);
    assert.equal(result.reason, 'version tag not created by this run');
    assert.equal(fetchCalls, 0, 'no Discord POST may be attempted for a stale tag');
  });

  test('refuses before resolving the webhook (reason is provenance, not "no webhook configured")', async () => {
    // No webhook is configured anywhere, so the only way to observe the guard
    // ordering is the returned reason: the provenance guard must fire first.
    const dir = makeTempProject();
    writeFileSync(join(dir, '.worklog', 'config.yaml'), 'projectName: Test\nprefix: TP\n');
    const mod = await import(DISCORD_NOTIFY_PATH);

    const result = await mod.sendReleaseNotification(
      { version: '0.1.18', projectRoot: dir },
      {
        preRunTags: new Set(['v0.1.18']),
        globalConfigPath: join(dir, 'no-global.yaml'),
        fetchFn: async () => { throw new Error('fetch must not be called'); },
      },
    );

    assert.equal(result.notified, false);
    assert.equal(result.reason, 'version tag not created by this run');
    assert.notEqual(result.reason, 'no webhook configured');
  });

  test('refuses when tagCreatedByThisRun is false', async () => {
    const dir = makeTempProject();
    writeWebhookConfig(join(dir, '.worklog', 'config.yaml'), WEBHOOK_PROJECT);
    const mod = await import(DISCORD_NOTIFY_PATH);

    let fetchCalls = 0;
    const result = await mod.sendReleaseNotification(
      { version: '0.2.0', projectRoot: dir },
      {
        tagCreatedByThisRun: false,
        fetchFn: async () => { fetchCalls += 1; return { ok: true }; },
      },
    );

    assert.equal(result.notified, false);
    assert.equal(result.reason, 'version tag not created by this run');
    assert.equal(fetchCalls, 0);
  });

  test('fails closed when the pre-run snapshot could not be read (null)', async () => {
    const dir = makeTempProject();
    writeWebhookConfig(join(dir, '.worklog', 'config.yaml'), WEBHOOK_PROJECT);
    const mod = await import(DISCORD_NOTIFY_PATH);

    let fetchCalls = 0;
    const result = await mod.sendReleaseNotification(
      { version: '0.2.0', projectRoot: dir },
      {
        preRunTags: null,
        fetchFn: async () => { fetchCalls += 1; return { ok: true }; },
      },
    );

    assert.equal(result.notified, false);
    assert.equal(result.reason, 'version tag not created by this run');
    assert.equal(fetchCalls, 0);
  });

  test('sends normally when the version tag is absent from the pre-run snapshot', async () => {
    const dir = makeTempProject();
    writeWebhookConfig(join(dir, '.worklog', 'config.yaml'), WEBHOOK_PROJECT);
    writeFileSync(join(dir, 'CHANGELOG.md'), SAMPLE_CHANGELOG);
    const mod = await import(DISCORD_NOTIFY_PATH);

    let fetchCalls = 0;
    const result = await mod.sendReleaseNotification(
      { version: '1.2.3', prUrl: 'https://github.com/o/r/pull/1', projectRoot: dir },
      {
        preRunTags: new Set(['v1.2.2', 'v1.2.1']),
        fetchFn: async () => { fetchCalls += 1; return { ok: true }; },
      },
    );

    assert.equal(result.notified, true);
    assert.equal(fetchCalls, 1, 'a genuinely new tag must still be announced');
  });
});
