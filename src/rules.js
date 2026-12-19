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

// Parents' own additions live in a separate JSON file, so the built-in list stays visible and updatable:
// { "keywords": { "<categoryId>": ["word", ...] }, "categories": { "<id>": { "label", "severity", "keywords": [] } } }
export function readCustom(customPath) {
  try {
    const c = JSON.parse(fs.readFileSync(customPath, 'utf8'));
    return { keywords: c.keywords || {}, categories: c.categories || {} };
  } catch { return { keywords: {}, categories: {} }; }
}

export function mergeRules(doc, custom) {
  const out = { ...doc, categories: {} };
  for (const [id, c] of Object.entries(doc.categories || {})) {
    out.categories[id] = { ...c, keywords: [...(c.keywords || []), ...(custom.keywords[id] || [])] };
  }
  for (const [id, c] of Object.entries(custom.categories || {})) {
    if (out.categories[id]) continue;
    out.categories[id] = { label: c.label || id, severity: c.severity || 'medium', keywords: c.keywords || [] };
  }
  return out;
}

// A view of the rules for the page: what is built in and what the parent added.
export function describeRules(doc, custom) {
  const cats = Object.entries(doc.categories || {}).map(([id, c]) => ({
    id, label: c.label || id, severity: c.severity || 'medium', custom: false,
    keywords: [...(c.keywords || []).map((kw) => ({ kw: String(kw), custom: false })),
      ...(custom.keywords[id] || []).map((kw) => ({ kw, custom: true }))],
  }));
  for (const [id, c] of Object.entries(custom.categories || {})) {
    if (doc.categories?.[id]) continue;
    cats.push({ id, label: c.label || id, severity: c.severity || 'medium', custom: true,
      keywords: (c.keywords || []).map((kw) => ({ kw, custom: true })) });
  }
  return { categories: cats, newContactSeverity: doc.new_contact_severity || 'low' };
}

export function loadRules(paths, customPath = null) {
  for (const p of paths) {
    if (p && fs.existsSync(p)) {
      const doc = yamlLoad(fs.readFileSync(p, 'utf8'));
      const custom = customPath ? readCustom(customPath) : { keywords: {}, categories: {} };
      return { path: p, doc, custom, rules: compileRules(mergeRules(doc, custom)) };
    }
  }
  throw new Error(`no rules file found in ${paths.join(', ')}`);
}

const SEV = ['low', 'medium', 'high'];
const cleanKw = (k) => String(k || '').replace(/\s+/g, ' ').trim().slice(0, 60);
const slug = (s) => normalize(s).replace(/[^a-z0-9\u0590-\u05ff]+/g, '_').replace(/^_|_$/g, '').slice(0, 40);

/**
 * Apply one parent edit to the custom file. op:
 *  { action: 'add_keyword', category, keyword }
 *  { action: 'remove_keyword', category, keyword }   (only parent-added ones)
 *  { action: 'add_category', label, severity, keywords: [] }
 *  { action: 'remove_category', category }           (only parent-added ones)
 */
export function editCustom(customPath, doc, op) {
  const c = readCustom(customPath);
  const builtin = doc.categories || {};
  const exists = (id) => !!builtin[id] || !!c.categories[id];
  if (op.action === 'add_keyword' || op.action === 'remove_keyword') {
    const id = String(op.category || '');
    if (!exists(id)) throw new Error('unknown category');
    const kw = cleanKw(op.keyword);
    if (!kw) throw new Error('empty keyword');
    const list = builtin[id] ? (c.keywords[id] ||= []) : c.categories[id].keywords;
    const has = list.some((k) => normalize(k) === normalize(kw));
    if (op.action === 'add_keyword') {
      const inBuiltin = (builtin[id]?.keywords || []).some((k) => normalize(k) === normalize(kw));
      if (has || inBuiltin) throw new Error('already in the list');
      list.push(kw);
    } else {
      if (!has) throw new Error('only words you added can be removed');
      const i = list.findIndex((k) => normalize(k) === normalize(kw));
      list.splice(i, 1);
      if (builtin[id] && !list.length) delete c.keywords[id];
    }
  } else if (op.action === 'add_category') {
    const label = cleanKw(op.label);
    if (!label) throw new Error('name is required');
    const severity = SEV.includes(op.severity) ? op.severity : 'medium';
    const id = 'my_' + (slug(label) || Date.now().toString(36));
    if (exists(id)) throw new Error('a category with that name exists');
    const keywords = [...new Set((op.keywords || []).map(cleanKw).filter(Boolean))];
    c.categories[id] = { label, severity, keywords };
  } else if (op.action === 'remove_category') {
    const id = String(op.category || '');
    if (!c.categories[id]) throw new Error('only categories you added can be removed');
    delete c.categories[id];
  } else {
    throw new Error('unknown action');
  }
  fs.writeFileSync(customPath + '.tmp', JSON.stringify(c, null, 2));
  fs.renameSync(customPath + '.tmp', customPath);
  return c;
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
