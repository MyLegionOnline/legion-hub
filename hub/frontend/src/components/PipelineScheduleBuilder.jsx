/* Schedule builder (internal design notes E10, R25–R30).
 *
 * A mode picker — every N hours, every day, on days of the week, monthly,
 * cron (advanced) — with only the fields of the mode below it. Edits the
 * builder state of lib/scheduleRule.js; the form turns it into {rule} or
 * {cron} and previews the next runs on the server.
 */
import { Plus, X } from 'lucide-react';
import { pt } from '../lib/pipelinesI18n';
import { inputCls, inputStyle } from '../lib/pipelineUi';
import { MODES, WEEKDAYS, weekdayName } from '../lib/scheduleRule';

const PRESETS = [
  { id: 'hourly', cron: '0 * * * *' },
  { id: 'daily', cron: '0 9 * * *' },
  { id: 'weekdays', cron: '0 9 * * 1-5' },
  { id: 'weekly', cron: '0 9 * * 1' },
];
const MAX_INTERVAL = { hourly: 23, daily: 366, weekly: 52, monthly: 12 };
const labelCls = 'block text-[11px] font-medium mb-1';
const labelStyle = { color: 'var(--text-secondary)' };
const hintStyle = { color: 'var(--text-muted)' };

function Chip({ on, onClick, children, label }) {
  return (
    <button type="button" onClick={onClick} aria-pressed={on} aria-label={label}
      className="text-[11px] min-w-[2.25rem] px-2 py-1 rounded-full"
      style={{
        border: `1px solid ${on ? 'var(--accent)' : 'var(--border)'}`,
        background: on ? 'var(--accent)' : 'transparent',
        color: on ? '#fff' : 'var(--text-secondary)',
      }}>
      {children}
    </button>
  );
}

const toggled = (list, x) => (list.includes(x) ? list.filter(v => v !== x) : [...list, x]);

function WeekdayPicker({ value, onToggle, label }) {
  const toggle = onToggle;
  return (
    <div role="group" aria-label={label} className="flex flex-wrap gap-1" data-testid="schedule-weekdays">
      {WEEKDAYS.map(d => (
        <Chip key={d} on={value.includes(d)} onClick={() => toggle(d)} label={weekdayName(d, 'long')}>{weekdayName(d)}</Chip>
      ))}
    </div>
  );
}

function TimesEditor({ times, onChange }) {
  const set = (i, v) => onChange(times.map((t, j) => (j === i ? v : t)));
  return (
    <div className="flex flex-wrap items-center gap-1.5" data-testid="schedule-times">
      {times.map((t, i) => (
        // eslint-disable-next-line react/no-array-index-key
        <span key={i} className="flex items-center gap-0.5">
          <input type="time" value={t} onChange={(e) => set(i, e.target.value)} aria-label={`${pt('scheduleTimes')} ${i + 1}`}
            className={`${inputCls} !w-auto`} style={inputStyle} />
          {times.length > 1 && (
            <button type="button" aria-label={pt('scheduleRemoveTime', { t })} onClick={() => onChange(times.filter((_, j) => j !== i))}
              style={{ color: 'var(--text-muted)' }}><X size={12} /></button>
          )}
        </span>
      ))}
      {times.length < 24 && (
        <button type="button" onClick={() => onChange([...times, times[times.length - 1] || '09:00'])}
          className="text-[11px] px-2 py-1 rounded-lg flex items-center gap-1" style={{ color: 'var(--text-secondary)', background: 'var(--bg-hover)' }}>
          <Plus size={11} /> {pt('scheduleAddTime')}
        </button>
      )}
    </div>
  );
}

function MonthDays({ value, onToggle }) {
  const toggle = onToggle;
  return (
    <div className="grid grid-cols-8 gap-1 max-w-xs" role="group" aria-label={pt('scheduleMonthDays')} data-testid="schedule-month-days">
      {Array.from({ length: 31 }, (_, i) => i + 1).map(d => (
        <Chip key={d} on={value.includes(d)} onClick={() => toggle(d)} label={String(d)}>{d}</Chip>
      ))}
      <Chip on={value.includes(-1)} onClick={() => toggle(-1)} label={pt('scheduleMonthLast')}>{pt('scheduleMonthLast')}</Chip>
    </div>
  );
}

