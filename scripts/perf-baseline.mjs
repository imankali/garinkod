#!/usr/bin/env node
/**
 * Baseline performance gate for the GarinKood SPA.
 *
 * What it does, in order:
 *   1. production build (`npm run build` inside frontend/)
 *   2. starts the Django API (optional) and the Vite preview server
 *   3. runs Lighthouse CI for the MOBILE profile, then the DESKTOP profile,
 *      with `numberOfRuns` runs per URL (default: 3)
 *   4. re-reads the raw LHR JSON, takes the MEDIAN of the runs per URL and
 *      compares it with every assertion declared in frontend/lighthouserc.cjs
 *   5. writes perf-baseline/report.json and perf-baseline/report.md
 *   6. exits non-zero if any budget assertion fails
 *
 * CI-ready by design: the report is a file artefact, the exit status is the
 * gate, and the servers it starts are always stopped (also on failure). Run it
 * from the repo root or from frontend/.
 *
 *   node scripts/perf-baseline.mjs
 *   PERF_START_API=1 node scripts/perf-baseline.mjs
 *   PERF_SKIP_BUILD=1 PERF_RUNS=1 node scripts/perf-baseline.mjs
 *
 * The two origins are fixed rather than configurable: lighthouserc.cjs pins
 * its URLs to 127.0.0.1:4173, and the preview server proxies /api to 8000
 * (vite.config.ts). A port knob that moved one of the three without the others
 * only produced a polished report about a page nobody was serving.
 *
 * Environment:
 *   PERF_RUNS         runs per URL and profile  (default 3; median compared)
 *   PERF_OUT_DIR      report directory, repo-rel (default perf-baseline)
 *   PERF_SKIP_BUILD   "1" to reuse frontend/dist
 *   PERF_START_API    "1" to start Django here  (default 0 — expect it running)
 *   PERF_PYTHON       interpreter to start Django with
 *   CHROME_PATH       Chrome binary Lighthouse must use
 */

import { spawn, spawnSync } from 'node:child_process';
import { createRequire } from 'node:module';
import {
  existsSync,
  mkdirSync,
  readFileSync,
  readdirSync,
  rmSync,
  writeFileSync,
} from 'node:fs';
import { dirname, join, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = dirname(fileURLToPath(import.meta.url));
const ROOT = resolve(HERE, '..');
const FRONTEND = join(ROOT, 'frontend');
const LHCI_DIR = join(FRONTEND, '.lighthouseci');

/** Where the preview is started and where lighthouserc.cjs points its URLs. */
const PREVIEW_ORIGIN = 'http://127.0.0.1:4173';
/** Where the preview proxy forwards /api, and where Django is started. */
const API_ORIGIN = 'http://127.0.0.1:8000';

const RUNS = Math.max(1, Number(process.env.PERF_RUNS || 3));
const OUT_DIR = resolve(ROOT, process.env.PERF_OUT_DIR || 'perf-baseline');
const RAW_DIR = join(OUT_DIR, 'raw');
const SKIP_BUILD = process.env.PERF_SKIP_BUILD === '1';
const START_API = process.env.PERF_START_API === '1';
const CHROME_PATH = process.env.CHROME_PATH || '';

function defaultPython() {
  const venv = process.platform === 'win32'
    ? join(ROOT, 'venv', 'Scripts', 'python.exe')
    : join(ROOT, 'venv', 'bin', 'python');
  if (existsSync(venv)) return venv;
  // CI installs into the ambient interpreter, not a checked-out venv.
  return process.platform === 'win32' ? 'python' : 'python3';
}

const PYTHON = process.env.PERF_PYTHON || defaultPython();
const require = createRequire(import.meta.url);

const children = [];
let exitCode = 0;

const log = (msg) => console.log(`[perf] ${msg}`);

function run(cmd, args, opts = {}) {
  const result = spawnSync(cmd, args, {
    stdio: 'inherit',
    shell: process.platform === 'win32',
    ...opts,
  });
  if (result.error) throw result.error;
  return result.status ?? 1;
}

function start(cmd, args, opts = {}) {
  const child = spawn(cmd, args, {
    stdio: 'ignore',
    shell: process.platform === 'win32',
    ...opts,
  });
  children.push(child);
  return child;
}

/** Kill the whole process tree — a Vite spawned through cmd.exe is not the PID we hold. */
function stopTree(child) {
  if (!child || child.killed || child.exitCode !== null) return;
  try {
    if (process.platform === 'win32') {
      spawnSync('taskkill', ['/pid', String(child.pid), '/T', '/F'], { stdio: 'ignore' });
    } else {
      child.kill('SIGTERM');
    }
  } catch {
    /* already gone */
  }
}

function stopAll() {
  for (const child of children) stopTree(child);
  children.length = 0;
}

async function waitFor(url, label, timeoutMs = 90_000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const res = await fetch(url, { redirect: 'manual' });
      if (res.status < 500) return;
    } catch {
      /* not up yet */
    }
    await new Promise((r) => setTimeout(r, 1_000));
  }
  throw new Error(`${label} did not answer at ${url} within ${timeoutMs / 1000}s`);
}

