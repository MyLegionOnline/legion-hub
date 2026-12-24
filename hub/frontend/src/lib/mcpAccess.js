// MCP access modes in the room (internal design notes, E5):
// copy, the server-question form built from `requestedSchema`, and card status
// bookkeeping.
//
// A card's status comes from events, not from a click in this tab: the
// MCP_ACCESS_DECISION audit event that closes a card carries its question_id
// (accept / decline by a person, or "nobody in time"). A click only shows
// "answer sent" until that event arrives.

// The Hub UI is English; add locales here when it is translated.
const messages = {
  en: {
    modeLabel: 'Access mode',
    mode_ask: 'Ask',
    mode_confirm: 'Confirm',
    mode_trusted: 'Trusted',
    modeHint_ask: 'Ask — tools run as the agent calls them; every question the server asks during a call comes to you as a card (the default).',
    modeHint_confirm: 'Confirm — a tool the server does not mark as read-only asks first: ChatMaster decides in a task, otherwise you get a card. Yes/no questions of an approved call are answered by that approval.',
    modeHint_trusted: 'Trusted — tools run without confirmation and the server\'s questions are answered automatically with its defaults; a value only you can give still asks you. Every decision stays in the Room history.',
    modeSaveFailed: 'Could not change the access mode.',
    modeNotAttached: 'The server is not attached to this room any more. Assign it first.',
    modeBadge_confirm: 'Confirm',
    modeBadge_trusted: 'Trusted',
    cardHeading: 'An MCP server asks a question',
    cardSubheading: 'Server {server} asks while running {tool}.',
    modeNote: 'Access mode: {mode}',
    accept: 'Accept',
    decline: 'Decline',
    required: 'required',
    noFields: 'The server asks for a confirmation only.',
    selectPlaceholder: 'Choose…',
    yes: 'Yes',
    no: 'No',
    errRequired: 'Fill in "{field}".',
    errNumber: '"{field}" must be a number.',
    errInteger: '"{field}" must be a whole number.',
    errMin: '"{field}" must be at least {min}.',
    errMax: '"{field}" must be at most {max}.',
    errMinLength: '"{field}" must be at least {min} characters.',
    errMaxLength: '"{field}" must be at most {max} characters.',
    sent: 'Answer sent. Waiting for the call to continue…',
    accepted: 'Accepted',
    declined: 'Declined',
    expired: 'Nobody answered in time: the server got "cancel".',
    closed: 'The question is closed (answered elsewhere or timed out).',
    by_user: 'by {who}',
    by_you: 'by you',
    by_person: 'by a room member',
    yourAnswer: 'Answer',
    networkError: 'Network error. Check your connection and try again.',
    httpError: 'Could not send the answer (HTTP {status}).',
    confirmAllowed: 'Allowed',
    confirmAllowedAll: 'Allowed, server switched to Trusted',
    confirmDenied: 'Denied',
    confirmExpired: 'Nobody answered in time: the call did not run.',
  },
};

let current = null;

function mcpMessages(locale = (typeof navigator !== 'undefined' ? navigator.language : 'en')) {
  return messages[locale?.toLowerCase().split('-')[0]] || messages.en;
}

/** Translate *key* and fill `{var}` placeholders. */
export function tm(key, vars) {
  if (!current) current = mcpMessages();
  let text = current[key] ?? messages.en[key] ?? key;
  if (vars) {
    for (const [k, v] of Object.entries(vars)) text = text.split(`{${k}}`).join(String(v));
  }
  return text;
}

export const MCP_ELICITATION = 'MCP_ELICITATION';
export const MCP_ACCESS_DECISION = 'MCP_ACCESS_DECISION';
export const ROOM_MCP_ACCESS_CHANGED = 'ROOM_MCP_ACCESS_CHANGED';

export const MCP_ACCESS_MODES = ['ask', 'confirm', 'trusted'];
export const DEFAULT_MCP_ACCESS_MODE = 'ask';

/** `ask` for anything the server does not know. */
export function parseAccessMode(value) {
  const mode = typeof value === 'object' && value ? value.mode : value;
  return MCP_ACCESS_MODES.includes(mode) ? mode : DEFAULT_MCP_ACCESS_MODE;
}

// ── the form ──────────────────────────────────────────────────────────────

function enumOptions(prop) {
  const choices = prop.oneOf || prop.anyOf;
  if (Array.isArray(choices)) {
    return choices.map(choice => ({ value: choice.const, label: String(choice.title ?? choice.const) }));
  }
  const values = Array.isArray(prop.enum) ? prop.enum : [];
  const names = Array.isArray(prop.enumNames) ? prop.enumNames : [];
  return values.map((value, i) => ({ value, label: String(names[i] ?? value) }));
}

