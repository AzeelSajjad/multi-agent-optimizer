#!/usr/bin/env node
/**
 * run.js — single-command entry point for the orchestrator.
 *
 *   node scripts/run.js "your prompt here"
 *
 * Wires the three stages together:
 *   1. head agent  →  decompose the prompt into session.json
 *   2. dispatcher  →  spawn a sub-agent per pending task, write results back
 *   3. head agent  →  read the completed session.json and emit a final response
 *
 * Env overrides:
 *   PYTHON_BIN     python interpreter to use (default: "python3")
 *   SESSION_FILE   path to session.json (default: ./state/session.json at repo root)
 */

'use strict';

const { spawnSync } = require('child_process');
const path = require('path');

const ROOT = path.resolve(__dirname, '..');
const PYTHON = process.env.PYTHON_BIN || 'python3';
const HEAD_AGENT = path.resolve(ROOT, 'head_agent.py');
const DISPATCH = path.resolve(ROOT, 'scripts', 'dispatch.js');
const SESSION = path.resolve(process.env.SESSION_FILE || path.join(ROOT, 'state', 'session.json'));

function log(msg) {
  process.stderr.write(`[run] ${msg}\n`);
}

function step(label, cmd, args, { capture = false } = {}) {
  const preview = args
    .map((a) => (a.length > 60 ? `${a.slice(0, 57)}…` : a))
    .join(' ');
  log(`${label} → ${cmd} ${preview}`);

  const res = spawnSync(cmd, args, {
    stdio: capture ? ['inherit', 'pipe', 'inherit'] : 'inherit',
    encoding: 'utf8',
    maxBuffer: 32 * 1024 * 1024,
  });

  if (res.error) {
    const err = new Error(`${label} spawn failed: ${res.error.message}`);
    err.status = 'spawn';
    throw err;
  }
  if (res.status !== 0) {
    const err = new Error(`${label} exited with status ${res.status}`);
    err.status = res.status;
    throw err;
  }
  return res.stdout || '';
}

function main() {
  const prompt = process.argv.slice(2).join(' ').trim();
  if (!prompt) {
    process.stderr.write('usage: node scripts/run.js "your prompt here"\n');
    process.exit(2);
  }

  log(`session file: ${SESSION}`);

  // 1. Decompose the user prompt into a task list and write session.json.
  step('decompose', PYTHON, [
    HEAD_AGENT, 'decompose', prompt,
    '--session', SESSION,
    '--quiet',
  ]);

  // 2. Run sub-agents over the pending tasks. We continue even if some tasks
  //    fail — the summarize step is designed to acknowledge failures honestly
  //    rather than silently drop them.
  try {
    step('dispatch', 'node', [DISPATCH, SESSION]);
  } catch (err) {
    log(`dispatch reported failures (${err.message}) — proceeding to summarize partial results`);
  }

  // 3. Read the completed session.json and produce the final user-facing response.
  const finalSummary = step(
    'summarize',
    PYTHON,
    [HEAD_AGENT, 'summarize', '--session', SESSION],
    { capture: true },
  );

  process.stdout.write('\n');
  process.stdout.write(finalSummary.trimEnd() + '\n');
}

try {
  main();
} catch (err) {
  process.stderr.write(`[run] error: ${err.message}\n`);
  process.exit(typeof err.status === 'number' ? err.status : 1);
}