function median(values) {
  const sorted = [...values].sort((a, b) => a - b);
  if (!sorted.length) return null;
  const mid = Math.floor(sorted.length / 2);
  return sorted.length % 2 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2;
}

function round(value, digits = 1) {
  if (value === null || value === undefined || Number.isNaN(value)) return null;
  const factor = 10 ** digits;
  return Math.round(value * factor) / factor;
}

// ---------------------------------------------------------------------------
// 1. Build + servers + the two Lighthouse passes
// ---------------------------------------------------------------------------

async function main() {
  mkdirSync(OUT_DIR, { recursive: true });
  rmSync(RAW_DIR, { recursive: true, force: true });
  // LHCI clears its own .lighthouseci directory at the start of every
  // `autorun`, so mobile reports disappear when desktop starts. Stage each
  // profile's raw LHRs separately and parse the staged copies.
  rmSync(LHCI_DIR, { recursive: true, force: true });

  log(`${RUNS} run(s) per URL and profile`);

  if (SKIP_BUILD) {
    log('skipping build (PERF_SKIP_BUILD=1)');
  } else {
    log('building production bundle…');
    if (run('npm', ['run', 'build'], { cwd: FRONTEND }) !== 0) {
      throw new Error('production build failed');
    }
  }

  // Django sits behind the preview proxy; start it only when asked.
  if (START_API) {
    log(`starting Django API on ${API_ORIGIN}…`);
    start(PYTHON, ['manage.py', 'runserver', '127.0.0.1:8000', '--noreload'], {
      cwd: join(ROOT, 'garinkood'),
      shell: false,
      env: {
        ...process.env,
        DEBUG: 'True',
        DB_ENGINE: 'sqlite',
        SECRET_KEY: process.env.SECRET_KEY || 'ci-only-perf-secret-not-for-production',
        ALLOWED_HOSTS: 'localhost,127.0.0.1,testserver',
        // Lighthouse issues many API calls; the default hourly budgets would 429.
        THROTTLE_ANON: '100000/hour',
        THROTTLE_USER: '100000/hour',
        THROTTLE_SEARCH: '100000/min',
        THROTTLE_LOGIN: '10000/min',
      },
    });
    await waitFor(`${API_ORIGIN}/api/products/`, 'Django API');
  }

  log(`starting Vite preview on ${PREVIEW_ORIGIN}…`);
  start('npm', ['run', 'preview', '--', '--host', '127.0.0.1', '--port', '4173'], {
    cwd: FRONTEND,
  });
  await waitFor(`${PREVIEW_ORIGIN}/`, 'Vite preview');

  const env = CHROME_PATH ? { ...process.env, CHROME_PATH } : { ...process.env };
  const common = [
    'lhci',
    'autorun',
    // The preview is already up; an empty command stops LHCI starting a second one.
    '--collect.startServerCommand=',
    `--collect.numberOfRuns=${RUNS}`,
  ];

  log('Lighthouse: mobile profile…');
  const mobileStatus = run('npx', common, { cwd: FRONTEND, env });
  log(`Lighthouse mobile exit code: ${mobileStatus}`);
  stageReports('mobile');

  log('Lighthouse: desktop profile…');
  const desktopStatus = run('npx', [...common, '--collect.settings.preset=desktop'], {
    cwd: FRONTEND,
    env,
  });
  log(`Lighthouse desktop exit code: ${desktopStatus}`);
  stageReports('desktop');

  const runs = loadRuns();
  if (!runs.length) throw new Error('Lighthouse produced no LHR files to report on');

  const assertions = require(join(FRONTEND, 'lighthouserc.cjs'))?.ci?.assert?.assertions || {};
  const report = buildReport(groupRuns(runs), assertions);
  report.meta = {
    generatedAt: new Date().toISOString(),
    baseUrl: PREVIEW_ORIGIN,
    runsPerUrl: RUNS,
    node: process.version,
    platform: `${process.platform} ${process.arch}`,
    chromePath: CHROME_PATH || '(lhci default)',
    lighthouseMobileExit: mobileStatus,
    lighthouseDesktopExit: desktopStatus,
  };

  writeFileSync(join(OUT_DIR, 'report.json'), `${JSON.stringify(report, null, 2)}\n`);
  writeFileSync(join(OUT_DIR, 'report.md'), renderMarkdown(report));
  printSummary(report, OUT_DIR);

  const failed = report.rows.some((row) => row.checks.some((c) => c.severity === 'error' && !c.pass));
  exitCode = failed || mobileStatus !== 0 || desktopStatus !== 0 ? 1 : 0;
}

