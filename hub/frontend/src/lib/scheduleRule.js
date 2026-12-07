// Schedule builder helpers (internal design notes E10, R25–R30).
//
// The builder edits a calendar rule — the JSON the backend keeps in a
// trigger's config.rule (core/pipelines/rule.py) — or, in the "advanced"
// mode, a raw cron expression. Pure functions: form state ⇄ rule, a cron
// expression the builder can show as a rule, and a one-line summary.
import { pt, ptLocale } from './pipelinesI18n';

export const WEEKDAYS = ['MO', 'TU', 'WE', 'TH', 'FR', 'SA', 'SU'];
export const MODES = ['hourly', 'daily', 'weekly', 'monthly', 'cron'];
const WORKDAYS = ['MO', 'TU', 'WE', 'TH', 'FR'];

/** Localized short weekday name; 2024-01-01 was a Monday. */
export function weekdayName(code, style = 'short') {
  const i = WEEKDAYS.indexOf(code);
  if (i < 0) return code;
  try {
    return new Intl.DateTimeFormat(ptLocale(), { weekday: style, timeZone: 'UTC' }).format(new Date(Date.UTC(2024, 0, 1 + i)));
  } catch {
    return code;
  }
}

export function formatDate(iso) {
  if (!iso) return '';
  const [y, m, d] = iso.split('-').map(Number);
  try {
    return new Intl.DateTimeFormat(ptLocale(), { year: 'numeric', month: 'short', day: 'numeric', timeZone: 'UTC' })
      .format(new Date(Date.UTC(y, m - 1, d)));
  } catch {
    return iso;
  }
}

const pad = (n) => String(n).padStart(2, '0');

/** Builder state for a new schedule: weekdays at 09:00. */
export function defaultState() {
  return {
    mode: 'weekly',
    interval: 1,
    times: ['09:00'],
    minute: 0,
    windowOn: false,
    window: { from: '09:00', to: '18:00' },
    weekdays: [...WORKDAYS],
    monthlyKind: 'days',
    days: [1],
    nth: 1,
    nthWeekday: 'MO',
    start: '',
    endKind: 'never',
    until: '',
    count: 10,
    cron: '0 9 * * 1-5',
  };
}

/** Builder state from a saved rule (or null). */
export function stateFromRule(rule) {
  const s = defaultState();
  if (!rule) return s;
  const m = rule.monthly || {};
  return {
    ...s,
    mode: rule.freq,
    interval: rule.interval || 1,
    times: rule.times?.length ? [...rule.times] : s.times,
    minute: rule.minute ?? 0,
    windowOn: Boolean(rule.window),
    window: rule.window ? { ...rule.window } : s.window,
    weekdays: rule.weekdays ? [...rule.weekdays] : (rule.freq === 'weekly' ? s.weekdays : []),
    monthlyKind: m.last_workday ? 'last_workday' : m.nth ? 'nth' : 'days',
    days: m.days?.length ? [...m.days] : s.days,
    nth: m.nth || 1,
    nthWeekday: m.weekday || 'MO',
    start: rule.start || '',
    endKind: rule.count ? 'count' : rule.until ? 'until' : 'never',
    until: rule.until || '',
    count: rule.count || s.count,
  };
}

/** Builder state for an existing trigger: its rule, a cron the builder can
 *  show (saved back as a rule, R30), else the advanced mode. */
export function stateFromTrigger(trigger) {
  if (!trigger) return { ...defaultState(), weekdays: [...WORKDAYS] };
  if (trigger.rule) return { ...stateFromRule(trigger.rule), cron: '' };
  const rule = cronToRule(trigger.cron || '');
  if (rule) return { ...stateFromRule(rule), cron: trigger.cron };
  return { ...defaultState(), mode: 'cron', cron: trigger.cron || '' };
}

/** The request body part for the builder state: {cron} or {rule}. */
export function scheduleBody(s) {
  if (s.mode === 'cron') return { cron: s.cron };
  const rule = { freq: s.mode, interval: Number(s.interval) || 1 };
  if (s.mode === 'hourly') {
    rule.minute = Number(s.minute) || 0;
    if (s.windowOn) rule.window = { from: s.window.from, to: s.window.to };
  } else {
    rule.times = [...new Set(s.times.filter(Boolean))].sort();
  }
  if (s.mode !== 'monthly' && s.weekdays.length && (s.mode === 'weekly' || s.weekdays.length < 7)) {
    rule.weekdays = WEEKDAYS.filter(d => s.weekdays.includes(d));
  }
  if (s.mode === 'weekly' && !rule.weekdays) rule.weekdays = [];
  if (s.mode === 'monthly') {
    if (s.monthlyKind === 'last_workday') rule.monthly = { last_workday: true };
    else if (s.monthlyKind === 'nth') rule.monthly = { nth: Number(s.nth), weekday: s.nthWeekday };
    else rule.monthly = { days: [...s.days] };
  }
  if (s.start) rule.start = s.start;
  if (s.endKind === 'until' && s.until) rule.until = s.until;
  if (s.endKind === 'count') rule.count = Number(s.count) || 1;
  return { rule };
}

