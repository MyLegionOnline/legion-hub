/* Filter and input-map helpers shared by webhooks (internal design notes
 * E9) and chain triggers (internal design notes E4).
 */
import { pt } from './pipelinesI18n';

/** A trigger that starts a pipeline after another one of the room ends. */
export const CHAIN_TYPE = 'pipeline_finished';
/** The end statuses a chain trigger may listen to (R2), in display order. */
export const CHAIN_STATUSES = ['succeeded', 'partial', 'failed', 'cancelled'];

/** "42" → 42, "true" → true, "x" → "x": the value a person types in a filter. */
function parseLiteral(text) {
  const t = text.trim();
  if (t === '') return '';
  try {
    const v = JSON.parse(t);
    if (v === null || ['number', 'boolean', 'string'].includes(typeof v)) return v;
  } catch { /* plain text */ }
  return t;
}

export function literalText(value) {
  if (value === null) return 'null';
  if (typeof value === 'string') return value;
  return JSON.stringify(value);
}

export function filterToRow(f) {
  if (f.op === 'in') return { path: f.path, op: 'in', value: (f.value || []).map(literalText).join(', ') };
  if (f.op === 'exists') return { path: f.path, op: 'exists', value: f.value === false ? 'false' : 'true' };
  return { path: f.path, op: f.op, value: f.op === 'regex' ? f.value : literalText(f.value) };
}

function rowToFilter(r) {
  if (r.op === 'in') return { path: r.path.trim(), op: 'in', value: r.value.split(',').map(parseLiteral).filter(v => v !== '') };
  if (r.op === 'exists') return { path: r.path.trim(), op: 'exists', value: r.value !== 'false' };
  if (r.op === 'regex') return { path: r.path.trim(), op: 'regex', value: r.value };
  return { path: r.path.trim(), op: 'eq', value: parseLiteral(r.value) };
}

/** The filter rows as the API takes them (rows without a path dropped). */
export function rowsToFilters(rows) {
  return rows.filter(r => r.path.trim()).map(rowToFilter);
}

export function mapToRows(map) {
  return Object.entries(map || {}).map(([field, path]) => ({ field, path }));
}

/** The map rows as the API takes them (rows without a field dropped). */
export function rowsToMap(rows) {
  const out = {};
  for (const r of rows) if (r.field.trim()) out[r.field.trim()] = r.path.trim();
  return out;
}

/** One line per filter, for the trigger lists. */
export function filterText(f) {
  if (f.op === 'exists') return `${f.path} ${f.value === false ? pt('webhookExistsNo') : pt('webhookExistsYes')}`;
  if (f.op === 'in') return `${f.path} ∈ [${(f.value || []).map(literalText).join(', ')}]`;
  if (f.op === 'regex') return `${f.path} ~ /${f.value}/`;
  return `${f.path} = ${literalText(f.value)}`;
}

export function mapText(map) {
  return Object.entries(map || {}).map(([k, v]) => `${k} ← ${v}`).join(', ');
}
