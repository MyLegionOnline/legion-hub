// Pipelines API client (internal design notes E6).
// Every call resolves to {ok, status, data}; a 422 from the validator carries
// data.detail = {message, errors: [...], warnings: [...]}.

const base = () => import.meta.env.VITE_API_URL || '';

export async function pipelinesRequest(token, path, { method = 'GET', body } = {}) {
  try {
    const r = await fetch(`${base()}/api/v1/rooms${path}`, {
      method,
      headers: {
        Authorization: `Bearer ${token}`,
        ...(body !== undefined ? { 'Content-Type': 'application/json' } : {}),
      },
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
    const data = r.status === 204 ? null : await r.json().catch(() => null);
    return { ok: r.ok, status: r.status, data };
  } catch (e) {
    return { ok: false, status: 0, data: { detail: e.message || 'Network error' } };
  }
}

/** A readable error and the validator's lists, from a failed response. */
export function responseErrors(res) {
  const detail = res?.data?.detail;
  if (detail && typeof detail === 'object' && !Array.isArray(detail)) {
    return { message: detail.message || detail.code || `HTTP ${res.status}`, errors: detail.errors || [], warnings: detail.warnings || [] };
  }
  if (Array.isArray(detail)) {
    // FastAPI request validation: [{loc, msg}]
    return { message: `HTTP ${res.status}`, errors: detail.map(d => `${(d.loc || []).slice(1).join('.')}: ${d.msg}`), warnings: [] };
  }
  return { message: typeof detail === 'string' ? detail : `HTTP ${res?.status}`, errors: [], warnings: [] };
}
