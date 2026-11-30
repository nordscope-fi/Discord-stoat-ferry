#!/usr/bin/env node

import {
  closeSync,
  existsSync,
  mkdirSync,
  openSync,
  readFileSync,
  realpathSync,
  renameSync,
  unlinkSync,
  writeFileSync,
} from 'node:fs';
import { dirname, isAbsolute, relative, resolve } from 'node:path';
import { pathToFileURL } from 'node:url';
import {
  buildReviewPrompt,
  classifyReviewFailure,
  makeReviewFailureRecord,
  makeReviewRecord,
  reviewInputDigest,
  reviewRecordDigest,
  validateFindings,
} from './review-contract.mjs';
import { runClaudeReview } from './claude-review.mjs';
import { runQwenReview } from './qwen-review.mjs';
import { runCodexReview } from './codex-review.mjs';

const PROVIDERS = [
  {
    slot: 'codex',
    adapter: 'codex',
    requestedModel: 'gpt-5.6-sol',
    call: 'codex',
  },
  {
    slot: 'qwen',
    adapter: 'qwen-api',
    requestedModel: 'qwen4-max',
    call: 'qwen',
  },
];

const REVIEW_HOSTS = ['claude', 'codex', 'qwen'];
const ENSEMBLE_POLICY = 'ferry-two-provider-advisory-v3';
// When Codex built the work, Sonnet takes the first slot so Codex never reviews Codex.
const CODEX_HOST_FIRST_PROVIDER = Object.freeze({
  slot: 'claude',
  adapter: 'claude',
  requestedModel: 'sonnet',
  resolvedModel: 'claude-sonnet-5',
  call: 'sonnet',
});

export function ensembleProviders(host = 'claude') {
  if (!REVIEW_HOSTS.includes(host)) throw new Error('host must be claude, codex or qwen');
  return host === 'codex' ? [CODEX_HOST_FIRST_PROVIDER, PROVIDERS[1]] : PROVIDERS;
}

const PLAN_PROVIDERS = Object.freeze({
  qwen: {
    slot: 'plan-qwen',
    adapter: 'qwen-api',
    requestedModel: 'qwen4-max',
    call: 'qwen',
  },
  sonnet: {
    slot: 'plan-sonnet',
    adapter: 'claude',
    requestedModel: 'sonnet',
    resolvedModel: 'claude-sonnet-5',
    call: 'sonnet',
  },
});
const PLAN_REVIEW_BUDGET = 2;
const PLAN_LEDGER_POLICY = 'ferry-plan-review-budget-v2';
const INPUT_DIGEST = /^[a-f0-9]{64}$/u;

function pathStaysInside(root, target) {
  const offset = relative(root, target);
  return offset === '' || (!offset.startsWith('..') && !isAbsolute(offset));
}

function checkedPlanId(planId) {
  if (typeof planId !== 'string' || !planId.trim() || /[\r\n]/u.test(planId)) {
    throw new Error('plan review requires a plan identity');
  }
  const portable = planId.replaceAll('\\', '/');
  if (portable.startsWith('/') || /^[A-Za-z]:/u.test(portable) ||
      portable.split('/').includes('..')) {
    throw new Error('plan identity must stay within the checkout');
  }
  return portable;
}

function checkedLedgerPath(root, ledgerPath) {
  if (typeof ledgerPath !== 'string' || !ledgerPath.trim()) {
    throw new Error('plan review requires a ledger path');
  }
  const checkout = realpathSync(root);
  const target = resolve(checkout, ledgerPath);
  if (!pathStaysInside(checkout, target)) {
    throw new Error('plan review ledger must stay within the checkout');
  }
  let existing = existsSync(target) ? target : dirname(target);
  while (!existsSync(existing)) existing = dirname(existing);
  if (!pathStaysInside(checkout, realpathSync(existing))) {
    throw new Error('plan review ledger must stay within the checkout');
  }
  return target;
}

