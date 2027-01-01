#!/usr/bin/env node

import { spawn } from 'node:child_process';
import { createHash } from 'node:crypto';
import {
  chmodSync,
  existsSync,
  mkdirSync,
  mkdtempSync,
  lstatSync,
  readFileSync,
  realpathSync,
  rmSync,
  writeFileSync,
} from 'node:fs';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { pathToFileURL } from 'node:url';
import { classifyReviewFailure, safeChildFailure } from './review-contract.mjs';
import { resolveExecutable } from './resolve-executable.mjs';

const MAX_STDOUT_BYTES = 2 * 1024 * 1024;
const LOGIN_ATTEMPT_TIMEOUT_MS = 30000;
export const REVIEWER_STATE_FILE = 'reviewer-agent.json';
export const REVIEWER_STATE_VERSION = 2;
export const REVIEWER_PROVIDERS = Object.freeze(['vibe', 'qwen']);
// Every Mac owns an identity named with this prefix and its own machine name, so renewing or
// replacing one Mac's access cannot break another's. The bare prefix is the retired shared identity.
export const REVIEWER_AGENT_PREFIX = 'discord-ferry-reviewers';
const REVIEWER_AGENT_PATTERN = new RegExp(`^${REVIEWER_AGENT_PREFIX}-[a-z0-9-]+$`, 'u');
export const CREDENTIAL_VAULT = 'PortalPilot';
const REVIEWER_GRANTS = Object.freeze({
  vibe: Object.freeze({ vault: CREDENTIAL_VAULT, item: 'Mistral Vibe API Key', role: 'viewer' }),
  qwen: Object.freeze({ vault: CREDENTIAL_VAULT, item: 'QwenCloud API Key', role: 'viewer' }),
});

export function reviewerGrantDigest() {
  const grants = REVIEWER_PROVIDERS.map((provider) => ({
    provider,
    ...REVIEWER_GRANTS[provider],
  }));
  return createHash('sha256').update(JSON.stringify(grants)).digest('hex');
}

function validLocator(locator) {
  if (!locator || typeof locator !== 'object' || Array.isArray(locator)) return false;
  if (JSON.stringify(Object.keys(locator).sort()) !== JSON.stringify(['item_id', 'share_id'])) {
    return false;
  }
  const complete = typeof locator.share_id === 'string' && locator.share_id.length > 0
    && typeof locator.item_id === 'string' && locator.item_id.length > 0;
  const pending = locator.share_id === null && locator.item_id === null;
  return complete || pending;
}

export function readReviewerOwnership(home) {
  const path = join(home, '.config', 'discord-ferry', REVIEWER_STATE_FILE);
  const info = lstatSync(path);
  if (!info.isFile() || info.isSymbolicLink()) {
    throw new Error(`${REVIEWER_STATE_FILE} must be a regular file`);
  }
  if ((info.mode & 0o777) !== 0o600) {
    throw new Error(`${REVIEWER_STATE_FILE} must have mode 0600`);
  }
  let document;
  try {
    document = JSON.parse(readFileSync(path, 'utf8'));
  } catch {
    throw new Error('Reviewer ownership record is invalid');
  }
  const expectedKeys = [
    'agent_id', 'agent_name', 'grant_sha256', 'items', 'state', 'version',
  ];
  const itemKeys = Object.keys(document?.items ?? {}).sort();
  const allLocatorsValid = REVIEWER_PROVIDERS.every(
    (provider) => validLocator(document?.items?.[provider]),
  );
  const allLocatorsComplete = REVIEWER_PROVIDERS.every(
    (provider) => typeof document?.items?.[provider]?.share_id === 'string',
  );
  if (JSON.stringify(Object.keys(document ?? {}).sort()) !== JSON.stringify(expectedKeys)
      || document.version !== REVIEWER_STATE_VERSION
      || typeof document.agent_id !== 'string'
      || document.agent_id.length === 0
      || typeof document.agent_name !== 'string'
      || !REVIEWER_AGENT_PATTERN.test(document.agent_name)
      || !['provisioning', 'ready'].includes(document.state)
      || document.grant_sha256 !== reviewerGrantDigest()
      || JSON.stringify(itemKeys) !== JSON.stringify([...REVIEWER_PROVIDERS].sort())
      || !allLocatorsValid
      || (document.state === 'ready' && !allLocatorsComplete)) {
    throw new Error('Reviewer ownership record is invalid');
  }
  return document;
}

function stopProcessGroup(child, signal) {
  if (!child.pid) return;
  try {
    process.kill(-child.pid, signal);
  } catch {
    // The child may already have exited.
  }
}

