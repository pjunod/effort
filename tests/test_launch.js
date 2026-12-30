'use strict';
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const context = { window: {}, URLSearchParams };
vm.runInNewContext(fs.readFileSync(path.join(__dirname, '../ui/launch.js'), 'utf8'), context);
const launch = context.window.EffortLaunch;
const doc = { id: 'E-1234567890', revision: 17 };
const folder = '/example/effort/workspaces/a folder & café';
test('both desktop links preserve full prompt and workspace as data', () => {
  for (const provider of ['Codex', 'Claude']) {
    const prompt = launch.prompt(doc, 'continue', provider, folder);
    const url = new URL(launch.url(provider, prompt, folder));
    assert.equal(url.protocol, provider === 'Codex' ? 'codex:' : 'claude:');
    assert.equal(url.host + url.pathname, provider === 'Codex' ? 'new' : 'code/new');
    assert.equal(url.searchParams.get(provider === 'Codex' ? 'prompt' : 'q'), prompt);
    assert.equal(url.searchParams.get(provider === 'Codex' ? 'path' : 'folder'), folder);
    assert.match(prompt, /resume E-1234567890 --json/);
    assert.match(prompt, /current revision/);
    assert.match(prompt, /ownership and live processes/);
    assert.match(prompt, /do not reopen/);
    assert.match(prompt, /standing instructions/);
    assert.doesNotMatch(prompt, /token [0-9a-f]{20,}/);
    assert.ok(prompt.length < 14000);
    assert.doesNotMatch(prompt, /taking this effort over/);
  }
});
test('continue adds take-over steps only when another owner may exist, and never asks for a self-handoff', () => {
  const handoff = { ...doc, status: 'handoff', ui: { actor: { agent: 'codex' } } };
  const prompt = launch.prompt(handoff, 'continue', 'Claude', folder);
  assert.match(prompt, /taking this effort over because it is waiting at a handoff; its last registry write came from Codex/);
  assert.match(prompt, /Do not record a handoff yourself/);
  assert.doesNotMatch(prompt, /record an honest handoff/);
  const same = { ...doc, status: 'active', ui: { actor: { agent: 'claude' } } };
  assert.doesNotMatch(launch.prompt(same, 'continue', 'Claude', folder), /taking this effort over/);
  const running = { ...same, ui: { actor: { agent: 'claude' }, execution: { state: 'running', provider: 'claude' } } };
  assert.match(launch.prompt(running, 'continue', 'Claude', folder), /Claude session shows recent activity/);
  const stale = { ...same, ui: { actor: { agent: 'claude' }, stale: true, stale_hours: 3 } };
  assert.match(launch.prompt(stale, 'continue', 'Claude', folder), /stale \(no registry write for over 3 hours\)/);
});
test('session links use only documented forms', () => {
  assert.equal(launch.sessionLink({ provider: 'codex', id: '01a1fb7e-4fc0-7000' }).url, 'codex://threads/01a1fb7e-4fc0-7000');
  assert.equal(launch.sessionLink({ provider: 'claude', id: '3bf54304-ea3a-48bb' }).command, 'claude --resume 3bf54304-ea3a-48bb');
  assert.equal(launch.sessionLink({ provider: 'codex', id: 'bad id; rm' }), null);
  assert.equal(launch.sessionLink({ provider: 'claude', id: null }), null);
});
test('no directory is invented and arbitrary schemes are rejected', () => {
  const prompt = 'a?&q=evil#fragment\n<script> & café';
  const url = new URL(launch.url('Claude', prompt, 'relative/path'));
  assert.equal(url.searchParams.get('q'), prompt);
  assert.equal(url.searchParams.get('folder'), null);
  assert.throws(() => launch.url('javascript', prompt));
  assert.match(launch.prompt(doc, 'continue', 'Codex', ''), /Resolve the intended workspace/);
});
test('dark is the first-run default and saved light survives reload', () => {
  const script = fs.readFileSync(path.join(__dirname, '../ui/theme.js'), 'utf8');
  const saved = new Map();
  const sandbox = { document: { documentElement: { dataset: {} } }, localStorage: { getItem: k => saved.get(k), setItem: (k, v) => saved.set(k, v) } };
  sandbox.window = sandbox;
  vm.runInNewContext(script, sandbox);
  assert.equal(sandbox.document.documentElement.dataset.theme, 'dark');
  sandbox.EffortTheme.set('light');
  vm.runInNewContext(script, sandbox);
  assert.equal(sandbox.document.documentElement.dataset.theme, 'light');
  sandbox.localStorage = { getItem() { throw Error('blocked'); }, setItem() { throw Error('blocked'); } };
  vm.runInNewContext(script, sandbox);
  assert.equal(sandbox.document.documentElement.dataset.theme, 'dark');
});
test('a handoff goes to its account where that is marked, else to its app', () => {
  const work = 'claude:aaaaaaaa-1111', home = 'claude:bbbbbbbb-2222';
  const places = [
    { id: `${home}@desktop`, provider: 'claude', place: 'desktop', account: home, name: 'Claude home', marked: true },
    { id: `${work}@cli`, provider: 'claude', place: 'cli', account: work, name: 'Claude work', marked: true },
    { id: `${home}@cli`, provider: 'claude', place: 'cli', account: home, name: 'Claude home', marked: false },
    { id: 'codex@desktop', provider: 'codex', place: 'desktop', account: null, name: 'Codex', marked: false },
    { id: 'codex@cli', provider: 'codex', place: 'cli', account: null, name: 'Codex', marked: false }];
  assert.equal(launch.primary(places, null).id, `${home}@desktop`);
  assert.equal(launch.primary(places, { provider: 'Codex' }).id, 'codex@desktop');
  assert.equal(launch.primary(places, { provider: 'Claude', account: work }).id, `${work}@cli`);
  assert.equal(launch.primary(places, { provider: 'Claude', account: home }).id, `${home}@desktop`);
  // An account that is marked nowhere falls back to its app, and the note says to check the sign-in.
  const stranger = { provider: 'Claude', account: 'claude:cccccccc-3333', name: 'spare' };
  assert.equal(launch.primary(places, stranger).id, `${home}@desktop`);
  assert.match(launch.targetNote(stranger, launch.primary(places, stranger)), /make sure the Claude app is signed in/);
  assert.match(launch.targetNote({ provider: 'Claude', account: work, name: 'work' }, places[1]), /Claude work · Terminal uses that account/);
  assert.equal(launch.label(places[0]), 'Claude home · Desktop');
  // Without a server list (an older server) the two desktop apps are still offered.
  assert.deepEqual([...launch.destinations(undefined).map(d => d.id)], ['claude@desktop', 'codex@desktop']);
  assert.equal(launch.destinations(places).length, places.length);
});
test('one desktop draft can ask for a session per effort, naming only IDs, folders and the short prompt', () => {
  const prompt = launch.dispatchPrompt([{ id: 'E-AAAAAAAAAA', folder }, { id: 'E-BBBBBBBBBB', folder: '/tmp/b' }]);
  assert.match(prompt, /start 2 separate sessions now/);
  assert.ok(prompt.includes(`1. E-AAAAAAAAAA in folder ${JSON.stringify(folder)}`));
  assert.ok(prompt.includes('2. E-BBBBBBBBBB in folder "/tmp/b"'));
  assert.match(prompt, /effort resume E-BBBBBBBBBB --json/);
  assert.match(prompt, /If you cannot start sessions from here, say so and do nothing else/);
  const url = new URL(launch.url('Claude', prompt, folder));
  assert.equal(url.searchParams.get('q'), prompt);
});
test('a handoff note names the account and its quota state', () => {
  assert.equal(launch.targetNote(null), '');
  const note = launch.targetNote({ provider: 'Claude', name: 'personal', state: 'exhausted' });
  assert.match(note, /names personal: make sure the Claude app is signed in to that account/);
  assert.match(note, /out of quota/);
  assert.doesNotMatch(launch.targetNote({ provider: 'Codex', name: null, state: 'ok' }), /quota|limit/);
  assert.match(launch.targetNote({ provider: 'Codex', name: null, state: 'ok', nearly_full: true }), /close to its usage limit/);
});