function parsePlanLedger(source) {
  let ledger;
  try {
    ledger = JSON.parse(source);
  } catch {
    throw new Error('invalid plan review ledger');
  }
  const attempts = ledger?.attempts;
  const valid = ledger?.policy === PLAN_LEDGER_POLICY
    && typeof ledger.plan_id === 'string'
    && ['qwen', 'sonnet'].includes(ledger.selected_provider)
    && Array.isArray(attempts)
    && attempts.length <= PLAN_REVIEW_BUDGET
    && attempts.every((attempt, index) =>
      attempt?.round === index + 1
        && INPUT_DIGEST.test(attempt.input_sha256 ?? '')
        && ['started', 'valid', 'failed', 'timed_out'].includes(attempt.status)
        && (attempt.status === 'started' || INPUT_DIGEST.test(attempt.record_sha256 ?? '')));
  if (!valid) throw new Error('invalid plan review ledger');
  return ledger;
}

function writePlanLedger(ledgerPath, ledger) {
  const temporary = `${ledgerPath}.${process.pid}.tmp`;
  try {
    writeFileSync(temporary, `${JSON.stringify(ledger)}\n`, { flag: 'wx', mode: 0o600 });
    renameSync(temporary, ledgerPath);
  } finally {
    if (existsSync(temporary)) unlinkSync(temporary);
  }
}

function withPlanLedgerLock(ledgerPath, action) {
  mkdirSync(dirname(ledgerPath), { recursive: true });
  const lockPath = `${ledgerPath}.lock`;
  let descriptor;
  try {
    descriptor = openSync(lockPath, 'wx', 0o600);
  } catch (error) {
    if (error?.code === 'EEXIST') throw new Error('plan review ledger is busy');
    throw error;
  }
  try {
    return action();
  } finally {
    closeSync(descriptor);
    unlinkSync(lockPath);
  }
}

export function claimPlanReviewAttempt({
  inputSha256,
  selectedProvider,
  planId,
  ledgerPath,
  root = process.cwd(),
}) {
  if (!INPUT_DIGEST.test(inputSha256 ?? '')) {
    throw new Error('plan review requires an input digest');
  }
  if (!PLAN_PROVIDERS[selectedProvider]) throw new Error('plan provider must be qwen or sonnet');
  const checkedId = checkedPlanId(planId);
  const checkedPath = checkedLedgerPath(root, ledgerPath);
  return withPlanLedgerLock(checkedPath, () => {
    const ledger = existsSync(checkedPath)
      ? parsePlanLedger(readFileSync(checkedPath, 'utf8'))
      : {
          policy: PLAN_LEDGER_POLICY,
          plan_id: checkedId,
          selected_provider: selectedProvider,
          attempts: [],
        };
    if (ledger.plan_id !== checkedId) throw new Error('plan review ledger belongs to another plan');
    if (ledger.selected_provider !== selectedProvider) {
      throw new Error(`plan review provider is locked to ${ledger.selected_provider}`);
    }
    if (ledger.attempts.length >= PLAN_REVIEW_BUDGET) {
      throw new Error('plan review budget exhausted');
    }
    const round = ledger.attempts.length + 1;
    ledger.attempts.push({ round, input_sha256: inputSha256, status: 'started' });
    writePlanLedger(checkedPath, ledger);
    return { round, ledger_path: checkedPath };
  });
}

function completePlanReviewAttempt({ ledgerPath, root, round, inputSha256, record }) {
  const checkedPath = checkedLedgerPath(root, ledgerPath);
  withPlanLedgerLock(checkedPath, () => {
    const ledger = parsePlanLedger(readFileSync(checkedPath, 'utf8'));
    const attempt = ledger.attempts.find((candidate) => candidate.round === round);
    if (attempt?.round !== round || attempt.input_sha256 !== inputSha256 ||
        attempt.status !== 'started') {
      throw new Error('plan review ledger attempt mismatch');
    }
    Object.assign(attempt, {
      status: record.status,
      slot: record.slot,
      requested_model: record.requested_model,
      resolved_model: record.resolved_model,
      session_id: record.session_id,
      failure_class: record.failure_class ?? null,
      failure_reason: record.failure_reason ?? null,
      record_sha256: reviewRecordDigest(record),
    });
    writePlanLedger(checkedPath, ledger);
  });
}

function validProviderRecord(record, provider) {
  const resolvedModel = provider.resolvedModel ?? provider.requestedModel;
  return record?.status === 'valid'
    && record.slot === provider.slot
    && record.requested_model === provider.requestedModel
    && record.resolved_model === resolvedModel
    && record.substitution_for === null
    && validateFindings({
      findings: record.findings,
      summary: record.summary,
      confidence: record.confidence,
    });
}

