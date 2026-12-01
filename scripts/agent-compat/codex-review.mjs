#!/usr/bin/env node
// Discord Ferry Codex reviewer.
// The CLI runs `codex exec` in a read-only sandbox and returns Ferry's bare findings JSON,
// for design critique and direct second opinions.
// `runCodexReview` is the fixed `codex` slot of the review ensemble (ADR-027). It returns a
// review record whose model comes from Codex's own session file.
//
// Usage:
//   git diff origin/main | node codex-review.mjs --focus "API: rate limits" --title "chunk 2"
//   node codex-review.mjs --self-test

import { execFileSync } from 'node:child_process';
import {
  existsSync,
  mkdirSync,
  mkdtempSync,
  readdirSync,
  readFileSync,
  realpathSync,
  rmSync,
  writeFileSync,
} from 'node:fs';
import { homedir, tmpdir } from 'node:os';
import { join } from 'node:path';
import { pathToFileURL } from 'node:url';
import {
  FINDINGS_SCHEMA,
  buildReviewPrompt,
  makeReviewRecord,
  parseJsonText,
  safeChildFailure,
  capFindings,
  validateFindings,
} from './review-contract.mjs';
import { runClaudeChild } from './claude-review.mjs';
import { resolveExecutable } from './resolve-executable.mjs';

export const CODEX_MODEL = 'gpt-5.6-sol';
export const CODEX_EFFORT = 'high';
export const CODEX_TIMEOUT_MS = 600000;
const DEFAULT_MODEL = CODEX_MODEL;
const DEFAULT_EFFORT = CODEX_EFFORT;
const THREAD_ID = /^[A-Za-z0-9-]{8,80}$/u;

export function defaultSessionsRoot(env = process.env) {
  return join(env.CODEX_HOME || join(homedir(), '.codex'), 'sessions');
}

// `codex exec --json` does not name the model. It does name the thread, and the thread names
// the session file that records the model.
export function parseThreadId(stdout) {
  for (const line of String(stdout).split('\n')) {
    if (!line.includes('thread.started')) continue;
    try {
      const event = JSON.parse(line);
      if (event?.type === 'thread.started' && THREAD_ID.test(event.thread_id ?? '')) {
        return event.thread_id;
      }
    } catch {
      // A line that is not JSON cannot name the thread.
    }
  }
  return null;
}

// Sessions live at <root>/YYYY/MM/DD/rollout-<timestamp>-<thread id>.jsonl. Newest first.
export function findSessionFile(sessionsRoot, threadId) {
  const suffix = `-${threadId}.jsonl`;
  const walk = (directory, depth) => {
    let entries;
    try {
      entries = readdirSync(directory, { withFileTypes: true });
    } catch {
      return null;
    }
    entries.sort((left, right) => (left.name < right.name ? 1 : -1));
    for (const entry of entries) {
      const full = join(directory, entry.name);
      if (entry.isDirectory() && depth < 3) {
        const found = walk(full, depth + 1);
        if (found) return found;
      } else if (entry.isFile() && entry.name.startsWith('rollout-')
          && entry.name.endsWith(suffix)) {
        return full;
      }
    }
    return null;
  };
  return walk(sessionsRoot, 0);
}

// The model and sandbox come from the last turn_context event of the session file.
export function readSessionEvidence(sessionFile) {
  let last = null;
  for (const line of readFileSync(sessionFile, 'utf8').split('\n')) {
    if (!line.includes('"turn_context"')) continue;
    try {
      const event = JSON.parse(line);
      if (event?.type === 'turn_context' && event.payload) last = event.payload;
    } catch {
      // A truncated line is skipped.
    }
  }
  if (!last || typeof last.model !== 'string' || !last.model) return null;
  return { model: last.model, sandbox: last.sandbox_policy?.type ?? null };
}

function codexFailure(error, { stage, durationMs }) {
  const timedOut = error?.name === 'TimeoutError' || error?.claudeClass === 'timeout'
    || error?.code === 'ETIMEDOUT';
  let message;
  let code = null;
  let classification;
  if (error?.code === 'ENOENT') {
    message = 'Codex client prerequisite missing';
    code = 'ENOENT';
    classification = 'child-exit';
  } else if (timedOut) {
    message = 'Codex child timed out';
    code = 'ETIMEDOUT';
    classification = 'timeout';
  } else if (error?.code === 'WRONG_MODEL') {
    message = 'Codex response did not name the expected model';
    code = 'WRONG_MODEL';
    classification = 'wrong-model';
  } else if (error?.code === 'INVALID_SCHEMA' || stage === 'codex-response') {
    message = 'Codex response was invalid';
    code = 'INVALID_SCHEMA';
    classification = 'schema';
  } else {
    message = 'Codex child failed';
    classification = 'child-exit';
  }
  const wrapped = new Error(message);
  wrapped.stage = error?.code === 'ENOENT' ? 'codex-client' : stage;
  wrapped.durationMs = durationMs;
  wrapped.classification = classification;
  if (code) wrapped.code = code;
  return wrapped;
}

