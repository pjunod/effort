'use strict';

const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../ui/progress.js'), 'utf8');

function fixture(at) {
  let now = Date.parse(at);
  let fail = false;
  const calls = [];
  const state = {
    view: 'list',
    efforts: [{ id: 'E-0000000001', title: 'Effort', status: 'active', revision: 1 }],
    asks: [{ id: 'A-00000001', effort: 'E-0000000001', status: 'open', blocking: true, revision: 1 }],
    groups: []
  };
  const context = vm.createContext({
    state,
    Date: class extends Date { static now() { return now; } },
    async api(url) {
      calls.push(url);
      if (fail) throw new Error('Unavailable');
      if (url.endsWith('attention')) return { observed_at: new Date(now).toISOString(), open_efforts: 1,
        asks: state.asks.filter(ask => ask.status === 'open') };
      return { days: [], projects: ['Cinema'], groups: state.groups };
    }
  });
  vm.runInContext(source, context);
  context.renderProgressView = () => {};
  return {
    state, calls,
    load: () => vm.runInContext('loadProgress()', context),
    version: () => vm.runInContext('progressViews[state.view].version', context),
    advance: ms => { now += ms; },
    setError: value => { fail = value; }
  };
}

test('attention refreshes when a blocking ask closes and refreshes the clock without changing the render version', async () => {
  const f = fixture('2026-11-30T16:00:00Z');
  await f.load();
  assert.equal(f.calls.length, 0);
  f.state.view = 'attention';
  await f.load();
  await f.load();
  assert.equal(f.calls.length, 1);

  f.state.asks[0].status = 'answered';
  await f.load();
  assert.equal(f.calls.length, 2);
  const version = f.version();
  f.advance(60_000);
  await f.load();
  assert.equal(f.calls.length, 3);
  assert.equal(f.version(), version);
});

test('portfolio refreshes at Eastern midnight and retries a failed read', async () => {
  const f = fixture('2026-12-01T04:59:55Z');
  f.state.view = 'portfolio';
  await f.load();
  f.state.efforts[0].revision++;
  await f.load();
  assert.equal(f.calls.length, 1);

  f.advance(5_000);
  f.setError(true);
  await f.load();
  await f.load();
  assert.equal(f.calls.length, 2);
  f.setError(false);
  f.advance(30_000);
  await f.load();
  await f.load();
  assert.equal(f.calls.length, 3);
});