async function attemptProvider(provider, request, adapters) {
  try {
    const result = await adapters[provider.call]({
      ...request,
      slot: provider.slot,
      ...(provider.call === 'sonnet' ? { record: true } : {}),
    });
    return validProviderRecord(result, provider)
      ? result
      : failedProviderRecord(provider, fulfilledFailure(result, provider));
  } catch (error) {
    return failedProviderRecord(provider, error);
  }
}

function fulfilledFailure(record, provider) {
  const resolvedModel = provider.resolvedModel ?? provider.requestedModel;
  if (record?.resolved_model && record.resolved_model !== resolvedModel) {
    return { code: 'WRONG_MODEL' };
  }
  if (record?.status === 'timed_out') return { code: 'ETIMEDOUT' };
  if (record?.failure_class) return { classification: record.failure_class };
  return { code: 'INVALID_SCHEMA' };
}

function failedProviderRecord(provider, error) {
  const failureClass = classifyReviewFailure(error);
  return makeReviewFailureRecord({
    adapter: provider.adapter,
    slot: provider.slot,
    requestedModel: provider.requestedModel,
    provider: provider.call,
    failureClass,
    failureStage: error?.stage,
    durationMs: error?.durationMs,
    httpStatus: error?.httpStatus,
    failureReason: error?.failureReason,
    timeoutPhase: error?.deadline,
  });
}

export async function runEnsemble(request, adapters, { host = 'claude' } = {}) {
  const providers = ensembleProviders(host);
  const outcomes = await Promise.allSettled(providers.map((provider) =>
    adapters[provider.call]({
      ...request,
      slot: provider.slot,
      ...(provider.call === 'sonnet' ? { record: true } : {}),
    })));
  const slots = {};
  for (let index = 0; index < providers.length; index += 1) {
    const provider = providers[index];
    const outcome = outcomes[index];
    if (outcome.status === 'fulfilled'
        && validProviderRecord(outcome.value, provider)) {
      slots[provider.slot] = outcome.value;
      continue;
    }
    const error = outcome.status === 'rejected'
      ? outcome.reason
      : fulfilledFailure(outcome.value, provider);
    slots[provider.slot] = failedProviderRecord(provider, error);
  }
  const validSlots = providers.filter((provider) =>
    slots[provider.slot].status === 'valid').length;
  return {
    policy: ENSEMBLE_POLICY,
    host,
    valid_slots: validSlots,
    automatic_sonnet_calls: 0,
    availability_blocks: false,
    slots,
  };
}

export async function runPlanReview({
  request,
  adapters,
  inputSha256,
  selectedProvider = 'qwen',
}) {
  if (!/^[a-f0-9]{64}$/u.test(inputSha256 ?? '')) {
    throw new Error('plan review requires an input digest');
  }
  const provider = PLAN_PROVIDERS[selectedProvider];
  if (!provider) throw new Error('plan provider must be qwen or sonnet');
  const record = await attemptProvider(provider, request, adapters);
  return {
    policy: 'ferry-selected-plan-v3',
    selected_provider: selectedProvider,
    attempts: [record],
    accepted: record.status === 'valid' ? record : null,
    input_sha256: inputSha256,
    automatic_sonnet_calls: 0,
    owner_selected_sonnet_calls: selectedProvider === 'sonnet' ? 1 : 0,
  };
}

export async function runBudgetedPlanReview({
  request,
  adapters,
  inputSha256,
  selectedProvider = 'qwen',
  planId,
  ledgerPath,
  root = process.cwd(),
}) {
  const claim = claimPlanReviewAttempt({
    inputSha256,
    selectedProvider,
    planId,
    ledgerPath,
    root,
  });
  const route = await runPlanReview({ request, adapters, inputSha256, selectedProvider });
  completePlanReviewAttempt({
    ledgerPath,
    root,
    round: claim.round,
    inputSha256,
    record: route.attempts[0],
  });
  return {
    ...route,
    policy: 'ferry-bounded-plan-v4',
    plan_id: checkedPlanId(planId),
    review_round: claim.round,
    review_budget: PLAN_REVIEW_BUDGET,
    budget_remaining: PLAN_REVIEW_BUDGET - claim.round,
  };
}

