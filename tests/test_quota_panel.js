'use strict';
const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const source = require('node:fs').readFileSync(require('node:path').join(__dirname, '../ui/app.js'), 'utf8');

test('quota dialog renders account rows, launch status and optional content as DOM nodes', async () => {
  class Element {
    constructor() { this.text = ''; }
    append(item) { this.text += item instanceof Element ? item.text : String(item); }
    replaceChildren(...nodes) { this.text = ''; for (const node of nodes) this.append(node); }
    setAttribute() {}
  }
  const body = new Element();
  const data = {accounts:[], automatic:{enabled:true, configured:['a'], ready:['a'], recent:[]}};
  const ctx = {Node: Element, document:{createTextNode: String, createElement: () => new Element()}, $: () => body, api: async () => data, dateLabel: () => 'today'};
  vm.runInNewContext(source.slice(source.indexOf('function el('),source.indexOf('function icon(')) +
    source.slice(source.indexOf('function replace('),source.indexOf('\n', source.indexOf('function replace('))) +
    source.slice(source.indexOf('async function loadQuota('),source.indexOf("$('#open-quota').addEventListener")), ctx);
  await ctx.loadQuota();
  assert.match(body.text, /Waiting for the first usage report/);
  assert.doesNotMatch(body.text, /null|object Object/);
  data.accounts.push({name:'Claude', account:'a', source:'Desktop', windows:[{name:'5h', used_percent:23}]});
  data.automatic.recent.push({effort:'E-123',state:'Claimed'});
  await ctx.loadQuota();
  for (const text of ['Claude', '23% used', 'CLI signed in', 'E-123', 'Claimed']) assert.ok(body.text.includes(text), body.text);
});