function responseError(code) {
  const error = new Error('codex response check failed');
  error.code = code;
  return error;
}

export async function runCodexReview({
  prompt,
  slot = 'codex',
  resolve = () => resolveExecutable('codex'),
  run = runClaudeChild,
  sessionsRoot = defaultSessionsRoot(),
  clock = Date,
  timeoutMs = CODEX_TIMEOUT_MS,
}) {
  const started = clock.now();
  const elapsed = () => clock.now() - started;
  let stage = 'codex-client';
  let temporaryDirectory = null;
  try {
    const command = resolve();
    temporaryDirectory = mkdtempSync(join(tmpdir(), 'ferry-codex-slot-'));
    const schemaFile = join(temporaryDirectory, 'schema.json');
    const lastMessageFile = join(temporaryDirectory, 'last-message.json');
    writeFileSync(schemaFile, JSON.stringify(FINDINGS_SCHEMA));
    stage = 'codex-child';
    // The prompt arrives on stdin, so the child starts in the empty temporary directory and
    // not in the repo checkout (#994). Not --ephemeral: the session file is the model evidence.
    const response = await run(command, [
      'exec',
      '--json',
      '-m', CODEX_MODEL,
      '-c', `model_reasoning_effort="${CODEX_EFFORT}"`,
      '-s', 'read-only',
      '--skip-git-repo-check',
      '--color', 'never',
      '--output-schema', schemaFile,
      '-o', lastMessageFile,
      '-',
    ], { input: prompt, timeoutMs, cwd: temporaryDirectory });
    stage = 'codex-response';
    const threadId = parseThreadId(response?.stdout ?? '');
    if (!threadId) throw responseError('WRONG_MODEL');
    const sessionFile = findSessionFile(sessionsRoot, threadId);
    if (!sessionFile) throw responseError('WRONG_MODEL');
    const evidence = readSessionEvidence(sessionFile);
    if (!evidence || evidence.model !== CODEX_MODEL) throw responseError('WRONG_MODEL');
    if (evidence.sandbox !== 'read-only') throw responseError('INVALID_SCHEMA');
    if (!existsSync(lastMessageFile)) throw responseError('INVALID_SCHEMA');
    const result = capFindings(parseJsonText(readFileSync(lastMessageFile, 'utf8').trim(), 'codex'));
    if (!validateFindings(result)) throw responseError('INVALID_SCHEMA');
    return makeReviewRecord({
      adapter: 'codex',
      slot,
      requestedModel: CODEX_MODEL,
      resolvedModel: evidence.model,
      sessionId: threadId,
      durationMs: elapsed(),
      status: 'valid',
      result,
    });
  } catch (error) {
    throw codexFailure(error, { stage, durationMs: elapsed() });
  } finally {
    if (temporaryDirectory) rmSync(temporaryDirectory, { recursive: true, force: true });
  }
}

function parseArgs(argv) {
  const args = {
    mode: 'whole-branch',
    focus: '',
    title: '',
    model: DEFAULT_MODEL,
    effort: DEFAULT_EFFORT,
    selfTest: false,
  };
  for (let index = 0; index < argv.length; index += 1) {
    const argument = argv[index];
    switch (argument) {
      case '--self-test':
        args.selfTest = true;
        break;
      case '--mode':
        args.mode = argv[++index] ?? args.mode;
        break;
      case '--focus':
        args.focus = argv[++index] ?? '';
        break;
      case '--title':
        args.title = argv[++index] ?? '';
        break;
      case '--model':
        args.model = argv[++index] ?? DEFAULT_MODEL;
        break;
      case '--effort':
        args.effort = argv[++index] ?? DEFAULT_EFFORT;
        break;
      default:
        process.stderr.write(`codex-review: unknown argument "${argument}"\n`);
        process.exit(2);
    }
  }
  return args;
}

function reviewPrompt(args) {
  return buildReviewPrompt({
    mode: args.mode,
    title: args.title,
    focus: args.focus,
    payloadLabel: args.mode === 'design' ? 'design document' : 'changed code',
  });
}

