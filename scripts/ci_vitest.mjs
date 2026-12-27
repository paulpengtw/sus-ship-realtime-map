// Run vitest with a time limit, say which test files ran and which failed, and run each failed file once more, alone.
// Usage: node scripts/ci_vitest.mjs DIR SECONDS [VITEST ARGUMENT...]   e.g. . 100 --project=unit
// DIR is the folder whose vitest and config are used. SECONDS is the limit for everything, reruns included. Write an option with
// its value as one word (--name=value): a rerun keeps the arguments that start with `-` and puts the one file in place of the others.
//
// A test that fails and then passes in the rerun of its file is flaky: it is printed by name and written to CI_FLAKY_FILE, and the
// run is green only when every test of that rerun passed. A test that passed only by vitest's own `retry` is named as flaky too.
// There is no rerun, and the failure stands, when a file does not load, holds no test or does not run to its end, when a beforeAll or
// afterAll hook fails, for an error outside the tests or in a global teardown, over the time limit, and for more than MAX_FILES failed files.
// Red as well: a file with no test, and a run in which no test passed or failed, whatever vitest's exit status and passWithNoTests say.
// Skipped tests are named, and a file whose tests are all skipped is not listed as one that ran.
//
// Not seen: a rejection that comes some milliseconds after the last test, when nothing waits for it; and a global
// teardown that waits for something that never comes while nothing else is open: node then ends, with 0. One that keeps node busy runs into the limit.
// Not ended at the limit: a process that a test started with `detached: true`. scripts/ci_engine.py finds it by CI_RUN_MARK; without the engine it runs on.
//
// The verdict comes from vitest's reporter API, never from printed text: vitest loads this same file as a reporter (the class below),
// which writes one JSON line per event to CI_VITEST_EVENTS. Nothing here is specific to one repo; copy it with ci_vitest_test.py.
import { spawn } from 'node:child_process';
import { appendFileSync, mkdtempSync, readFileSync, realpathSync, rmSync } from 'node:fs';
import { createRequire } from 'node:module';
import { constants, tmpdir } from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const MAX_FILES = 5;
const HERE = fileURLToPath(import.meta.url);

export default class Events {
  // vitest only logs an error of a global teardown, and ends with 0. The tests of this file go red if a later vitest changes that text.
  onInit(vitest) {
    const error = vitest.logger.error.bind(vitest.logger);
    vitest.logger.error = (...args) => {
      if (args[0] === 'error during close') this.write({ close: true });
      error(...args);
    };
  }

  write(event) {
    appendFileSync(process.env.CI_VITEST_EVENTS, `${JSON.stringify(event)}\n`);
  }

  onTestRunStart(specifications) {
    this.write({ found: specifications.map((s) => s.moduleId) });
  }

  onTestModuleEnd(module) {
    const suites = [...module.children.allSuites()];
    const tests = [...module.children.allTests()].map((t) => ({ name: t.fullName, state: t.result().state, flaky: t.diagnostic()?.flaky === true }));
    this.write({ file: module.moduleId, project: module.project.name || '', state: module.state(), tests,
      broken: tests.length === 0 || module.errors().length > 0 || suites.some((s) => s.errors().length > 0) });
  }

  onTestRunEnd(_modules, errors, reason) {
    this.write({ end: reason, errors: errors.length });
  }
}

