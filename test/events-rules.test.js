import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

process.env.DATA_DIR = fs.mkdtempSync(path.join(os.tmpdir(), 'kg-ev-'));
delete process.env.TELEGRAM_BOT_TOKEN;
const { notify, listEvents, clearEvents, resetEventsForTest } = await import('../src/events.js');
const { loadRules, editCustom, describeRules, evaluate } = await import('../src/rules.js');

const quiet = () => { const o = console.log; console.log = () => {}; return () => (console.log = o); };

test('events are kept, listed newest first, filtered and survive a restart', async () => {
  const done = quiet();
  await notify({ kind: 'alert', kid: { id: 'noa', name: 'Noa' }, title: 'a1', severity: 'high' });
  await notify({ kind: 'summary', kid: { id: 'ido', name: 'Ido' }, title: 's1' });
  const r = await notify({ kind: 'alert', kid: { id: 'noa', name: 'Noa' }, title: 'a2', severity: 'medium' });
  done();
  assert.equal(r.telegram, false); // no Telegram: page only
  assert.deepEqual(listEvents().map((e) => e.title), ['a2', 's1', 'a1']);
  assert.deepEqual(listEvents({ kid: 'noa' }).map((e) => e.title), ['a2', 'a1']);
  assert.deepEqual(listEvents({ kind: 'summary' }).map((e) => e.title), ['s1']);
  resetEventsForTest();
  assert.equal(listEvents().length, 3);
  clearEvents();
  resetEventsForTest();
  assert.equal(listEvents().length, 0);
});

test('parents can add words and categories; built-in words stay', () => {
  const custom = path.join(process.env.DATA_DIR, 'rules-custom.json');
  const base = [path.resolve('rules.yml')];
  let r = loadRules(base, custom);
  assert.equal(evaluate(r.rules, 'lets go to the casino').alert, false);
  editCustom(custom, r.doc, { action: 'add_keyword', category: 'drugs', keyword: 'casino' });
  editCustom(custom, r.doc, { action: 'add_category', label: 'Gambling', severity: 'high', keywords: ['poker', 'הימורים'] });
  r = loadRules(base, custom);
  assert.equal(evaluate(r.rules, 'lets go to the casino').alert, true);
  const g = evaluate(r.rules, 'יש לי אתר הימורים');
  assert.equal(g.severity, 'high');
  const view = describeRules(r.doc, r.custom);
  const drugs = view.categories.find((c) => c.id === 'drugs');
  assert.ok(drugs.keywords.find((k) => k.kw === 'casino').custom);
  assert.ok(drugs.keywords.find((k) => k.kw === 'weed' && !k.custom));
  assert.ok(view.categories.find((c) => c.label === 'Gambling' && c.custom));
  assert.throws(() => editCustom(custom, r.doc, { action: 'add_keyword', category: 'drugs', keyword: 'WEED' }), /already/);
  assert.throws(() => editCustom(custom, r.doc, { action: 'remove_keyword', category: 'drugs', keyword: 'weed' }), /only words you added/);
  editCustom(custom, r.doc, { action: 'remove_keyword', category: 'drugs', keyword: 'casino' });
  editCustom(custom, r.doc, { action: 'remove_category', category: view.categories.find((c) => c.custom).id });
  r = loadRules(base, custom);
  assert.equal(evaluate(r.rules, 'lets go to the casino').alert, false);
  assert.equal(describeRules(r.doc, r.custom).categories.some((c) => c.custom), false);
});