function runCodex(args, payload) {
  // Resolve once, to an absolute path, before any temporary file exists or any process starts.
  const codex = resolveExecutable('codex');
  const temporaryDirectory = mkdtempSync(join(tmpdir(), 'ferry-codex-review-'));
  const schemaFile = join(temporaryDirectory, 'schema.json');
  const lastMessageFile = join(temporaryDirectory, 'last-message.json');
  try {
    writeFileSync(schemaFile, JSON.stringify(FINDINGS_SCHEMA));
    const cliArgs = [
      'exec',
      '-m', args.model,
      '-c', `model_reasoning_effort="${args.effort}"`,
      '-s', 'read-only',
      '--skip-git-repo-check',
      '--color', 'never',
      '--output-schema', schemaFile,
      '-o', lastMessageFile,
      reviewPrompt(args),
    ];
    // Read only the output file. Child diagnostics and reasoning never reach this process's output.
    // Runs from the caller's directory on purpose: design critique and the Bounded ship review
    // read the files the payload names (ADR-048). The ensemble slot runs in the empty directory.
    execFileSync(codex, cliArgs, {
      input: payload,
      encoding: 'utf8',
      timeout: 600000,
      stdio: ['pipe', 'ignore', 'ignore'],
    });
    const raw = readFileSync(lastMessageFile, 'utf8').trim();
    const parsed = capFindings(parseJsonText(raw, 'codex'));
    if (!validateFindings(parsed)) {
      throw new Error('codex response did not match the findings schema');
    }
    return parsed;
  } finally {
    rmSync(temporaryDirectory, { recursive: true, force: true });
  }
}

async function slotSelfTest(record) {
  const root = mkdtempSync(join(tmpdir(), 'ferry-codex-selftest-'));
  const clean = { findings: [], summary: 'clean', confidence: 'high' };
  const threadId = '019e0000-aaaa-bbbb-cccc-000000000001';
  const sessionDirectory = join(root, '2026', '11', '30');
  mkdirSync(sessionDirectory, { recursive: true });
  const writeSession = (model, sandbox = 'read-only') => writeFileSync(
    join(sessionDirectory, `rollout-2026-11-30T10-00-00-${threadId}.jsonl`),
    `${JSON.stringify({
      type: 'turn_context',
      payload: { model, sandbox_policy: { type: sandbox } },
    })}\n`,
  );
  const stdout = `${JSON.stringify({ type: 'thread.started', thread_id: threadId })}\n`;
  const fake = (reply = JSON.stringify(clean), out = stdout) => async (command, args) => {
    writeFileSync(args[args.indexOf('-o') + 1], reply);
    return { stdout: out };
  };
  const attempt = async (run, extra = {}) => {
    try {
      return await runCodexReview({
        prompt: 'fixture',
        resolve: () => '/fixture/codex',
        sessionsRoot: root,
        run,
        ...extra,
      });
    } catch (error) {
      return error;
    }
  };
  try {
    writeSession(CODEX_MODEL);
    const good = await attempt(fake());
    record('slot accepts the exact model from the session file',
      good.resolved_model === CODEX_MODEL && good.session_id === threadId
        && good.adapter === 'codex' && good.slot === 'codex');
    writeSession('gpt-5.5');
    const wrong = await attempt(fake());
    record('slot rejects a different model', wrong.code === 'WRONG_MODEL');
    writeSession(CODEX_MODEL, 'workspace-write');
    const unsafe = await attempt(fake());
    record('slot rejects a sandbox that is not read-only', unsafe.stage === 'codex-response');
    writeSession(CODEX_MODEL);
    const noThread = await attempt(fake(JSON.stringify(clean), '{"type":"turn.started"}\n'));
    record('slot rejects output with no thread id', noThread.code === 'WRONG_MODEL');
    const missing = await attempt(fake(), { sessionsRoot: join(root, 'absent') });
    record('slot rejects a missing session file', missing.code === 'WRONG_MODEL');
    const timeout = await attempt(async () => {
      const error = new Error('CANARY timeout detail');
      error.name = 'TimeoutError';
      throw error;
    });
    record('slot timeout is canary-safe',
      timeout.code === 'ETIMEDOUT' && timeout.stage === 'codex-child'
        && !timeout.message.includes('CANARY'));
    const child = await attempt(async () => {
      const error = new Error('CANARY child detail');
      error.status = 3;
      throw error;
    });
    record('slot child failure is canary-safe',
      child.stage === 'codex-child' && !child.message.includes('CANARY'));
    const absent = await attempt(fake(), {
      resolve: () => { throw Object.assign(new Error('CANARY'), { code: 'ENOENT' }); },
    });
    record('slot missing binary is classified',
      absent.code === 'ENOENT' && absent.stage === 'codex-client');
    const invalid = await attempt(fake('{"findings":"CANARY"}'));
    record('slot invalid findings are canary-safe',
      invalid.code === 'INVALID_SCHEMA' && !invalid.message.includes('CANARY'));
  } finally {
    rmSync(root, { recursive: true, force: true });
  }
}