// ---------------------------------------------------------------------------
// 2. Reading the reports back
// ---------------------------------------------------------------------------

/** Copy this profile's raw LHRs out of the directory LHCI is about to clear. */
function stageReports(profile) {
  if (!existsSync(LHCI_DIR)) return;
  const target = join(RAW_DIR, profile);
  mkdirSync(target, { recursive: true });
  for (const name of readdirSync(LHCI_DIR)) {
    if (!/^lhr-.*\.json$/.test(name)) continue;
    writeFileSync(join(target, name), readFileSync(join(LHCI_DIR, name)));
  }
}

function loadRuns() {
  const runs = [];
  for (const profile of ['mobile', 'desktop']) {
    const dir = join(RAW_DIR, profile);
    if (!existsSync(dir)) continue;
    for (const name of readdirSync(dir)) {
      if (!/^lhr-.*\.json$/.test(name)) continue;
      try {
        runs.push(JSON.parse(readFileSync(join(dir, name), 'utf8')));
      } catch {
        /* a truncated file is not a measurement */
      }
    }
  }
  return runs;
}

function groupRuns(runs) {
  const map = new Map();
  for (const run of runs) {
    const formFactor = run.configSettings?.formFactor || 'mobile';
    const url = run.finalUrl || run.requestedUrl;
    const key = `${formFactor}|${url}`;
    if (!map.has(key)) map.set(key, { formFactor, url, runs: [] });
    map.get(key).runs.push(run);
  }
  return [...map.values()].sort(
    (a, b) => a.formFactor.localeCompare(b.formFactor) || a.url.localeCompare(b.url),
  );
}

// ---------------------------------------------------------------------------
// 3. Median + budget comparison
// ---------------------------------------------------------------------------

const METRICS = [
  { key: 'performance', label: 'Performance', type: 'score', category: 'performance' },
  { key: 'accessibility', label: 'Accessibility', type: 'score', category: 'accessibility' },
  { key: 'best-practices', label: 'Best practices', type: 'score', category: 'best-practices' },
  { key: 'seo', label: 'SEO', type: 'score', category: 'seo' },
  { key: 'fcp', label: 'FCP (ms)', type: 'numeric', audit: 'first-contentful-paint' },
  { key: 'lcp', label: 'LCP (ms)', type: 'numeric', audit: 'largest-contentful-paint' },
  { key: 'cls', label: 'CLS', type: 'numeric', audit: 'cumulative-layout-shift', digits: 3 },
  { key: 'tbt', label: 'TBT (ms)', type: 'numeric', audit: 'total-blocking-time' },
];

/** `largest-contentful-paint` → `lcp`, so the assertion rules and the table agree. */
const METRIC_BY_AUDIT = Object.fromEntries(
  METRICS.filter((metric) => metric.audit).map((metric) => [metric.audit, metric.key]),
);

function medianMetric(runs, metric) {
  const values = runs
    .map((run) =>
      metric.type === 'score'
        ? (run.categories?.[metric.category]?.score ?? null)
        : (run.audits?.[metric.audit]?.numericValue ?? null),
    )
    .filter((value) => value !== null);
  return round(median(values), metric.digits ?? 1);
}

/** An audit that did not run on this page has no score, which is not a zero. */
function medianAudit(runs, auditId) {
  const values = runs
    .map((run) => run.audits?.[auditId]?.score ?? null)
    .filter((value) => value !== null);
  return values.length ? round(median(values), 2) : null;
}

function buildReport(grouped, assertions) {
  const rows = grouped.map(({ formFactor, url, runs }) => {
    const metrics = {};
    for (const metric of METRICS) metrics[metric.key] = medianMetric(runs, metric);
    const checks = evaluateAssertions(assertions, metrics, runs);
    return { formFactor, url, runs: runs.length, metrics, checks };
  });
  return { rows };
}

