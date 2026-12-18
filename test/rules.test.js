import { test } from 'node:test';
import assert from 'node:assert/strict';
import path from 'node:path';
import { loadRules, evaluate } from '../src/rules.js';

const { rules } = loadRules([path.resolve('rules.yml')]);

test('self-harm English is high', () => {
  const r = evaluate(rules, 'sometimes I want to die honestly');
  assert.equal(r.alert, true); assert.equal(r.severity, 'high');
});
test('Hebrew meetup is caught', () => {
  const r = evaluate(rules, 'בואי ניפגש מחר, אל תספרי להורים');
  assert.equal(r.alert, true); assert.ok(r.hits.some((h) => h.id === 'meetup'));
});
test('whole-word: "fatal" is not "fat"', () => {
  assert.equal(evaluate(rules, 'that was a fatal error in the game').alert, false);
});
test('normal chat is quiet', () => {
  assert.equal(evaluate(rules, 'are we doing homework at 5?').alert, false);
});
test('one low alone is quiet, low + new contact alerts', () => {
  assert.equal(evaluate(rules, 'what is your password').alert, false);
  assert.equal(evaluate(rules, 'what is your password', { newContact: true }).alert, true);
});
test('new contact alone is quiet', () => {
  assert.equal(evaluate(rules, 'hi', { newContact: true }).alert, false);
});
