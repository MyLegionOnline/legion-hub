/* Pipeline schedules (internal design notes E8, E10, R17, R18, R20, R25–R30).
 *
 * A cron trigger: a calendar rule built in the schedule builder, or a
 * five-field cron expression (advanced), read in the time zone of the person
 * who saved it (their Hub setting), the input of its runs, on/off. The list
 * shows the schedule in words and the next fires; the form previews them
 * while the schedule is edited.
 * Webhook triggers (E9) are listed below the schedules (PipelineWebhooks.jsx),
 * chain triggers ("after another pipeline") below them (PipelineChains.jsx).
 */
import { useEffect, useMemo, useState } from 'react';
import { Clock, Loader2, Plus, Trash2, Pencil, X } from 'lucide-react';
import { pipelinesRequest, responseErrors } from '../api/pipelines';
import { pt } from '../lib/pipelinesI18n';
import { inputFormFields, inputToForm, formToInput } from '../lib/pipelineSpec';
import { InputFields } from './PipelineRuns';
import { WebhookList } from './PipelineWebhooks';
import { ChainList } from './PipelineChains';
import { CHAIN_TYPE } from '../lib/triggerFields';
import ScheduleBuilder from './PipelineScheduleBuilder';
import { ruleSummary, scheduleBody, stateFromTrigger } from '../lib/scheduleRule';

/** A UTC instant shown as wall time in *tz*. */
function fireTime(iso, tz) {
  if (!iso) return '';
  try {
    return new Date(iso).toLocaleString(undefined, {
      timeZone: tz || 'UTC', weekday: 'short', year: 'numeric', month: 'short', day: 'numeric',
      hour: '2-digit', minute: '2-digit',
    });
  } catch {
    return new Date(iso).toLocaleString();
  }
}

function useSchedulePreview(room, token, body) {
  const [preview, setPreview] = useState(null); // {ok, error, timezone, next_fires, rule}
  const key = JSON.stringify(body);
  useEffect(() => {
    const current = JSON.parse(key);
    if (current.cron !== undefined && !current.cron.trim()) { setPreview(null); return undefined; }
    let alive = true;
    const t = setTimeout(async () => {
      const res = await pipelinesRequest(token, `/${room.id}/pipelines/schedule-preview`, { method: 'POST', body: current });
      if (!alive) return;
      setPreview(res.ok ? res.data : { ok: false, error: responseErrors(res).message, next_fires: [] });
    }, 500);
    return () => { alive = false; clearTimeout(t); };
  }, [room.id, token, key]);
  return preview;
}

function TriggerForm({ room, token, pipeline, trigger, onSaved, onClose }) {
  const fields = useMemo(() => inputFormFields(pipeline?.spec?.input_schema), [pipeline]);
  const [schedule, setSchedule] = useState(() => stateFromTrigger(trigger));
  const body = useMemo(() => scheduleBody(schedule), [schedule]);
  const [values, setValues] = useState(() => inputToForm(fields, trigger?.input));
  const [fieldErrors, setFieldErrors] = useState({});
  const [error, setError] = useState(null);
  const [saving, setSaving] = useState(false);
  const preview = useSchedulePreview(room, token, body);

  const save = async () => {
    const { input, errors } = formToInput(fields, values);
    setFieldErrors(errors);
    if (Object.keys(errors).length) return;
    setSaving(true); setError(null);
    const path = `/${room.id}/pipelines/${pipeline.id}/triggers${trigger ? `/${trigger.id}` : ''}`;
    const res = await pipelinesRequest(token, path, { method: trigger ? 'PATCH' : 'POST', body: { ...body, input } });
    setSaving(false);
    if (res.ok) { onSaved(res.data); return; }
    const info = responseErrors(res);
    setError([info.message, ...info.errors].join('\n'));
  };

  return (
    <div className="rounded-xl p-3 flex flex-col gap-3" style={{ border: '1px solid var(--border)', background: 'var(--bg-panel)' }}
      data-testid="pipeline-trigger-form">
      <div className="flex items-center">
        <span className="text-xs font-semibold flex-1" style={{ color: 'var(--text-primary)' }}>
          {trigger ? pt('scheduleEdit') : pt('scheduleNew')}
        </span>
        <button type="button" aria-label={pt('close')} onClick={onClose} style={{ color: 'var(--text-muted)' }}><X size={12} /></button>
      </div>
      <ScheduleBuilder state={schedule} setState={setSchedule} />
      <div className="text-[11px]" data-testid="pipeline-trigger-preview">
        {!preview ? null : preview.ok ? (
          <>
            {preview.rule && (
              <p className="text-xs font-medium mb-1" style={{ color: 'var(--text-primary)' }} data-testid="pipeline-trigger-summary">
                {ruleSummary(preview.rule)}
              </p>
            )}
            <p style={{ color: 'var(--text-secondary)' }}>{pt('scheduleNextIn', { tz: preview.timezone })}</p>
            <ul className="mt-0.5" style={{ color: 'var(--text-primary)' }}>
              {preview.next_fires.map(t => <li key={t}>{fireTime(t, preview.timezone)}</li>)}
            </ul>
          </>
        ) : (
          <p style={{ color: '#f87171' }}>{preview.error}</p>
        )}
      </div>
      {fields.length > 0 && (
        <div className="flex flex-col gap-2">
          <p className="text-[11px] font-medium" style={{ color: 'var(--text-secondary)' }}>{pt('scheduleInput')}</p>
          <InputFields fields={fields} values={values} setValues={setValues} fieldErrors={fieldErrors} idPrefix="trigger-input" />
        </div>
      )}
      {error && <pre className="text-[11px] whitespace-pre-wrap" data-testid="trigger-error" style={{ color: '#f87171' }}>{error}</pre>}
      <div className="flex justify-end gap-2">
        <button type="button" onClick={onClose} className="text-xs px-3 py-1.5 rounded-lg" style={{ color: 'var(--text-secondary)', background: 'var(--bg-hover)' }}>
          {pt('cancel')}
        </button>
        <button type="button" onClick={save} disabled={saving || (preview && !preview.ok)}
          className="text-xs px-3 py-1.5 rounded-lg font-medium"
          style={{ background: 'var(--accent)', color: '#fff', opacity: saving || (preview && !preview.ok) ? 0.6 : 1 }}>
          {saving ? pt('saving') : pt('save')}
        </button>
      </div>
    </div>
  );
}

