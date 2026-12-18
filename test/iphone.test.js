import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

process.env.DATA_DIR = fs.mkdtempSync(path.join(os.tmpdir(), 'kg-ios-'));
process.env.PYTHON = 'python3';
process.env.IOS_SCRIPT = path.resolve('test/fake_ios.py');
process.env.TZ = 'Asia/Jerusalem';
delete process.env.TELEGRAM_BOT_TOKEN;
const { loadRules } = await import('../src/rules.js');
const { IphoneSource } = await import('../src/iphone.js');
const { rules } = loadRules([path.resolve('rules.yml')]);

function capture() {
  const out = []; const orig = console.log;
  console.log = (...a) => { if (a[0] === '[alert:no-telegram]') out.push(a[1]); };
  return { out, done: () => (console.log = orig) };
}

test('scan feeds messages through rules and sends alerts + summary', async () => {
  const p = new IphoneSource({ id: 'guy', name: 'Guy', host: '192.168.30.50' }, () => rules);
  const c = capture();
  const r = await p.scan();
  c.done();
  assert.equal(r.ok, true);
  assert.equal(r.alerts, 2); // bullying in group + stranger asking password
  assert.ok(c.out.some((t) => /Bullying/.test(t) && /Class 7B/.test(t) && /Sent:/.test(t)));
  assert.ok(c.out.some((t) => /New contact/.test(t)));
  assert.ok(c.out.some((t) => /scan done. 3 new messages, 2 alerts/.test(t)));
  assert.equal(p.status().last.ok, true);
});

test('failed pair reports the error and frees the source', async () => {
  const p = new IphoneSource({ id: 'noa', name: 'Noa', host: '' }, () => rules);
  const r = await p.pair();
  assert.equal(r.ok, false);
  assert.match(p.status().last.text, /No iPhone on USB/);
  assert.equal(p.status().state, 'not_paired');
  assert.equal((await p.scan()).error, 'No IP set for this iPhone in IPHONES');
});

test('nightly tick fires once at scan time, only when paired', async () => {
  const p = new IphoneSource({ id: 'kid', name: 'Kid', host: '1.2.3.4' }, () => rules);
  let calls = 0; p.scan = async () => { calls++; return { ok: true }; };
  const at = new Date(); at.setHours(2, 30, 0, 0);
  p.tick(at); assert.equal(calls, 0); // not paired
  fs.mkdirSync(p.dir, { recursive: true });
  fs.writeFileSync(path.join(p.dir, 'state.json'), JSON.stringify({ udid: 'X', ios: '18.2' }));
  p.tick(at); p.tick(at); assert.equal(calls, 1);
});
