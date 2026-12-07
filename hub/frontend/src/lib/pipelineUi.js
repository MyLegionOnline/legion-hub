// Shared constants of the Pipelines tab (internal design notes E6).

// ChatWindow re-emits the room's `pipeline_run` WS frames under this name.
export const PIPELINE_RUN_EVENT = 'legion:pipeline-run';
// {tab, pipelineId?, runId?}: switch the room tab (App listens).
export const OPEN_ROOM_TAB_EVENT = 'legion:open-room-tab';

export const inputCls = 'w-full rounded-lg px-2.5 py-1.5 text-xs outline-none';
export const inputStyle = { background: 'var(--bg-input, var(--bg-card))', border: '1px solid var(--border)', color: 'var(--text-primary)' };

export const RUN_STATUS_COLOR = {
  queued: '#9ca3af', running: '#38bdf8', waiting_review: '#a78bfa', succeeded: '#22c55e',
  partial: '#f59e0b', failed: '#ef4444', cancelled: '#9ca3af', skipped: '#9ca3af',
};
