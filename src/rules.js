import fs from 'node:fs';
import { load as yamlLoad } from 'js-yaml';

const RANK = { low: 1, medium: 2, high: 3 };

const escapeRe = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');

export function normalize(text) {
  return String(text || '')
    .toLowerCase()
    .replace(/[\u0591-\u05C7]/g, '') // Hebrew niqqud
    .replace(/[’`]/g, "'")
    .replace(/\s+/g, ' ')
    .trim();
}

export function compileRules(doc) {
  const cats = [];
  for (const [id, c] of Object.entries(doc.categories || {})) {
    const matchers = (c.keywords || []).map((kw) => {
      const k = normalize(kw);
      // ASCII keyword: whole word. Non-ASCII (Hebrew etc.): substring.
      const re = /^[\x00-\x7F]+$/.test(k)
        ? new RegExp(`(^|[^a-z0-9])${escapeRe(k)}($|[^a-z0-9])`)
        : new RegExp(escapeRe(k));
      return { kw, re };
    });
    cats.push({ id, label: c.label || id, severity: c.severity || 'medium', matchers });
  }
  return { cats, newContactSeverity: doc.new_contact_severity || 'low' };
}

export function loadRules(paths) {
  for (const p of paths) {
    if (p && fs.existsSync(p)) return { path: p, rules: compileRules(yamlLoad(fs.readFileSync(p, 'utf8'))) };
  }
  throw new Error(`no rules file found in ${paths.join(', ')}`);
}

/**
 * Returns { alert, severity, hits: [{id,label,severity,kw}] }.
 * Alert if: any high, any medium, or two+ low (new contact counts as low).
 */
export function evaluate(rules, text, { newContact = false } = {}) {
  const t = normalize(text);
  const hits = [];
  if (t) {
    for (const c of rules.cats) {
      const m = c.matchers.find((x) => x.re.test(t));
      if (m) hits.push({ id: c.id, label: c.label, severity: c.severity, kw: m.kw });
    }
  }
  if (newContact) hits.push({ id: 'new_contact', label: 'New contact', severity: rules.newContactSeverity, kw: null });
  const max = hits.reduce((a, h) => Math.max(a, RANK[h.severity] || 0), 0);
  const lows = hits.filter((h) => h.severity === 'low').length;
  const alert = max >= RANK.medium || lows >= 2;
  const severity = Object.keys(RANK).find((k) => RANK[k] === max) || null;
  return { alert, severity, hits };
}
