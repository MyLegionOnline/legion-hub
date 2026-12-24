// propose_task card: copy and status bookkeeping
// (internal design notes, E3).
//
// The card's status comes from events, not from the proposal's own metadata:
// TASK_PROPOSAL_DECIDED carries approve/reject, and a later TASK_PROPOSED with
// replaces_proposal_id supersedes the revision it replaces. The session's
// stored snapshot can lag behind a click (E2), so it is never read here.

// The Hub UI is English; add locales here when it is translated.
const messages = {
  en: {
    heading: 'A separate task is proposed',
    subheading: 'Nothing is created until you approve it.',
    revision: 'revision {n}',
    problem: 'Problem',
    context: 'Context',
    showContext: 'Show context',
    hideContext: 'Hide context',
    criteria: 'Acceptance criteria',
    assignee: 'Assignee',
    branchNote: 'Branches from the working branch: the task does not see this dialogue\'s unfinished changes.',
    approve: 'Approve',
    revise: 'Revise',
    reject: 'Reject',
    revisePlaceholder: 'What should the agent change in this proposal?',
    send: 'Send',
    cancel: 'Cancel',
    revisionRequested: 'Revision requested: the agent will answer with a new revision.',
    approved: 'Approved: the task is created.',
    approvedNotStarted: 'The task is created but not started: {code}.',
    openBoard: 'Open the board',
    rejected: 'Rejected: no task was created.',
    superseded: 'Replaced by a newer revision.',
    networkError: 'Network error. Check your connection and try again.',
    httpError: 'Could not perform the action (HTTP {status}).',
    forbidden: 'You do not have access to this room.',
    serverError: 'The server could not perform the operation. Try again.',
  },
};

let current = null;

function proposalMessages(locale = (typeof navigator !== 'undefined' ? navigator.language : 'en')) {
  return messages[locale?.toLowerCase().split('-')[0]] || messages.en;
}

/** Translate *key* and fill `{var}` placeholders. */
export function tp(key, vars) {
  if (!current) current = proposalMessages();
  let text = current[key] ?? messages.en[key] ?? key;
  if (vars) {
    for (const [k, v] of Object.entries(vars)) text = text.split(`{${k}}`).join(String(v));
  }
  return text;
}

export const TASK_PROPOSED = 'TASK_PROPOSED';
export const TASK_PROPOSAL_DECIDED = 'TASK_PROPOSAL_DECIDED';

const FINAL_STATUSES = new Set(['approved', 'rejected', 'superseded']);

function decisionOf(metadata = {}) {
  return {
    status: metadata.status,
    task_id: metadata.task_id || null,
    dispatch: metadata.dispatch || null,
    dispatch_error: metadata.dispatch_error || null,
  };
}

/**
 * Walk the room history once: proposal_id -> resolution for every card that
 * was decided or replaced. A decision wins over "superseded" (only a pending
 * revision can be replaced, so both never apply to one id in practice).
 */
export function collectTaskProposalResolutions(rawMsgs) {
  const resolutions = new Map();
  for (const message of rawMsgs) {
    const eventType = message.event_type || 'MESSAGE';
    const md = message.metadata || {};
    if (eventType === TASK_PROPOSAL_DECIDED && md.proposal_id) {
      resolutions.set(String(md.proposal_id), decisionOf(md));
    } else if (eventType === TASK_PROPOSED && md.replaces_proposal_id) {
      const key = String(md.replaces_proposal_id);
      if (!FINAL_STATUSES.has(resolutions.get(key)?.status)) {
        resolutions.set(key, { status: 'superseded', superseded_by: String(md.proposal_id) });
      }
    }
  }
  return resolutions;
}

/** The proposal ids that have a card in *rawMsgs* (a decision without its card stays a plain line). */
export function proposalCardIds(rawMsgs) {
  const ids = new Set();
  for (const message of rawMsgs) {
    if ((message.event_type || 'MESSAGE') === TASK_PROPOSED && message.metadata?.proposal_id) {
      ids.add(String(message.metadata.proposal_id));
    }
  }
  return ids;
}

function withResolution(entry, resolution) {
  if (!resolution) return entry;
  return { ...entry, metadata: { ...entry.metadata, proposal_resolution: resolution } };
}

export function applyTaskProposalResolution(entry, resolutions) {
  return withResolution(entry, resolutions.get(String(entry.metadata?.proposal_id)));
}

/**
 * Live socket frame -> new message list. A decision updates its card and adds
 * no line of its own; a new revision greys out the one it replaces. Returns
 * ``null`` when the frame has no card to update (the caller then shows it as
 * an ordinary event line).
 */
export function applyTaskProposalEvent(prev, entry) {
  const md = entry.metadata || {};
  const proposalId = md.proposal_id ? String(md.proposal_id) : null;
  if (prev.some(message => message.id === entry.id)) return prev;
  const cardIndex = (id) => prev.findIndex(message =>
    message.eventType === TASK_PROPOSED && String(message.metadata?.proposal_id) === id);

  if (entry.eventType === TASK_PROPOSAL_DECIDED) {
    const index = proposalId ? cardIndex(proposalId) : -1;
    if (index < 0) return null;
    const next = [...prev];
    next[index] = withResolution(prev[index], decisionOf(md));
    return next;
  }

  if (proposalId && cardIndex(proposalId) >= 0) return prev;
  let next = [...prev, entry];
  if (md.replaces_proposal_id) {
    const replacedIndex = cardIndex(String(md.replaces_proposal_id));
    const replaced = replacedIndex >= 0 ? prev[replacedIndex] : null;
    if (replaced && !FINAL_STATUSES.has(replaced.metadata?.proposal_resolution?.status)) {
      next[replacedIndex] = withResolution(replaced, { status: 'superseded', superseded_by: proposalId });
    }
  }
  return next;
}

/** pending | approved | rejected | superseded, from the freshest source. */
export function proposalStatus(metadata = {}, local = null) {
  return metadata.proposal_resolution?.status || local?.status || metadata.status || 'pending';
}

/** `{code, message}` from an E2 endpoint error; ``status`` is the 409's draft status, if any. */
export async function readProposalApiError(response) {
  const data = await response.json().catch(() => ({}));
  const detail = data?.detail;
  const code = typeof detail === 'object' && detail ? detail.code : null;
  let message = typeof detail === 'string' ? detail : detail?.message;
  if (!message) {
    if (response.status === 403) message = tp('forbidden');
    else if (response.status >= 500) message = tp('serverError');
    else message = tp('httpError', { status: response.status });
  }
  const match = /^proposal_(approved|rejected|superseded)$/.exec(code || '');
  return { code, message, status: match ? match[1] : null };
}