export function runBoundedChild(command, args, { env, timeoutMs }) {
  return new Promise((resolve, reject) => {
    const child = spawn(command, args, {
      detached: true,
      env,
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    let stdout = '';
    let timedOut = false;
    let overflowed = false;
    let spawnError = null;
    let transientNetwork = false;
    let killTimer = null;

    child.stdout.setEncoding('utf8');
    child.stdout.on('data', (chunk) => {
      if (overflowed) return;
      stdout += chunk;
      if (Buffer.byteLength(stdout) > MAX_STDOUT_BYTES) {
        overflowed = true;
        stdout = '';
        stopProcessGroup(child, 'SIGTERM');
      }
    });
    child.stderr.setEncoding('utf8');
    child.stderr.on('data', (chunk) => {
      if (/transmission:\s+timed out|network|connection reset|temporarily unavailable/iu.test(chunk)) {
        transientNetwork = true;
      }
    });
    child.once('error', (error) => {
      spawnError = error;
    });

    const timeout = setTimeout(() => {
      timedOut = true;
      stopProcessGroup(child, 'SIGTERM');
      killTimer = setTimeout(() => stopProcessGroup(child, 'SIGKILL'), 2000);
      killTimer.unref();
    }, timeoutMs);

    child.once('close', (status, signal) => {
      clearTimeout(timeout);
      if (killTimer) clearTimeout(killTimer);
      if (spawnError) {
        reject(spawnError);
        return;
      }
      if (timedOut) {
        const error = new Error('child timed out');
        error.name = 'TimeoutError';
        error.transientNetwork = true;
        reject(error);
        return;
      }
      if (overflowed) {
        const error = new Error('child output exceeded limit');
        error.status = status ?? 1;
        reject(error);
        return;
      }
      if (status !== 0) {
        const error = new Error('child failed');
        error.status = status;
        error.signal = signal;
        error.transientNetwork = transientNetwork;
        reject(error);
        return;
      }
      resolve({ stdout });
    });
  });
}

async function loginWithTransportRetry(run, passCli, environment) {
  let lastError;
  for (let attempt = 0; attempt < 3; attempt += 1) {
    try {
      return await run(passCli, ['login'], {
        env: environment,
        timeoutMs: LOGIN_ATTEMPT_TIMEOUT_MS,
      });
    } catch (error) {
      lastError = error;
      if (!error.transientNetwork) throw error;
    }
  }
  throw lastError;
}

function stageFailure(stage, error, label = `pass-cli ${stage}`) {
  const wrapped = new Error(safeChildFailure(label, error));
  wrapped.stage = stage;
  wrapped.classification = classifyReviewFailure(error);
  return wrapped;
}

export async function readProtonField({
  tokenFile,
  vaultName,
  itemTitle,
  shareId,
  itemId,
  field,
  reason,
  home,
  run = runBoundedChild,
  resolve = resolveExecutable,
}) {
  if (![tokenFile, field, reason, home].every(Boolean)) {
    throw new Error('Proton field access requires token, field, reason, and home');
  }
  const usesNames = Boolean(vaultName) && Boolean(itemTitle) && !shareId && !itemId;
  const usesIds = Boolean(shareId) && Boolean(itemId) && !vaultName && !itemTitle;
  if (!usesNames && !usesIds) {
    throw new Error('Proton field access requires one complete item locator');
  }
  // Resolve the client before the token file is read or any session exists, so a missing or
  // substituted program is refused while no credential is in play.
  let passCli;
  try {
    passCli = resolve('pass-cli');
  } catch (error) {
    throw stageFailure('executable', error, 'pass-cli');
  }
  const tokenPath = join(home, '.config', 'discord-ferry', tokenFile);
  const tokenStat = lstatSync(tokenPath);
  if (!tokenStat.isFile() || tokenStat.isSymbolicLink()) {
    throw new Error(`${tokenFile} must be a regular file`);
  }
  const tokenMode = tokenStat.mode & 0o777;
  if (tokenMode !== 0o600) throw new Error(`${tokenFile} must have mode 0600`);
  const token = readFileSync(tokenPath, 'utf8').trim();
  if (!/^pst_[^\s]{32,}$/u.test(token)) throw new Error(`${tokenFile} is invalid`);
  const sessionDirectory = mkdtempSync(join(tmpdir(), 'ferry-pass-session-'));
  const environment = {
    PATH: process.env.PATH ?? '',
    PROTON_PASS_SESSION_DIR: sessionDirectory,
    PROTON_PASS_PERSONAL_ACCESS_TOKEN: token,
  };
  try {
    try {
      await loginWithTransportRetry(run, passCli, environment);
    } catch (error) {
      throw stageFailure('login', error);
    }
    let value;
    try {
      const locator = usesIds
        ? ['--share-id', shareId, '--item-id', itemId]
        : ['--vault-name', vaultName, '--item-title', itemTitle];
      value = await run(passCli, ['item', 'view', ...locator, '--field', field], {
        env: { ...environment, PROTON_PASS_AGENT_REASON: reason },
        timeoutMs: 30000,
      });
    } catch (error) {
      throw stageFailure('field-read', error);
    }
    if (!value.stdout.trim()) {
      const error = new Error('Proton returned an empty field');
      error.stage = 'field-read';
      throw error;
    }
    return value.stdout.trim();
  } finally {
    rmSync(sessionDirectory, { recursive: true, force: true });
  }
}

export function readReviewerField(options) {
  if (!REVIEWER_PROVIDERS.includes(options.provider)) {
    throw new Error('Reviewer provider is invalid');
  }
  const ownership = readReviewerOwnership(options.home);
  if (ownership.state !== 'ready') throw new Error('Reviewer credential is not ready');
  const locator = ownership.items[options.provider];
  return readProtonField({
    tokenFile: 'reviewer-agent.pat',
    shareId: locator.share_id,
    itemId: locator.item_id,
    field: options.field ?? 'API Key',
    reason: options.reason,
    home: options.home,
    run: options.run,
    resolve: options.resolve,
  });
}

async function selfTest(basePath) {
  const parent = basePath ?? tmpdir();
  mkdirSync(parent, { recursive: true });
  const root = mkdtempSync(join(parent, 'proton-credential-self-test-'));
  const home = join(root, 'home');
  const tokenDirectory = join(home, '.config', 'discord-ferry');
  const fakePassCli = join(root, 'pass-cli');
  const tokenPath = join(tokenDirectory, 'reviewer-agent.pat');
  const observedSessions = [];
  const observedEnvironments = [];
  try {
    mkdirSync(tokenDirectory, { recursive: true });
    writeFileSync(tokenPath, `pst_${'t'.repeat(40)}\n`, { mode: 0o600 });
    writeFileSync(join(tokenDirectory, REVIEWER_STATE_FILE), `${JSON.stringify({
      version: REVIEWER_STATE_VERSION,
      agent_id: 'self-test-reviewer',
      agent_name: `${REVIEWER_AGENT_PREFIX}-self-test`,
      state: 'ready',
      grant_sha256: reviewerGrantDigest(),
      items: {
        vibe: { share_id: 'self-test-vibe-share', item_id: 'self-test-vibe-item' },
        qwen: { share_id: 'self-test-qwen-share', item_id: 'self-test-qwen-item' },
      },
    })}\n`, { mode: 0o600 });
    writeFileSync(fakePassCli, `#!/bin/sh
if [ -z "$PROTON_PASS_SESSION_DIR" ] || [ ! -d "$PROTON_PASS_SESSION_DIR" ]; then exit 71; fi
if [ -z "$PROTON_PASS_PERSONAL_ACCESS_TOKEN" ]; then exit 72; fi
if [ "$1" = "login" ]; then exit 0; fi
if [ "$1 $2" = "item view" ] && [ "$PROTON_PASS_AGENT_REASON" = "Review Ferry code" ]; then
  printf 'FIXTURE_FIELD_VALUE\\n'
  exit 0
fi
exit 73
`, { mode: 0o700 });

    const run = (command, args, options) => {
      if (command !== fakePassCli) throw new Error('unexpected command');
      observedSessions.push(options.env.PROTON_PASS_SESSION_DIR);
      observedEnvironments.push(Object.keys(options.env).sort());
      return runBoundedChild(fakePassCli, args, options);
    };
    const value = await readReviewerField({
      provider: 'vibe',
      reason: 'Review Ferry code',
      home,
      run,
      resolve: (name) => {
        if (name !== 'pass-cli') throw new Error('unexpected client');
        return fakePassCli;
      },
    });
    if (value !== 'FIXTURE_FIELD_VALUE') throw new Error('field value changed in transit');
    if (observedSessions.length !== 2 || observedSessions[0] !== observedSessions[1]) {
      throw new Error('commands did not share one isolated session');
    }
    if (existsSync(observedSessions[0])) throw new Error('isolated session was not removed');
    const loginKeys = ['PATH', 'PROTON_PASS_PERSONAL_ACCESS_TOKEN', 'PROTON_PASS_SESSION_DIR'];
    const fieldKeys = [...loginKeys, 'PROTON_PASS_AGENT_REASON'].sort();
    if (JSON.stringify(observedEnvironments[0]) !== JSON.stringify(loginKeys.sort())) {
      throw new Error('login environment was not bounded');
    }
    if (JSON.stringify(observedEnvironments[1]) !== JSON.stringify(fieldKeys)) {
      throw new Error('field environment was not bounded');
    }

    chmodSync(tokenPath, 0o644);
    let rejectedMode = false;
    try {
      await readReviewerField({
        provider: 'vibe',
        reason: 'Review Ferry code',
        home,
        run,
        resolve: () => fakePassCli,
      });
    } catch (error) {
      rejectedMode = error.message === 'reviewer-agent.pat must have mode 0600';
    }
    if (!rejectedMode) throw new Error('mode-0644 token fixture was accepted');
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
  process.stderr.write('proton-credential self-test: all checks passed\n');
}

let invokedAsMain = false;
if (process.argv[1]) {
  try {
    invokedAsMain = import.meta.url === pathToFileURL(realpathSync(process.argv[1])).href;
  } catch {
    // An invalid entrypoint cannot be the current module.
  }
}

if (invokedAsMain) {
  const args = process.argv.slice(2);
  if (args[0] !== '--self-test' || args.length > 2) {
    process.stderr.write('proton-credential: expected --self-test [temporary-parent]\n');
    process.exitCode = 2;
  } else {
    selfTest(args[1]).catch((error) => {
      process.stderr.write(`proton-credential self-test failed: ${error.message}\n`);
      process.exitCode = 1;
    });
  }
}