// ---------------------------------------------------------------------------
// cron → rule (only the shapes the builder can show)
// ---------------------------------------------------------------------------

const INT = /^\d+$/;

function cronWeekdays(field) {
  const out = new Set();
  for (const part of field.split(',')) {
    const range = part.split('-');
    if (range.length > 2 || !range.every(x => INT.test(x))) return null;
    const [a, b] = range.length === 2 ? range.map(Number) : [Number(range[0]), Number(range[0])];
    if (a > b || b > 7) return null;
    for (let d = a; d <= b; d += 1) out.add(WEEKDAYS[(d + 6) % 7]); // cron 0/7 = Sunday
  }
  return WEEKDAYS.filter(d => out.has(d));
}

/** A rule equal to *expr*, or null when the builder cannot show it. */
export function cronToRule(expr) {
  const f = String(expr || '').trim().split(/\s+/);
  if (f.length !== 5) return null;
  const [mi, h, dom, mon, dow] = f;
  if (!INT.test(mi) || Number(mi) > 59 || mon !== '*') return null;
  const minute = Number(mi);
  // M * * * *  /  M */N * * *
  if (dom === '*' && dow === '*' && (h === '*' || /^\*\/\d+$/.test(h))) {
    const n = h === '*' ? 1 : Number(h.slice(2));
    if (n < 1 || n > 23) return null;
    return { freq: 'hourly', interval: n, minute };
  }
  const hours = h.split(',');
  if (!hours.every(x => INT.test(x) && Number(x) <= 23)) return null;
  const times = hours.map(x => `${pad(Number(x))}:${pad(minute)}`).sort();
  if (dom === '*' && dow === '*') return { freq: 'daily', interval: 1, times };
  if (dom === '*') {
    const weekdays = cronWeekdays(dow);
    return weekdays?.length ? { freq: 'weekly', interval: 1, weekdays, times } : null;
  }
  if (dow === '*') {
    const days = dom.split(',');
    if (!days.every(x => INT.test(x) && Number(x) >= 1 && Number(x) <= 31)) return null;
    return { freq: 'monthly', interval: 1, monthly: { days: days.map(Number).sort((a, b) => a - b) }, times };
  }
  return null;
}

// ---------------------------------------------------------------------------
// summary
// ---------------------------------------------------------------------------

function list(items) {
  return items.join(', ');
}

function weekdaysText(days) {
  if (!days?.length) return '';
  const set = new Set(days);
  if (days.length === 7) return pt('ruleEveryDay');
  if (days.length === 5 && WORKDAYS.every(d => set.has(d))) return pt('ruleWeekdays');
  if (days.length === 2 && set.has('SA') && set.has('SU')) return pt('ruleWeekends');
  return list(WEEKDAYS.filter(d => set.has(d)).map(d => weekdayName(d)));
}

/** One line for a rule, e.g. "Every 2 weeks on Tue at 10:00 · until Jun 30, 2027". */
export function ruleSummary(rule) {
  if (!rule) return '';
  const n = Number(rule.interval) || 1;
  const parts = [];
  const unit = { hourly: 'Hour', daily: 'Day', weekly: 'Week', monthly: 'Month' }[rule.freq];
  parts.push(n === 1 ? pt(`ruleEvery${unit}`) : pt(`ruleEveryN${unit}s`, { n }));
  if (rule.freq === 'monthly') {
    const m = rule.monthly || {};
    if (m.last_workday) parts.push(pt('ruleOnLastWorkday'));
    else if (m.nth) {
      parts.push(pt('ruleOnNth', {
        nth: pt(m.nth === -1 ? 'ruleNthLast' : `ruleNth${m.nth}`),
        day: weekdayName(m.weekday, 'long'),
      }));
    } else if (m.days?.length) {
      parts.push(pt('ruleOnDays', { days: list(m.days.map(d => (d === -1 ? pt('ruleLastDay') : String(d)))) }));
    }
  } else if (rule.weekdays?.length) {
    parts.push(pt('ruleOn', { days: weekdaysText(rule.weekdays) }));
  }
  if (rule.freq === 'hourly') {
    parts.push(pt('ruleAtMinute', { m: pad(rule.minute ?? 0) }));
    if (rule.window) parts.push(pt('ruleBetween', { from: rule.window.from, to: rule.window.to }));
  } else if (rule.times?.length) {
    parts.push(pt('ruleAt', { times: list(rule.times) }));
  }
  let line = parts.join(' ');
  const tail = [];
  if (rule.start && (n > 1 || rule.start > todayIso())) tail.push(pt('ruleFrom', { date: formatDate(rule.start) }));
  if (rule.count) tail.push(pt('ruleCount', { n: rule.count, date: formatDate(rule.until) }));
  else if (rule.until) tail.push(pt('ruleUntil', { date: formatDate(rule.until) }));
  if (tail.length) line += ` · ${tail.join(' · ')}`;
  return line;
}

export function todayIso() {
  const d = new Date();
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

/** The schedule of a trigger in words (a rule) or as is (cron). */
export function triggerScheduleText(trigger) {
  return trigger?.rule ? ruleSummary(trigger.rule) : (trigger?.cron || '');
}