export function parseArgs(argv) {
  const args = {
    selfTest: false,
    plan: false,
    planProvider: 'qwen',
    planId: '',
    planLedger: '',
    mode: 'chunk',
    title: '',
    focus: '',
    host: 'claude',
  };
  let planProviderProvided = false;
  let hostProvided = false;
  for (let index = 0; index < argv.length; index += 1) {
    const argument = argv[index];
    if (argument === '--self-test') args.selfTest = true;
    else if (argument === '--plan') args.plan = true;
    else if (argument === '--json') continue;
    else if (argument === '--plan-provider') {
      planProviderProvided = true;
      args.planProvider = argv[++index] ?? '';
    }
    else if (argument === '--host') {
      hostProvided = true;
      args.host = argv[++index] ?? '';
    }
    else if (argument === '--plan-id') args.planId = argv[++index] ?? '';
    else if (argument === '--plan-ledger') args.planLedger = argv[++index] ?? '';
    else if (['--mode', '--title', '--focus'].includes(argument)) {
      args[argument.slice(2)] = argv[++index] ?? '';
    } else throw new Error(`unknown argument: ${argument}`);
  }
  if (!['chunk', 'whole-branch'].includes(args.mode)) {
    throw new Error('mode must be chunk or whole-branch');
  }
  if (args.planProvider !== 'qwen' && args.planProvider !== 'sonnet') {
    throw new Error('plan provider must be qwen or sonnet');
  }
  if (!REVIEW_HOSTS.includes(args.host)) {
    throw new Error('host must be claude, codex or qwen');
  }
  if (args.plan && hostProvided) {
    throw new Error('--host cannot be combined with --plan');
  }
  if (!args.plan && planProviderProvided) {
    throw new Error('--plan-provider requires --plan');
  }
  if (args.plan && (!args.planId || !args.planLedger)) {
    throw new Error('--plan requires --plan-id and --plan-ledger');
  }
  if (!args.plan && (args.planId || args.planLedger)) {
    throw new Error('--plan-id and --plan-ledger require --plan');
  }
  return args;
}

function fixtureRecord(provider) {
  return makeReviewRecord({
    adapter: provider.adapter,
    slot: provider.slot,
    requestedModel: provider.requestedModel,
    resolvedModel: provider.resolvedModel ?? provider.requestedModel,
    sessionId: `${provider.slot}-session`,
    durationMs: 1,
    status: 'valid',
    result: { findings: [], summary: 'clean', confidence: 'high' },
  });
}