function evaluateAssertions(assertions, metrics, runs) {
  const checks = [];

  for (const [rule, config] of Object.entries(assertions)) {
    // lighthouserc mixes three shapes:
    //   'audit-id': 'error'
    //   'audit-id': ['error', { maxNumericValue: 200 }]   // or { minScore }
    //   'categories:x': ['error', { minScore: 0.9 }]
    const isArray = Array.isArray(config);
    const severity = isArray ? config[0] : typeof config === 'string' ? config : 'error';
    const options = isArray ? config[1] || {} : config && typeof config === 'object' ? config : {};

    if (rule.startsWith('categories:')) {
      const value = metrics[rule.slice('categories:'.length)] ?? null;
      const minScore = options.minScore ?? 1;
      checks.push({
        rule,
        severity,
        value,
        budget: `>= ${minScore}`,
        pass: value !== null && value >= minScore,
      });
      continue;
    }

    if ('maxNumericValue' in options) {
      const value = metrics[METRIC_BY_AUDIT[rule]] ?? null;
      const max = options.maxNumericValue;
      checks.push({
        rule,
        severity,
        value,
        budget: `<= ${max}`,
        pass: value !== null && value <= max,
      });
      continue;
    }

    // Everything else is an audit id: `1` means "this audit passed".
    const value = medianAudit(runs, rule);
    const minScore = options.minScore ?? 1;
    checks.push({
      rule,
      severity,
      value,
      budget: `>= ${minScore}`,
      // null = the audit is not applicable to this page (e.g. no images on a
      // page that renders none), which must not read as a failure.
      pass: value === null || value >= minScore,
      notApplicable: value === null,
    });
  }

  return checks;
}

// ---------------------------------------------------------------------------
// 4. Output
// ---------------------------------------------------------------------------

function printSummary(report, outDir) {
  log('');
  log(`Median of ${report.meta.runsPerUrl} run(s) per URL:`);
  for (const row of report.rows) {
    const failed = row.checks.filter((check) => check.severity === 'error' && !check.pass);
    log(
      `  ${row.formFactor.padEnd(7)} ${row.url}  perf=${row.metrics.performance ?? 'n/a'} ` +
        `lcp=${row.metrics.lcp ?? 'n/a'}ms cls=${row.metrics.cls ?? 'n/a'} ` +
        `tbt=${row.metrics.tbt ?? 'n/a'}ms  failed=${failed.length}`,
    );
  }
  log('');
  log(`report: ${join(outDir, 'report.md')}`);
  log(`json:   ${join(outDir, 'report.json')}`);
}

function renderMarkdown(report) {
  const lines = [
    '# Baseline performance report',
    '',
    `- Generated: ${report.meta.generatedAt}`,
    `- Base URL: ${report.meta.baseUrl}`,
    `- Runs per URL/profile: ${report.meta.runsPerUrl} (median compared)`,
    `- Lighthouse exits: mobile ${report.meta.lighthouseMobileExit}, desktop ${report.meta.lighthouseDesktopExit}`,
    `- Chrome: ${report.meta.chromePath}`,
    '',
  ];

  for (const formFactor of ['mobile', 'desktop']) {
    const rows = report.rows.filter((row) => row.formFactor === formFactor);
    if (!rows.length) continue;
    lines.push(`## ${formFactor}`, '');
    lines.push('| URL | Perf | A11y | BP | SEO | FCP | LCP | CLS | TBT |');
    lines.push('|---|---|---|---|---|---|---|---|---|');
    for (const row of rows) {
      const m = row.metrics;
      lines.push(
        `| ${row.url} | ${m.performance ?? '—'} | ${m.accessibility ?? '—'} | ` +
          `${m['best-practices'] ?? '—'} | ${m.seo ?? '—'} | ${m.fcp ?? '—'} | ` +
          `${m.lcp ?? '—'} | ${m.cls ?? '—'} | ${m.tbt ?? '—'} |`,
      );
    }
    lines.push('');
    lines.push('| URL | Budget check | Value | Budget | Result |');
    lines.push('|---|---|---|---|---|');
    for (const row of rows) {
      for (const check of row.checks) {
        const result = check.notApplicable ? 'n/a' : check.pass ? 'PASS' : 'FAIL';
        lines.push(`| ${row.url} | ${check.rule} | ${check.value ?? '—'} | ${check.budget} | ${result} |`);
      }
    }
    lines.push('');
  }

  return `${lines.join('\n')}\n`;
}

// ---------------------------------------------------------------------------
// Entrypoint
// ---------------------------------------------------------------------------

process.on('SIGINT', () => {
  log('received SIGINT, stopping servers…');
  stopAll();
  process.exit(1);
});
process.on('SIGTERM', () => {
  log('received SIGTERM, stopping servers…');
  stopAll();
  process.exit(1);
});

main()
  .catch((error) => {
    console.error(`[perf] FAILED: ${error?.stack || error}`);
    exitCode = 1;
  })
  .finally(() => {
    stopAll();
    process.exit(exitCode);
  });