function TriggerRow({ room, token, pipeline, trigger, onChanged, onEdit, onOpenRun }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const tz = trigger.timezone;
  // A rule past its end date: on, but nothing more to fire.
  const finished = Boolean(trigger.rule && trigger.enabled && !trigger.next_fire_at);

  const toggle = async () => {
    setBusy(true); setError(null);
    const res = await pipelinesRequest(token, `/${room.id}/pipelines/${pipeline.id}/triggers/${trigger.id}`,
      { method: 'PATCH', body: { enabled: !trigger.enabled } });
    setBusy(false);
    if (res.ok) onChanged(); else setError(responseErrors(res).message);
  };
  const remove = async () => {
    if (!window.confirm(pt('scheduleDeleteConfirm'))) return;
    const res = await pipelinesRequest(token, `/${room.id}/pipelines/${pipeline.id}/triggers/${trigger.id}`, { method: 'DELETE' });
    if (res.ok) onChanged(); else setError(responseErrors(res).message);
  };

  return (
    <div className="rounded-lg px-3 py-2 flex flex-col gap-1.5 text-xs" style={{ border: '1px solid var(--border)', opacity: trigger.enabled ? 1 : 0.7 }}
      data-testid="pipeline-trigger-row">
      <div className="flex items-center gap-2 flex-wrap">
        <Clock size={12} style={{ color: 'var(--text-muted)' }} />
        {trigger.rule
          ? <span style={{ color: 'var(--text-primary)' }} data-testid="pipeline-trigger-schedule" title={trigger.rrule || ''}>{ruleSummary(trigger.rule)}</span>
          : <span className="font-mono" style={{ color: 'var(--text-primary)' }} data-testid="pipeline-trigger-schedule">{trigger.cron}</span>}
        <span className="text-[10px]" style={{ color: 'var(--text-muted)' }}>{tz}</span>
        {finished && <span className="text-[10px] px-1.5 rounded" title={pt('scheduleFinishedHint')}
          style={{ color: 'var(--text-muted)', border: '1px solid var(--border)' }}>{pt('scheduleFinished')}</span>}
        <span className="flex-1" />
        <label className="flex items-center gap-1 text-[11px] cursor-pointer" style={{ color: 'var(--text-secondary)' }}>
          <input type="checkbox" checked={trigger.enabled} disabled={busy} onChange={toggle} aria-label={pt('scheduleEnabled')} />
          {trigger.enabled ? pt('scheduleOn') : pt('scheduleOff')}
        </label>
        <button type="button" onClick={onEdit} aria-label={pt('edit')} style={{ color: 'var(--text-secondary)' }}><Pencil size={12} /></button>
        <button type="button" onClick={remove} aria-label={pt('remove')} style={{ color: '#f87171' }}><Trash2 size={12} /></button>
      </div>
      {trigger.input && Object.keys(trigger.input).length > 0 && (
        <p className="font-mono text-[10px] truncate" style={{ color: 'var(--text-muted)' }}>{pt('scheduleInput')}: {JSON.stringify(trigger.input)}</p>
      )}
      {trigger.enabled && trigger.next_fires?.length > 0 && (
        <div>
          <span className="text-[11px]" style={{ color: 'var(--text-secondary)' }}>{pt('scheduleNext')}: </span>
          <span className="text-[11px]" style={{ color: 'var(--text-primary)' }} data-testid="pipeline-trigger-next">
            {trigger.next_fires.map(t => fireTime(t, tz)).join(' · ')}
          </span>
        </div>
      )}
      {trigger.last_fired_at && (
        <p className="text-[11px]" style={{ color: 'var(--text-muted)' }}>
          {pt('scheduleLast', { when: fireTime(trigger.last_fired_at, tz) })}
          {trigger.last_run_id && (
            <> · <button type="button" className="underline" style={{ color: 'var(--accent)' }} onClick={() => onOpenRun(trigger.last_run_id)}>{pt('scheduleOpenRun')}</button></>
          )}
        </p>
      )}
      {trigger.last_skip && (
        <p className="text-[11px]" style={{ color: '#f59e0b' }}>{pt('scheduleSkipped', { when: fireTime(trigger.last_skip.scheduled_at, tz) })}</p>
      )}
      {trigger.last_error && <p className="text-[11px]" style={{ color: '#f87171' }}>{pt('scheduleFailed', { error: trigger.last_error })}</p>}
      {error && <p className="text-[11px]" style={{ color: '#f87171' }}>{error}</p>}
    </div>
  );
}