export default function ScheduleBuilder({ state, setState }) {
  const s = state;
  const set = (patch) => setState(prev => ({ ...prev, ...patch }));
  // Updaters, so quick clicks in a row each see the last state.
  const toggleWeekday = (d) => setState(prev => ({ ...prev, weekdays: toggled(prev.weekdays, d) }));
  const toggleDay = (d) => setState(prev => ({
    ...prev, days: toggled(prev.days, d).sort((a, b) => (a === -1) - (b === -1) || a - b),
  }));
  const mode = s.mode;

  if (mode === 'cron') {
    return (
      <div className="flex flex-col gap-2">
        <ModePicker mode={mode} set={set} />
        <div>
          <label className={labelCls} style={labelStyle} htmlFor="pipeline-trigger-cron">{pt('scheduleCron')}</label>
          <input id="pipeline-trigger-cron" value={s.cron} onChange={(e) => set({ cron: e.target.value })} maxLength={200}
            className={`${inputCls} font-mono`} style={inputStyle} placeholder="0 9 * * 1-5" />
          <p className="text-[10px] mt-1" style={hintStyle}>{pt('scheduleCronHint')}</p>
          <div className="flex flex-wrap gap-1 mt-1">
            {PRESETS.map(p => (
              <button type="button" key={p.id} onClick={() => set({ cron: p.cron })} className="text-[10px] px-2 py-0.5 rounded-full"
                style={{ border: '1px solid var(--border)', color: s.cron === p.cron ? 'var(--accent)' : 'var(--text-secondary)' }}>
                {pt(`schedulePreset_${p.id}`)}
              </button>
            ))}
          </div>
        </div>
      </div>
    );
  }

  return (
    <div className="flex flex-col gap-3" data-testid="schedule-builder">
      <ModePicker mode={mode} set={set} />

      <div className="flex items-center gap-1.5 text-xs" style={labelStyle}>
        <label htmlFor="schedule-interval">{pt('scheduleEvery')}</label>
        <input id="schedule-interval" type="number" min={1} max={MAX_INTERVAL[mode]} value={s.interval}
          onChange={(e) => set({ interval: e.target.value })} className={`${inputCls} !w-16`} style={inputStyle} />
        <span>{pt(`scheduleUnit_${mode}`)}</span>
      </div>

      {mode === 'hourly' && (
        <div className="flex flex-col gap-2">
          <div className="flex items-center gap-1.5 text-xs" style={labelStyle}>
            <label htmlFor="schedule-minute">{pt('scheduleMinute')}</label>
            <input id="schedule-minute" type="number" min={0} max={59} value={s.minute}
              onChange={(e) => set({ minute: e.target.value })} className={`${inputCls} !w-16`} style={inputStyle} />
          </div>
          <div className="flex flex-wrap items-center gap-1.5 text-xs" style={labelStyle}>
            <label className="flex items-center gap-1 cursor-pointer">
              <input type="checkbox" checked={s.windowOn} onChange={(e) => set({ windowOn: e.target.checked })} />
              {pt('scheduleWindow')}
            </label>
            <input type="time" aria-label={`${pt('scheduleWindow')} from`} value={s.window.from} disabled={!s.windowOn}
              onChange={(e) => set({ window: { ...s.window, from: e.target.value } })} className={`${inputCls} !w-auto`} style={inputStyle} />
            <span>{pt('scheduleWindowAnd')}</span>
            <input type="time" aria-label={`${pt('scheduleWindow')} to`} value={s.window.to} disabled={!s.windowOn}
              onChange={(e) => set({ window: { ...s.window, to: e.target.value } })} className={`${inputCls} !w-auto`} style={inputStyle} />
          </div>
        </div>
      )}

      {mode === 'weekly' && (
        <div>
          <p className={labelCls} style={labelStyle}>{pt('scheduleWeekdays')}</p>
          <WeekdayPicker value={s.weekdays} onToggle={toggleWeekday} label={pt('scheduleWeekdays')} />
        </div>
      )}
      {(mode === 'hourly' || mode === 'daily') && (
        <div>
          <p className={labelCls} style={labelStyle}>{pt('scheduleWeekdaysAny')}</p>
          <WeekdayPicker value={s.weekdays} onToggle={toggleWeekday} label={pt('scheduleWeekdays')} />
        </div>
      )}

      {mode === 'monthly' && (
        <div className="flex flex-col gap-2">
          <div className="flex flex-wrap gap-3 text-xs" role="radiogroup" style={labelStyle}>
            {['days', 'nth', 'last_workday'].map(k => (
              <label key={k} className="flex items-center gap-1 cursor-pointer">
                <input type="radio" name="schedule-monthly" checked={s.monthlyKind === k} onChange={() => set({ monthlyKind: k })} />
                {pt(`scheduleMonthly_${k}`)}
              </label>
            ))}
          </div>
          {s.monthlyKind === 'days' && (
            <>
              <MonthDays value={s.days} onToggle={toggleDay} />
              <p className="text-[10px]" style={hintStyle}>{pt('scheduleMonthDaysHint')}</p>
            </>
          )}
          {s.monthlyKind === 'nth' && (
            <div className="flex items-center gap-1.5">
              <select aria-label={pt('scheduleNthWhich')} value={s.nth} onChange={(e) => set({ nth: Number(e.target.value) })}
                className={`${inputCls} !w-auto`} style={inputStyle}>
                {[1, 2, 3, 4, -1].map(n => <option key={n} value={n}>{pt(n === -1 ? 'ruleNthLast' : `ruleNth${n}`)}</option>)}
              </select>
              <select aria-label={pt('scheduleWeekdays')} value={s.nthWeekday} onChange={(e) => set({ nthWeekday: e.target.value })}
                className={`${inputCls} !w-auto`} style={inputStyle}>
                {WEEKDAYS.map(d => <option key={d} value={d}>{weekdayName(d, 'long')}</option>)}
              </select>
            </div>
          )}
        </div>
      )}

      {mode !== 'hourly' && (
        <div>
          <p className={labelCls} style={labelStyle}>{pt('scheduleTimes')}</p>
          <TimesEditor times={s.times} onChange={(times) => set({ times })} />
        </div>
      )}

      <div className="flex flex-wrap gap-4">
        <div>
          <label className={labelCls} style={labelStyle} htmlFor="schedule-start">{pt('scheduleStart')}</label>
          <input id="schedule-start" type="date" value={s.start} onChange={(e) => set({ start: e.target.value })}
            className={`${inputCls} !w-auto`} style={inputStyle} />
          <p className="text-[10px] mt-1 max-w-[16rem]" style={hintStyle}>{pt('scheduleStartHint')}</p>
        </div>
        <div>
          <p className={labelCls} style={labelStyle}>{pt('scheduleEnd')}</p>
          <div className="flex flex-col gap-1 text-xs" role="radiogroup" aria-label={pt('scheduleEnd')} style={labelStyle}>
            <label className="flex items-center gap-1 cursor-pointer">
              <input type="radio" name="schedule-end" checked={s.endKind === 'never'} onChange={() => set({ endKind: 'never' })} />
              {pt('scheduleEnd_never')}
            </label>
            <div className="flex items-center gap-1">
              <label className="flex items-center gap-1 cursor-pointer">
                <input type="radio" name="schedule-end" checked={s.endKind === 'until'} onChange={() => set({ endKind: 'until' })} />
                {pt('scheduleEnd_until')}
              </label>
              <input type="date" aria-label={pt('scheduleEndDate')} value={s.until} disabled={s.endKind !== 'until'}
                onChange={(e) => set({ until: e.target.value })} className={`${inputCls} !w-auto ml-1`} style={inputStyle} />
            </div>
            <div className="flex items-center gap-1">
              <label className="flex items-center gap-1 cursor-pointer">
                <input type="radio" name="schedule-end" checked={s.endKind === 'count'} onChange={() => set({ endKind: 'count' })} />
                {pt('scheduleEnd_count')}
              </label>
              <input type="number" min={1} max={1000} aria-label={pt('scheduleEndCount')} value={s.count} disabled={s.endKind !== 'count'}
                onChange={(e) => set({ count: e.target.value })} className={`${inputCls} !w-20 ml-1`} style={inputStyle} />
              <span aria-hidden="true">{pt('scheduleEndRuns')}</span>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
}

function ModePicker({ mode, set }) {
  return (
    <div>
      <label className={labelCls} style={labelStyle} htmlFor="schedule-mode">{pt('scheduleMode')}</label>
      <select id="schedule-mode" value={mode} onChange={(e) => set({ mode: e.target.value })}
        className={`${inputCls} !w-auto`} style={inputStyle}>
        {MODES.map(m => <option key={m} value={m}>{pt(`scheduleMode_${m}`)}</option>)}
      </select>
    </div>
  );
}