async function main() {
  const [dir, seconds, ...args] = process.argv.slice(2);
  if (!dir || !(Number(seconds) > 0)) {
    console.error('usage: node scripts/ci_vitest.mjs DIR SECONDS [VITEST ARGUMENT...]');
    return 2;
  }
  const began = Date.now();
  const deadline = began + Number(seconds) * 1000;
  const vitest = path.join(path.dirname(createRequire(path.resolve(dir, 'package.json')).resolve('vitest/package.json')), 'vitest.mjs');
  const tmp = mkdtempSync(path.join(process.env.CI_TMP ?? tmpdir(), 'vitest-'));
  const events = path.join(tmp, 'events');
  let child;
  const end = () => { try { process.kill(-child.pid, 'SIGKILL'); } catch { /* it has ended */ } };  // vitest and its workers
  for (const signal of ['SIGINT', 'SIGTERM', 'SIGHUP']) {
    process.on(signal, () => { end(); rmSync(tmp, { recursive: true, force: true }); process.exit(128 + constants.signals[signal]); });
  }

  async function attempt(testArgs) {
    rmSync(events, { force: true });
    let late = false;
    const status = await new Promise((done) => {
      child = spawn(process.execPath, [vitest, 'run', '--allowOnly=false', '--reporter=default', `--reporter=${HERE}`, ...testArgs],
        { cwd: dir, stdio: ['ignore', 'inherit', 'inherit'], detached: true, env: { ...process.env, CI_VITEST_EVENTS: events } });
      const timer = setTimeout(() => { late = true; end(); }, Math.max(0, deadline - Date.now()));
      child.on('error', () => { clearTimeout(timer); done(null); });
      child.on('exit', (code) => { clearTimeout(timer); end(); done(code); });
    });
    let lines = [];
    // A killed run can leave half a line at the end.
    try { lines = readFileSync(events, 'utf8').split('\n').slice(0, -1).map((line) => JSON.parse(line)); } catch { /* vitest never got that far */ }
    const files = lines.filter((l) => l.file);
    const last = lines.find((l) => l.end);
    const unfinished = [...new Set(lines.flatMap((l) => l.found ?? []))].filter((f) => !files.some((m) => m.file === f));
    const tests = files.flatMap((m) => m.tests);
    let why = '';  // the run as a whole proves nothing, whatever its tests say
    if (late) why = `it ran over its limit of ${seconds} s`;
    else if (last?.errors) why = `${last.errors} error(s) outside the tests`;
    else if (lines.some((l) => l.close)) why = 'an error while vitest closed, such as in a global teardown';
    else if (!files.length && !unfinished.length) why = 'no test was found';
    else if (!last || last.end === 'interrupted') why = 'vitest did not run to its end';
    else if (unfinished.length) why = 'not every test file ran to its end';
    else if (tests.length && tests.every((t) => t.state === 'skipped') && !files.some((m) => m.broken)) why = 'every test was skipped';
    return { status, files, tests, unfinished, why };
  }

  const root = realpathSync(process.cwd());
  const oneLine = (text) => text.replace(/[\u0000-\u001f\u007f-\u009f\u2028\u2029]+/g, ' ').trim();
  const short = (file) => oneLine(path.relative(root, file));
  const label = (m, t) => `${m.project ? `[${oneLine(m.project)}] ` : ''}${short(m.file)}: ${oneLine(t.name)}`;
  const named = (modules, wanted) => modules.flatMap((m) => m.tests.filter(wanted).map((t) => label(m, t)));

  const first = await attempt(args);
  const flaky = new Set(named(first.files, (t) => t.state === 'passed' && t.flaky));
  const failed = first.files.filter((m) => m.broken || m.state === 'failed' || m.tests.some((t) => t.state === 'failed'));
  const failedFiles = [...new Set(failed.map((m) => m.file))];
  const red = [];  // why the run is red, one line for each reason
  if (first.why) red.push(first.why);
  else if (first.status !== 0 && !failed.length) red.push(`vitest ended with ${first.status}, and no test failed`);
  else if (failedFiles.length > MAX_FILES) red.push(`${failedFiles.length} files failed, and more than ${MAX_FILES} are not run again`);
  else {
    const options = args.filter((a) => a.startsWith('-'));
    for (const file of failedFiles) {
      const before = failed.filter((m) => m.file === file);
      if (before.some((m) => m.broken || !m.tests.some((t) => t.state === 'failed'))) {
        red.push(`${short(file)}: it does not load, holds no test, or a hook of the file failed; not run again`);
        continue;
      }
      console.log(`running the failed file once more, alone: ${short(file)}`);
      const again = await attempt([...options, file]);
      const now = again.files.filter((m) => m.file === file);
      const good = again.why ? [] : named(now, (t) => t.state === 'passed');
      const notGood = named(now, (t) => t.state !== 'passed');
      const ran = named(first.files.filter((m) => m.file === file), (t) => t.state !== 'skipped');
      for (const name of new Set(named(before, (t) => t.state === 'failed'))) {
        // Two tests can share a name: then all of that name have to pass.
        if (good.includes(name) && !notGood.includes(name)) flaky.add(name);
        else red.push(`${name}: failed twice, or did not run again`);
      }
      if (!again.why) for (const name of named(now, (t) => t.state === 'passed' && t.flaky)) flaky.add(name);
      if (again.why) red.push(`${short(file)}, the rerun: ${again.why}`);
      else if (again.status !== 0) red.push(`${short(file)}: its rerun ended with ${again.status}`);
      else if (good.length < ran.length) red.push(`${short(file)}: its rerun ran fewer tests`);
    }
  }
  rmSync(tmp, { recursive: true, force: true });

  if (flaky.size && process.env.CI_FLAKY_FILE) appendFileSync(process.env.CI_FLAKY_FILE, [...flaky].map((name) => `${name}\n`).join(''));
  const left = (t) => t.state === 'skipped' || t.state === 'pending';
  const skipped = named(first.files, left);
  // By file: two projects can share one.
  const ranFiles = new Set(first.files.filter((m) => m.tests.some((t) => !left(t))).map((m) => m.file));
  const skippedFiles = [...new Set(first.files.map((m) => m.file))].filter((f) => !ranFiles.has(f) && !failedFiles.includes(f));
  const list = (names) => (names.length ? `(${names.length}) ${names.join(', ')}` : 'none');
  for (const name of skipped) console.log(`vitest skipped: ${name}`);
  for (const file of first.unfinished) console.log(`vitest did not finish: ${short(file)}`);
  for (const name of named(first.files, (t) => t.state === 'failed')) console.log(`vitest failed: ${name}`);
  for (const name of flaky) console.log(`vitest flaky: ${name}`);
  for (const reason of red) console.log(`vitest red: ${reason}`);
  // The engine shows the last three lines of a check that passed.
  console.log(`vitest files that ran: ${list([...ranFiles].map(short).sort())}${skippedFiles.length ? `; all tests skipped: ${list(skippedFiles.map(short).sort())}` : ''}`);
  console.log(`vitest files that failed: ${list(failedFiles.map(short).sort())}`);
  const count = (state) => first.tests.filter((t) => t.state === state).length;
  console.log(`vitest: ${red.length ? 'RED' : 'green'}, ${count('passed')} passed, ${count('failed')} failed, ${skipped.length} skipped, ${flaky.size} flaky, in ${Math.round((Date.now() - began) / 1000)} s`);
  return red.length ? 1 : 0;
}

// Only when it is started as a script, not when vitest loads it as a reporter.
if (process.argv[1] && realpathSync(process.argv[1]) === realpathSync(HERE)) process.exitCode = await main();