function fieldKind(prop) {
  if (prop.oneOf || prop.anyOf) return 'enum';
  if (prop.type === 'array') return 'multi_enum';
  if (prop.type === 'string' && Array.isArray(prop.enum)) return 'enum';
  return prop.type;
}

/**
 * The fields of a flat form schema (the Hub already refused anything else
 * before the card was posted): `{name, kind, title, description, required,
 * options, default, minimum, maximum, minLength, maxLength, format}`.
 */
export function schemaFields(schema) {
  const properties = schema && typeof schema.properties === 'object' && schema.properties ? schema.properties : {};
  const required = new Set(Array.isArray(schema?.required) ? schema.required : []);
  return Object.entries(properties).map(([name, raw]) => {
    const prop = raw && typeof raw === 'object' ? raw : {};
    const kind = fieldKind(prop);
    const field = {
      name,
      kind,
      title: String(prop.title || name),
      description: typeof prop.description === 'string' ? prop.description : '',
      required: required.has(name),
      default: prop.default,
      minimum: prop.minimum,
      maximum: prop.maximum,
      minLength: prop.minLength,
      maxLength: prop.maxLength,
      format: prop.format,
    };
    if (kind === 'enum') field.options = enumOptions(prop);
    if (kind === 'multi_enum') field.options = enumOptions(prop.items || {});
    return field;
  });
}

/** Editable values: defaults where the schema has them; numbers are edited as text. */
export function initialFormValues(schema) {
  const values = {};
  for (const field of schemaFields(schema)) {
    const value = field.default;
    if (field.kind === 'boolean') values[field.name] = typeof value === 'boolean' ? value : false;
    else if (field.kind === 'multi_enum') values[field.name] = Array.isArray(value) ? value : [];
    else if (field.kind === 'number' || field.kind === 'integer') values[field.name] = value === undefined || value === null ? '' : String(value);
    else if (field.kind === 'enum') values[field.name] = value === undefined ? null : value;
    else values[field.name] = typeof value === 'string' ? value : '';
  }
  return values;
}

/**
 * Form values → `{content, errors}`: the answer the Hub checks against the same
 * schema, with numbers parsed and empty optional fields left out. `errors`
 * maps a field name to a message; content is only valid when it is empty.
 */
export function formContent(schema, values) {
  const content = {};
  const errors = {};
  for (const field of schemaFields(schema)) {
    const raw = values?.[field.name];
    const label = field.title;
    if (field.kind === 'boolean') {
      content[field.name] = !!raw;
      continue;
    }
    if (field.kind === 'multi_enum') {
      const chosen = Array.isArray(raw) ? raw : [];
      if (chosen.length) content[field.name] = chosen;
      else if (field.required) errors[field.name] = tm('errRequired', { field: label });
      continue;
    }
    if (field.kind === 'enum') {
      if (raw !== null && raw !== undefined && raw !== '') content[field.name] = raw;
      else if (field.required) errors[field.name] = tm('errRequired', { field: label });
      continue;
    }
    const text = typeof raw === 'string' ? raw : raw === undefined || raw === null ? '' : String(raw);
    if (field.kind === 'number' || field.kind === 'integer') {
      if (!text.trim()) {
        if (field.required) errors[field.name] = tm('errRequired', { field: label });
        continue;
      }
      const value = Number(text.trim().replace(',', '.'));
      if (!Number.isFinite(value)) { errors[field.name] = tm('errNumber', { field: label }); continue; }
      if (field.kind === 'integer' && !Number.isInteger(value)) { errors[field.name] = tm('errInteger', { field: label }); continue; }
      if (typeof field.minimum === 'number' && value < field.minimum) { errors[field.name] = tm('errMin', { field: label, min: field.minimum }); continue; }
      if (typeof field.maximum === 'number' && value > field.maximum) { errors[field.name] = tm('errMax', { field: label, max: field.maximum }); continue; }
      content[field.name] = value;
      continue;
    }
    // string
    if (!text) {
      if (field.required) errors[field.name] = tm('errRequired', { field: label });
      continue;
    }
    if (typeof field.minLength === 'number' && text.length < field.minLength) { errors[field.name] = tm('errMinLength', { field: label, min: field.minLength }); continue; }
    if (typeof field.maxLength === 'number' && text.length > field.maxLength) { errors[field.name] = tm('errMaxLength', { field: label, max: field.maxLength }); continue; }
    content[field.name] = text;
  }
  return { content, errors };
}

