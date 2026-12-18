import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

process.env.DATA_DIR = fs.mkdtempSync(path.join(os.tmpdir(), 'kg-'));
delete process.env.TELEGRAM_BOT_TOKEN;
const { loadRules } = await import('../src/rules.js');
const { WhatsAppLink, extractText } = await import('../src/whatsapp-link.js');
const { rules } = loadRules([path.resolve('rules.yml')]);

function session() {
  const s = new WhatsAppLink({ id: 'noa', name: 'Noa' }, () => rules);
  s.sock = { groupMetadata: async () => ({ subject: 'Class 7B' }) };
  return s;
}
function capture() {
  const out = []; const orig = console.log;
  console.log = (...a) => { if (a[0] === '[alert:no-telegram]') out.push(a[1]); };
  return { out, done: () => (console.log = orig) };
}
const msg = (jid, text, extra = {}) => ({ key: { remoteJid: jid, fromMe: false, ...extra.key }, pushName: extra.pushName || 'Dan', message: { conversation: text } });

test('extractText reads captions and extended text', () => {
  assert.equal(extractText({ extendedTextMessage: { text: 'hi' } }), 'hi');
  assert.equal(extractText({ imageMessage: { caption: 'pic' } }), 'pic');
});

test('group bullying alerts with kid + group name', async () => {
  const s = session(); const c = capture();
  await s.onMessage(msg('123@g.us', 'everyone hates you', { pushName: 'Tom' }));
  c.done();
  assert.equal(c.out.length, 1);
  assert.match(c.out[0], /Noa: Bullying/); assert.match(c.out[0], /Class 7B \(group\)/);
});

test('kid own self-harm message alerts', async () => {
  const s = session(); const c = capture();
  await s.onMessage(msg('555@s.whatsapp.net', 'אני רוצה למות', { key: { fromMe: true } }));
  c.done();
  assert.equal(c.out.length, 1); assert.match(c.out[0], /Noa wrote/);
});

test('cooldown stops repeats in the same chat', async () => {
  const s = session(); const c = capture();
  await s.onMessage(msg('123@g.us', 'loser'));
  await s.onMessage(msg('123@g.us', 'loser!!'));
  c.done();
  assert.equal(c.out.length, 1);
});

test('stranger asking for password alerts, known contact does not', async () => {
  const s = session(); s.proc.addKnown('777@s.whatsapp.net'); const c = capture();
  await s.onMessage(msg('777@s.whatsapp.net', 'what is your password'));
  await s.onMessage(msg('999@s.whatsapp.net', 'what is your password'));
  c.done();
  assert.equal(c.out.length, 1); assert.match(c.out[0], /New contact/);
});

test('normal chat and status updates are quiet, nothing logged by default', async () => {
  const s = session(); const c = capture();
  await s.onMessage(msg('777@s.whatsapp.net', 'homework at 5?'));
  await s.onMessage(msg('status@broadcast', 'want to die lol'));
  c.done();
  assert.equal(c.out.length, 0);
  assert.equal(fs.readdirSync(s.dir).filter((f) => f.startsWith('log-')).length, 0);
});
