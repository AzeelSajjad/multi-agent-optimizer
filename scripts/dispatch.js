#!/usr/bin/env node
/**
 * dispatch.js — orchestrator runner.
 *
 * Reads state/session.json, finds every pending task whose dependencies are
 * completed, and spawns a `claude` sub-agent for each one with that task
 * object as its entire brief. Writes the sub-agent's final message back
 * into the task's `result` field and marks the task `completed`.
 *
 * The sub-agent definition lives at `.claude/agents/sub-agent.md` and is
 * what governs the spawned process's behavior.
 *
 * Usage:
 *   node scripts/dispatch.js                 # uses ./state/session.json
 *   node scripts/dispatch.js path/to.json    # custom session file
 *
 * Env:
 *   CLAUDE_BIN              path to the claude CLI (default: "claude")
 *   DISPATCH_TIMEOUT_MS     per-task timeout in ms (default: 600000 = 10m)
 *   DISPATCH_PERMISSION     permission mode passed to claude
 *                           (default: "bypassPermissions" so headless runs
 *                           don't stall on prompts; override at your own risk)
 */

'use strict';

const fs = require('fs');
const path = require('path');
const { spawnSync } = require('child_process');

const SESSION_PATH = path.resolve(process.argv[2] || 'state/session.json');
const CLAUDE_BIN = process.env.CLAUDE_BIN || 'claude';
const TIMEOUT_MS = Number(process.env.DISPATCH_TIMEOUT_MS || 600_000);
const PERMISSION_MODE = process.env.DISPATCH_PERMISSION || 'bypassPermissions';

function log(msg) {
  process.stderr.write(`[dispatch] ${msg}\n`);
}

function loadSession() {
  if (!fs.existsSync(SESSION_PATH)) {
    throw new Error(`session file not found: ${SESSION_PATH}`);
  }
  const raw = fs.readFileSync(SESSION_PATH, 'utf8');
  const session = JSON.parse(raw);
  if (!Array.isArray(session.tasks)) {
    throw new Error(`session file has no "tasks" array: ${SESSION_PATH}`);
  }
  return session;
}

function saveSession(session) {
  session.updated_at = new Date().toISOString();
  fs.writeFileSync(SESSION_PATH, JSON.stringify(session, null, 2));
}

function isReady(task, byId) {
  if (task.status !== 'pending') return false;
  for (const dep of task.dependencies || []) {
    const upstream = byId[dep];
    if (!upstream || upstream.status !== 'completed') return false;
  }
  return true;
}

function runSubAgent(task) {
  // The task object IS the entire brief, per the sub-agent contract.
  const brief = JSON.stringify(task, null, 2);

  const args = [
    '-p', brief,
    '--agent', 'sub-agent',
    '--permission-mode', PERMISSION_MODE,
  ];

  log(`spawning sub-agent for task ${task.id} (${CLAUDE_BIN} ${args.slice(0, 2).join(' ').slice(0, 60)}…)`);

  const proc = spawnSync(CLAUDE_BIN, args, {
    encoding: 'utf8',
    timeout: TIMEOUT_MS,
    maxBuffer: 32 * 1024 * 1024,
  });

  if (proc.error) {
    return { ok: false, error: `spawn error: ${proc.error.message}` };
  }
  if (proc.status !== 0) {
    return {
      ok: false,
      error: `claude exited with status ${proc.status}: ${(proc.stderr || '').trim().slice(0, 500)}`,
    };
  }

  const summary = (proc.stdout || '').trim();
  if (!summary) {
    return { ok: false, error: 'sub-agent returned an empty summary' };
  }
  return { ok: true, summary };
}

function main() {
  const session = loadSession();
  const tasks = session.tasks;

  log(`loaded ${tasks.length} task(s) from ${SESSION_PATH}`);

  let processed = 0;
  let failed = 0;

  // Iterate until no further task becomes ready. Tasks run sequentially;
  // independent tasks still execute in dependency-respecting order.
  // eslint-disable-next-line no-constant-condition
  while (true) {
    const byId = Object.fromEntries(tasks.map((t) => [t.id, t]));
    const ready = tasks.filter((t) => isReady(t, byId));
    if (ready.length === 0) break;

    for (const task of ready) {
      task.status = 'in_progress';
      saveSession(session);

      const res = runSubAgent(task);

      if (res.ok) {
        task.status = 'completed';
        task.result = res.summary;
        task.error = null;
        processed += 1;
        log(`task ${task.id} completed`);
      } else {
        task.status = 'failed';
        task.error = res.error;
        failed += 1;
        log(`task ${task.id} FAILED: ${res.error}`);
      }
      saveSession(session);
    }
  }

  const pending = tasks.filter((t) => t.status === 'pending').length;
  if (pending > 0) {
    log(`${pending} task(s) still pending (blocked by failed or missing dependencies)`);
  }
  log(`done — completed=${processed} failed=${failed} pending=${pending}`);

  process.exit(failed > 0 ? 1 : 0);
}

try {
  main();
} catch (err) {
  log(`fatal: ${err.message}`);
  process.exit(2);
}