// ── card status from events ───────────────────────────────────────────────

/** An `AGENT_QUESTION` posted by the Confirm gate (Allow / Allow All / Deny). */
export function isMcpConfirmCard(eventType, metadata) {
  return eventType === 'AGENT_QUESTION' && !!metadata?.mcp_access && !!metadata?.question_id;
}

function isMcpCard(eventType, metadata) {
  return (eventType === MCP_ELICITATION && !!metadata?.question_id) || isMcpConfirmCard(eventType, metadata);
}

function decisionOf(metadata = {}) {
  return {
    action: metadata.action,
    decided_by: metadata.decided_by,
    user_id: metadata.user_id || null,
    answer: metadata.answer || null,
  };
}

/** question_id -> decision, for every card an MCP_ACCESS_DECISION closed. */
export function collectMcpAccessResolutions(rawMsgs) {
  const resolutions = new Map();
  for (const message of rawMsgs) {
    const md = message.metadata || {};
    if ((message.event_type || 'MESSAGE') === MCP_ACCESS_DECISION && md.question_id) {
      resolutions.set(String(md.question_id), decisionOf(md));
    }
  }
  return resolutions;
}

/** The question ids that have an MCP card in *rawMsgs*. */
export function mcpCardIds(rawMsgs) {
  const ids = new Set();
  for (const message of rawMsgs) {
    if (isMcpCard(message.event_type || 'MESSAGE', message.metadata)) ids.add(String(message.metadata.question_id));
  }
  return ids;
}

function withResolution(entry, resolution) {
  if (!resolution) return entry;
  return { ...entry, metadata: { ...entry.metadata, mcp_access_resolution: resolution } };
}

export function applyMcpAccessResolution(entry, resolutions) {
  return withResolution(entry, resolutions.get(String(entry.metadata?.question_id)));
}

/** True for a decision event that closes a card in *cardIds* (shown inside the card). */
export function isCardDecision(eventType, metadata, cardIds) {
  return eventType === MCP_ACCESS_DECISION && !!metadata?.question_id && cardIds.has(String(metadata.question_id));
}

/**
 * Live socket frame -> new message list. A decision that closes a card on
 * screen updates it in place and adds no line; returns `null` when there is no
 * such card (the caller shows the frame as an ordinary line).
 */
export function applyMcpAccessEvent(prev, entry) {
  const md = entry.metadata || {};
  if (entry.eventType !== MCP_ACCESS_DECISION || !md.question_id) return null;
  const id = String(md.question_id);
  const index = prev.findIndex(message => isMcpCard(message.eventType, message.metadata)
    && String(message.metadata?.question_id) === id);
  if (index < 0) return null;
  const next = [...prev];
  next[index] = withResolution(prev[index], decisionOf(md));
  return next;
}

/** Short outcome text of a closed elicitation card. */
export function elicitationOutcome(resolution, currentUserId) {
  if (!resolution) return null;
  if (resolution.decided_by === 'timeout' || resolution.action === 'cancel') return { tone: 'muted', text: tm('expired') };
  const who = resolution.user_id && currentUserId && String(resolution.user_id) === String(currentUserId)
    ? tm('by_you') : tm('by_person');
  if (resolution.action === 'accept') return { tone: 'ok', text: `${tm('accepted')} ${who}` };
  return { tone: 'warn', text: `${tm('declined')} ${who}` };
}

/** Short outcome text of a closed Confirm (Allow / Allow All / Deny) card. */
export function confirmOutcome(resolution) {
  if (!resolution) return null;
  switch (resolution.action) {
    case 'allow': return { tone: 'ok', text: tm('confirmAllowed') };
    case 'allow_all': return { tone: 'ok', text: tm('confirmAllowedAll') };
    case 'deny': return { tone: 'warn', text: tm('confirmDenied') };
    default: return { tone: 'muted', text: tm('confirmExpired') };
  }
}

/**
 * Seconds left on a card posted at *timestamp* with *timeoutSeconds*; null when
 * unknown. The Hub stores naive UTC (`2026-12-16T10:00:00.123`), read as UTC.
 */
export function secondsLeft(timestamp, timeoutSeconds, now = Date.now()) {
  if (!timestamp || !timeoutSeconds) return null;
  const text = String(timestamp);
  const posted = new Date(/[zZ]|[+-]\d\d:?\d\d$/.test(text) ? text : `${text}Z`).getTime();
  if (!Number.isFinite(posted)) return null;
  const left = Math.floor((posted + timeoutSeconds * 1000 - now) / 1000);
  return Math.max(0, Math.min(timeoutSeconds, left));
}