async function selfTest() {
  const checks = [];
  const record = (name, ok) => checks.push({ name, ok });

  const args = parseArgs([
    '--focus', 'Security: token handling',
    '--title', 'chunk 1',
    '--mode', 'chunk',
  ]);
  record('parseArgs focus', args.focus === 'Security: token handling');
  record('parseArgs title', args.title === 'chunk 1');
  record('parseArgs mode', args.mode === 'chunk');
  record('parseArgs model default', args.model === DEFAULT_MODEL);
  record('parseArgs effort default', args.effort === DEFAULT_EFFORT);

  const instruction = reviewPrompt(args);
  record('instruction has project context', instruction.includes('core/engine.py never imports'));
  record('instruction has focus', instruction.includes('Security: token handling'));
  record('instruction has title', instruction.includes('chunk 1'));
  record('instruction names chunk mode', instruction.includes('chunk review'));

  const designArgs = parseArgs([
    '--mode', 'design',
    '--focus', 'Task atomicity',
    '--title', 'a design doc',
  ]);
  record('parseArgs design mode', designArgs.mode === 'design');
  const designInstruction = reviewPrompt(designArgs);
  record('design instruction names design mode', designInstruction.includes('design review'));
  record(
    'design instruction carries design directives',
    designInstruction.includes('design or plan document'),
  );
  record(
    'design instruction names the payload',
    designInstruction.includes('design document follows on stdin'),
  );

  record(
    'schema is unwrapped',
    FINDINGS_SCHEMA.type === 'object' && !('json_schema' in FINDINGS_SCHEMA),
  );
  record(
    'schema requires verification',
    FINDINGS_SCHEMA.properties.findings.items.required.includes('verification'),
  );
  const goodResult = {
    summary: 'summary',
    confidence: 'high',
    findings: [{
      severity: 'minor',
      category: 'correctness',
      file: 'x.py',
      line: null,
      description: 'description',
      suggestion: 'suggestion',
      verification: {
        command: 'git status --short',
        confirms_if: {
          exit_code: 0,
          stdout_contains: 'present',
          stdout_excludes: null,
        },
        refutes_if: {
          exit_code: 0,
          stdout_contains: null,
          stdout_excludes: 'present',
        },
      },
    }],
  };
  record('validateFindings accepts a result', validateFindings(goodResult));
  record(
    'validateFindings accepts empty findings',
    validateFindings({ summary: 'summary', confidence: 'high', findings: [] }),
  );
  record(
    'validateFindings rejects an invalid severity',
    !validateFindings({
      ...goodResult,
      findings: [{ ...goodResult.findings[0], severity: 'urgent' }],
    }),
  );
  record(
    'safeChildFailure names missing binary',
    safeChildFailure('codex', { code: 'ENOENT' }) === 'codex executable not found',
  );
  record(
    'safeChildFailure hides child streams',
    !safeChildFailure('codex', {
      status: 23,
      stderr: 'SENSITIVE',
      stdout: 'SENSITIVE',
      message: 'SENSITIVE',
    }).includes('SENSITIVE'),
  );

  await slotSelfTest(record);

  const failed = checks.filter((check) => !check.ok);
  for (const check of checks) {
    process.stderr.write(`  ${check.ok ? 'ok  ' : 'FAIL'} ${check.name}\n`);
  }
  if (failed.length) {
    process.stderr.write(`codex-review self-test: ${failed.length} failure(s)\n`);
    process.exit(1);
  }
  process.stderr.write('codex-review self-test: all checks passed\n');
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  if (args.selfTest) return selfTest();

  const payload = readFileSync(0, 'utf8');
  if (!payload.trim()) {
    process.stdout.write(JSON.stringify({
      findings: [],
      summary: 'empty diff',
      confidence: 'high',
    }));
    return;
  }

  try {
    process.stdout.write(JSON.stringify(runCodex(args, payload)));
  } catch (error) {
    process.stderr.write(`codex-review: ${safeChildFailure('codex', error)}\n`);
    process.exit(1);
  }
}

let invokedAsMain = false;
if (process.argv[1]) {
  try {
    invokedAsMain = import.meta.url === pathToFileURL(realpathSync(process.argv[1])).href;
  } catch {
    // An invalid entrypoint cannot be the current module.
  }
}
if (invokedAsMain) await main();