export function TriggerList({ room, token, pipeline, refreshTick, onOpenRun, onOpenPipeline }) {
  const [triggers, setTriggers] = useState(null);
  const [error, setError] = useState(null);
  const [editing, setEditing] = useState(null); // 'new' | trigger
  const [tick, setTick] = useState(0);

  useEffect(() => {
    let alive = true;
    pipelinesRequest(token, `/${room.id}/pipelines/${pipeline.id}/triggers`).then(res => {
      if (!alive) return;
      if (res.ok) { setTriggers(res.data); setError(null); } else setError(responseErrors(res).message);
    });
    return () => { alive = false; };
  }, [room.id, token, pipeline.id, refreshTick, tick]);

  const reload = () => setTick(t => t + 1);

  if (error) return <p className="text-xs" style={{ color: '#f87171' }}>{error}</p>;
  if (!triggers) return <Loader2 size={14} className="animate-spin" style={{ color: 'var(--text-muted)' }} />;
  const schedules = triggers.filter(t => t.type === 'cron');
  const webhooks = triggers.filter(t => t.type === 'webhook');
  const chains = triggers.filter(t => t.type === CHAIN_TYPE);
  return (
    <div className="flex flex-col gap-2" data-testid="pipeline-triggers">
      <p className="text-[11px] font-semibold" style={{ color: 'var(--text-primary)' }}>{pt('schedules')}</p>
      <p className="text-[11px]" style={{ color: 'var(--text-muted)' }}>{pt('schedulesHint')}</p>
      {schedules.length === 0 && !editing && <p className="text-xs" style={{ color: 'var(--text-muted)' }}>{pt('noSchedules')}</p>}
      {schedules.map(t => (editing && editing !== 'new' && editing.id === t.id ? (
        <TriggerForm key={t.id} room={room} token={token} pipeline={pipeline} trigger={t}
          onSaved={() => { setEditing(null); reload(); }} onClose={() => setEditing(null)} />
      ) : (
        <TriggerRow key={t.id} room={room} token={token} pipeline={pipeline} trigger={t}
          onChanged={reload} onEdit={() => setEditing(t)} onOpenRun={onOpenRun} />
      )))}
      {editing === 'new' ? (
        <TriggerForm room={room} token={token} pipeline={pipeline} trigger={null}
          onSaved={() => { setEditing(null); reload(); }} onClose={() => setEditing(null)} />
      ) : (
        <button type="button" onClick={() => setEditing('new')} className="self-start text-xs px-2.5 py-1.5 rounded-lg flex items-center gap-1"
          style={{ color: 'var(--text-secondary)', background: 'var(--bg-hover)' }}>
          <Plus size={12} /> {pt('scheduleAdd')}
        </button>
      )}
      <WebhookList room={room} token={token} pipeline={pipeline} webhooks={webhooks}
        onChanged={reload} onOpenRun={onOpenRun} />
      <ChainList room={room} token={token} pipeline={pipeline} chains={chains}
        onChanged={reload} onOpenRun={onOpenRun} onOpenPipeline={onOpenPipeline} />
    </div>
  );
}
