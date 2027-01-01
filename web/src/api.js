export async function request(path, options = {}) {
  let response;
  try {
    const timeout = AbortSignal.timeout(20000);
    const signal = options.signal ? AbortSignal.any([options.signal, timeout]) : timeout;
    response = await fetch(path, {cache: 'no-store', ...options, signal});
  } catch (error) {
    if (options.signal?.aborted) throw error;
    throw new Error('Could not reach the review server. Please try again.');
  }
  let data;
  try {
    data = await response.json();
  } catch {
    throw new Error('The server response could not be read. Please try again.');
  }
  if (!response.ok) throw new Error(data.error || 'This request could not be completed.');
  return data;
}

export function readPending() {
  try {
    const value = JSON.parse(sessionStorage.getItem('discover.pending') || '{}');
    return Object.fromEntries(Object.entries(value).filter(([, item]) =>
      item && typeof item.run_id === 'string' && typeof item.version_id === 'string'
      && typeof item.decision_id === 'string' && ['accept', 'reject'].includes(item.decision)
      && (item.note === null || typeof item.note === 'string')));
  } catch {
    return {};
  }
}

export function latestDecisions(decisions = []) {
  const latest = {};
  for (const item of decisions) {
    if (!latest[item.version_id] || item.event_no > latest[item.version_id].event_no) latest[item.version_id] = item;
  }
  return latest;
}

// Events are append-only. A slower response must not hide newer confirmed saves.
export function mergeDecisions(previous = [], incoming = []) {
  const events = new Map([...previous, ...incoming].map(item => [item.decision_id, item]));
  return [...events.values()].sort((a, b) => a.event_no - b.event_no);
}

export function dateLabel(value) {
  if (!value) return 'Date unavailable';
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? 'Date unavailable' : new Intl.DateTimeFormat('en-GB', {
    day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit',
  }).format(date);
}

export const number = (value) => new Intl.NumberFormat('en-GB').format(value ?? 0);