async function selfTest() {
  const checks = [];
  const record = (name, ok) => checks.push({ name, ok });
  const adapters = {
    codex: async () => fixtureRecord(PROVIDERS[0]),
    qwen: async () => fixtureRecord(PROVIDERS[1]),
    sonnet: async () => fixtureRecord(ensembleProviders('codex')[0]),
  };
  const clean = await runEnsemble({ prompt: 'fixture' }, adapters);
  record('both fixed providers are valid', clean.valid_slots === 2);
  record('availability is advisory', clean.availability_blocks === false);
  record('automatic Sonnet calls are zero', clean.automatic_sonnet_calls === 0);

  const oneFailure = await runEnsemble({ prompt: 'fixture' }, {
    ...adapters,
    codex: async () => {
      const error = new Error('unsafe credential detail');
      error.code = 'CREDENTIAL';
      throw error;
    },
  });
  record('credential failure is recorded',
    oneFailure.slots.codex.failure_class === 'credential');
  record('one provider failure does not block',
    oneFailure.valid_slots === 1 && oneFailure.availability_blocks === false);

  const wrongModel = await runEnsemble({ prompt: 'fixture' }, {
    ...adapters,
    qwen: async () => ({ ...fixtureRecord(PROVIDERS[1]), resolved_model: 'other' }),
  });
  record('wrong model is rejected', wrongModel.slots.qwen.failure_class === 'wrong-model');

  const malformed = await runEnsemble({ prompt: 'fixture' }, {
    ...adapters,
    qwen: async () => ({ ...fixtureRecord(PROVIDERS[1]), confidence: 'certain' }),
  });
  record('malformed result is rejected', malformed.slots.qwen.failure_class === 'schema');

  let sonnetCalls = 0;
  const bothFail = await runEnsemble({ prompt: 'fixture' }, {
    codex: async () => { throw new Error('codex failure'); },
    qwen: async () => { throw new Error('qwen failure'); },
    sonnet: async () => { sonnetCalls += 1; },
  });
  record('dual failure remains nonblocking',
    bothFail.valid_slots === 0 && bothFail.availability_blocks === false);
  record('optional Sonnet adapter is never called', sonnetCalls === 0);

  let codexCalls = 0;
  const codexHost = await runEnsemble({ prompt: 'fixture' }, {
    ...adapters,
    codex: async () => { codexCalls += 1; return fixtureRecord(PROVIDERS[0]); },
  }, { host: 'codex' });
  record('codex host swaps in the Sonnet slot and never calls Codex',
    codexCalls === 0 && codexHost.host === 'codex' && codexHost.valid_slots === 2
      && Object.keys(codexHost.slots).join() === 'claude,qwen');
  record('default host uses the Codex slot',
    clean.host === 'claude' && Object.keys(clean.slots).join() === 'codex,qwen');
  let badHost = false;
  try { parseArgs(['--host', 'vibe']); } catch { badHost = true; }
  record('unknown host is rejected', badHost);
  let planHost = false;
  try {
    parseArgs(['--plan', '--plan-id', 'p', '--plan-ledger', 'l', '--host', 'codex']);
  } catch { planHost = true; }
  record('host is rejected with --plan', planHost);

  const plan = await runPlanReview({
    request: { prompt: 'fixture' },
    inputSha256: reviewInputDigest('fixture'),
    adapters: { qwen: async () => makeReviewRecord({
      adapter: 'qwen-api', slot: 'plan-qwen', requestedModel: 'qwen4-max',
      resolvedModel: 'qwen4-max', sessionId: 'plan-session', durationMs: 1,
      status: 'valid', result: { findings: [], summary: 'clean', confidence: 'high' },
    }) },
  });
  record('plan route uses Qwen only',
    plan.accepted?.slot === 'plan-qwen'
      && plan.automatic_sonnet_calls === 0
      && plan.owner_selected_sonnet_calls === 0);

  const sonnetPlan = await runPlanReview({
    request: { prompt: 'fixture' },
    inputSha256: reviewInputDigest('fixture'),
    selectedProvider: 'sonnet',
    adapters: { sonnet: async () => makeReviewRecord({
      adapter: 'claude', slot: 'plan-sonnet', requestedModel: 'sonnet',
      resolvedModel: 'claude-sonnet-5', sessionId: 'sonnet-plan-session', durationMs: 1,
      status: 'valid', result: { findings: [], summary: 'clean', confidence: 'high' },
    }) },
  });
  record('owner-selected plan route uses Sonnet only',
    sonnetPlan.accepted?.slot === 'plan-sonnet'
      && sonnetPlan.automatic_sonnet_calls === 0
      && sonnetPlan.owner_selected_sonnet_calls === 1);

  const failed = checks.filter((check) => !check.ok);
  for (const check of checks) {
    process.stderr.write(`  ${check.ok ? 'ok  ' : 'FAIL'} ${check.name}\n`);
  }
  if (failed.length) throw new Error(`${failed.length} self-test failure(s)`);
  process.stderr.write('review-ensemble self-test: all checks passed\n');
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  if (args.selfTest) return selfTest();
  const payload = readFileSync(0, 'utf8');
  if (!payload.trim()) throw new Error('review-ensemble requires a review payload on stdin');
  const prompt = `${buildReviewPrompt({
    mode: args.plan ? 'plan' : args.mode,
    title: args.title,
    focus: args.focus,
  })}\n\n${payload}`;
  const report = args.plan
    ? await runBudgetedPlanReview({
        request: { prompt, home: process.env.HOME },
        inputSha256: reviewInputDigest(payload),
        selectedProvider: args.planProvider,
        planId: args.planId,
        ledgerPath: args.planLedger,
        adapters: { qwen: runQwenReview, sonnet: runClaudeReview },
      })
    : await runEnsemble(
        { prompt, home: process.env.HOME },
        { codex: runCodexReview, qwen: runQwenReview, sonnet: runClaudeReview },
        { host: args.host },
      );
  process.stdout.write(`${JSON.stringify(report)}\n`);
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
  main().catch((error) => {
    process.stderr.write(`review-ensemble: ${error.message}\n`);
    process.exitCode = 1;
  });
}
