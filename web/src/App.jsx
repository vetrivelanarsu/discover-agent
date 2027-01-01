import React, {useEffect, useRef, useState} from 'react';
import {dateLabel, latestDecisions, mergeDecisions, readPending, request} from './api.js';
import {Badge, EmptyState, Icon} from './ui.jsx';
import SuggestionCard from './SuggestionCard.jsx';
import TracePanel from './TracePanel.jsx';

const kindLabels = {headline: 'Headlines', tag: 'Tags', link: 'Links'};

function SourceArticle({state}) {
  const source = state.source;
  return <section className="source-panel" aria-labelledby="source-heading">
    <div className="panel-label"><Icon name="article" size={17} /><h2 id="source-heading">Source article</h2><span>Article {state.article_id}</span></div>
    {source ? <div className="article-copy"><div className="article-kicker">Source snapshot{state.classification && <span>{state.classification.article_type.replaceAll('_', ' ')}</span>}</div>
      <h3>{source.title}</h3><div className="article-rule" /><div className="article-body">{source.body?.trim() ? source.body.split(/\n\s*\n/).filter(Boolean).map((paragraph, index) => <p key={index}>{paragraph}</p>) : <p>No source body was saved for this run.</p>}</div>
      <p className="source-footnote">The article text supplied to this run.</p>
    </div> : <EmptyState title="Source unavailable">The article could not be loaded for this run. Its execution trace is still available.</EmptyState>}
  </section>;
}

export default function App() {
  const [session, setSession] = useState(null);
  const [runs, setRuns] = useState([]);
  const [nextOffset, setNextOffset] = useState(null);
  const [runId, setRunId] = useState(() => new URLSearchParams(location.search).get('run') || '');
  const [detail, setDetail] = useState(null);
  const [startup, setStartup] = useState(0);
  const [refresh, setRefresh] = useState(0);
  const [loading, setLoading] = useState(true);
  const [listLoading, setListLoading] = useState(false);
  const [error, setError] = useState('');
  const [listError, setListError] = useState('');
  const [kind, setKind] = useState('headline');
  const [filter, setFilter] = useState('all');
  const [traceOpen, setTraceOpen] = useState(false);
  const [pending, setPending] = useState(readPending);
  const pendingRef = useRef(pending);
  const activeRun = useRef(runId);
  const inFlight = useRef(new Set());
  const confirmedDecisions = useRef({});
  const [busy, setBusy] = useState({});
  const [saveErrors, setSaveErrors] = useState({});

  function rememberDecisions(id, decisions) {
    const merged = mergeDecisions(confirmedDecisions.current[id], decisions);
    confirmedDecisions.current[id] = merged;
    return merged;
  }

  function updatePending(next, required = false) {
    try { sessionStorage.setItem('discover.pending', JSON.stringify(next)); }
    catch { if (required) throw new Error('Your browser could not retain this decision for a safe retry. Please enable session storage.'); }
    pendingRef.current = next;
    setPending(next);
  }

  useEffect(() => {
    const controller = new AbortController();
    setListLoading(true);
    setListError('');
    Promise.all([request('/api/session', {signal: controller.signal}), request('/api/runs', {signal: controller.signal})])
      .then(([identity, result]) => {
        setSession(identity);
        setRuns(result.runs);
        setNextOffset(result.next_offset);
        setRunId(previous => previous || result.runs[0]?.run_id || '');
        if (!result.runs.length && !activeRun.current) setLoading(false);
      }).catch(problem => { if (!controller.signal.aborted) { setListError(problem.message); setLoading(false); } })
      .finally(() => { if (!controller.signal.aborted) setListLoading(false); });
    return () => controller.abort();
  }, [startup]);

  useEffect(() => {
    activeRun.current = runId;
    if (!runId) return;
    const controller = new AbortController();
    setLoading(true);
    setError('');
    setDetail(null);
    request(`/api/runs/${encodeURIComponent(runId)}`, {signal: controller.signal})
      .then(result => {
        if (!controller.signal.aborted) setDetail({...result, decisions: rememberDecisions(runId, result.decisions)});
      })
      .catch(problem => { if (!controller.signal.aborted) setError(problem.message); })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [runId, refresh]);

  useEffect(() => {
    if (!detail) return;
    const recorded = new Set(detail.decisions.map(item => item.decision_id));
    const next = Object.fromEntries(Object.entries(pendingRef.current).filter(([, item]) => !recorded.has(item.decision_id)));
    if (Object.keys(next).length !== Object.keys(pendingRef.current).length) {
      const resolved = Object.keys(pendingRef.current).filter(key => !next[key]);
      setSaveErrors(previous => Object.fromEntries(Object.entries(previous).filter(([key]) => !resolved.includes(key))));
      updatePending(next);
    }
  }, [detail]);

  function selectRun(id) {
    activeRun.current = id;
    setDetail(null);
    setRunId(id);
    setKind('headline');
    setFilter('all');
    const url = new URL(location.href);
    url.searchParams.set('run', id);
    history.replaceState(null, '', url);
  }

  async function loadMore() {
    setListLoading(true);
    setListError('');
    try {
      const result = await request(`/api/runs?offset=${nextOffset}`);
      setRuns(previous => [...previous, ...result.runs.filter(item => !previous.some(old => old.run_id === item.run_id))]);
      setNextOffset(result.next_offset);
    } catch (problem) { setListError(problem.message); }
    finally { setListLoading(false); }
  }

  async function decide(item, decision, note) {
    const id = activeRun.current;
    const key = `${id}/${item.version_id}`;
    if (inFlight.current.has(key) || !session) return;
    let intent = pendingRef.current[key];
    try {
      if (!intent) intent = {run_id: id, version_id: item.version_id, decision_id: crypto.randomUUID(), decision, note};
      updatePending({...pendingRef.current, [key]: intent}, true);
    } catch (problem) { setSaveErrors(previous => ({...previous, [key]: problem.message})); return; }
    inFlight.current.add(key);
    setBusy(previous => ({...previous, [key]: true}));
    setSaveErrors(previous => ({...previous, [key]: ''}));
    try {
      const {run_id: targetRun, ...payload} = intent;
      const result = await request(`/api/runs/${encodeURIComponent(targetRun)}/decisions`, {
        method: 'POST', headers: {'Content-Type': 'application/json', 'X-Review-CSRF': session.csrf_token}, body: JSON.stringify(payload),
      });
      if (!Array.isArray(result.decisions) || !result.decisions.some(event => event.decision_id === intent.decision_id)) {
        throw new Error('The save response could not be confirmed. Retry the same decision.');
      }
      const decisions = rememberDecisions(targetRun, result.decisions);
      setDetail(previous => previous?.state.run_id === targetRun ? {...previous, decisions} : previous);
      const next = {...pendingRef.current};
      delete next[key];
      updatePending(next);
    } catch (problem) { setSaveErrors(previous => ({...previous, [key]: problem.message})); }
    finally { inFlight.current.delete(key); setBusy(previous => ({...previous, [key]: false})); }
  }

  const state = detail?.state;
  const human = latestDecisions(detail?.decisions);
  const current = state?.suggestion_history.filter(item => state.current_suggestion_ids.includes(item.version_id)) || [];
  const actionable = current.filter(item => item.status !== 'withdrawn');
  const reviewed = actionable.filter(item => human[item.version_id]).length;
  const visible = current.filter(item => item.kind === kind && (filter === 'all' || (item.status !== 'withdrawn' && !human[item.version_id])));
  const selectedInList = runs.some(item => item.run_id === runId);

  return <div className="app-shell">
    <header className="topbar"><a className="brand" href="/" aria-label="Discover home"><span className="brand-mark">d</span>discover<span className="brand-divider" /><span className="brand-section">Editorial desk</span></a><div className="editor-identity"><span className="avatar">{session?.editor.slice(0, 1).toUpperCase() || '·'}</span><span><small>Reviewing as</small>{session?.editor || 'Connecting…'}</span></div></header>
    <main>
      <div className="page-heading"><div><span className="eyebrow">THE EDITOR'S DESK</span><h1>Review suggestions</h1><p>Compare the source. Keep what adds value.</p></div><span className="workspace-label"><span className="status-dot" />Saved runs</span></div>
      <div className="run-toolbar"><div className="run-selector"><label htmlFor="run-select">Selected run</label><select id="run-select" value={runId} disabled={!runs.length && !state} onChange={event => selectRun(event.target.value)}>
        {!runs.length && !runId && <option value="">{listLoading ? 'Loading runs…' : 'No saved runs'}</option>}
        {runId && !selectedInList && <option value={runId}>{state?.source?.title || 'Selected run'}</option>}
        {runs.map(item => <option key={item.run_id} value={item.run_id}>{item.title || `Article ${item.article_id}`} · {dateLabel(item.persisted_at)}</option>)}
      </select></div>{state && <Badge status={state.status}>{state.status === 'complete' ? 'Run complete' : 'Partial run'}</Badge>}
        {nextOffset !== null && <button className="text-button" disabled={listLoading} onClick={loadMore}>Load older runs</button>}
        <button className="icon-button" title="Refresh saved runs" aria-label="Refresh saved runs" disabled={listLoading || loading} onClick={() => {setStartup(value => value + 1); setRefresh(value => value + 1);}}><Icon name="refresh" /></button>
      </div>
      {listError && <div role="alert" className="error-banner"><Icon name="info" /><span>{listError}</span><button className="text-button" onClick={() => setStartup(value => value + 1)}>Try again</button></div>}
      {loading && <div className="loading-state" role="status"><span className="spinner" />Loading saved article and suggestions…</div>}
      {!loading && error && <EmptyState title="This run could not be loaded" action={<button className="primary-button" onClick={() => setRefresh(value => value + 1)}>Try again</button>}>{error}</EmptyState>}
      {!loading && !runId && !listError && <EmptyState title="Your review queue is empty">Persist a completed or partial run to begin reviewing its suggestions.</EmptyState>}
      {!loading && state && <>
        {state.status === 'incomplete' && <div className="partial-notice"><Icon name="info" /><div><strong>Some stages did not finish.</strong><span>Available suggestions are preserved for your review.</span></div><button className="text-button" onClick={() => {setTraceOpen(true); requestAnimationFrame(() => document.getElementById('execution-trace')?.scrollIntoView({behavior: 'smooth', block: 'start'}));}}>View trace<Icon name="arrow" size={15} /></button></div>}
        <div className="review-layout"><SourceArticle state={state} />
          <section className="suggestions-panel" aria-labelledby="suggestions-heading"><div className="suggestions-heading"><div><span className="eyebrow">YOUR JUDGMENT</span><h2 id="suggestions-heading">Suggestions</h2></div><div className="review-progress"><strong>{reviewed}<span> / {actionable.length}</span></strong><small>reviewed</small></div></div>
            <progress className="progress-track" value={reviewed} max={Math.max(actionable.length, 1)} aria-label="Reviewed suggestions" />
            <div className="suggestion-filters"><div className="kind-switch" role="group" aria-label="Suggestion type">{Object.entries(kindLabels).map(([value, label]) => <button key={value} aria-pressed={kind === value} className={kind === value ? 'active' : ''} onClick={() => setKind(value)}>{label}<span>{current.filter(item => item.kind === value).length}</span></button>)}</div><label className="undecided-filter"><input type="checkbox" checked={filter === 'undecided'} onChange={event => setFilter(event.target.checked ? 'undecided' : 'all')} />Undecided only</label></div>
            <div className="suggestions-list">{visible.map((item, index) => {
              const key = `${runId}/${item.version_id}`;
              return <SuggestionCard key={key} item={item} index={index} history={state.suggestion_history.filter(old => old.lineage_id === item.lineage_id)} human={human[item.version_id]} targets={detail.link_targets || {}} pending={pending[key]} busy={busy[key]} error={saveErrors[key]} canReview={!!session} onDecide={(action, note) => decide(item, action, note)} onRetry={() => decide(item)} />;
            })}
              {!visible.length && <EmptyState title={filter === 'undecided' ? 'Nothing left to review here' : `No ${kindLabels[kind].toLowerCase()} saved`}>
                {filter === 'undecided' ? 'All available suggestions in this group have an editor decision.' : state.stages?.[kind === 'headline' ? 'headlines' : kind === 'tag' ? 'tags' : 'links']?.status === 'failed' ? 'This generation stage did not complete. See the execution trace for details.' : 'This run did not produce suggestions in this group.'}
              </EmptyState>}
            </div>
            <p className="editor-help"><Icon name="info" size={14} />Your decisions are saved separately from the model's review.</p>
          </section>
        </div>
        <TracePanel state={state} decisions={detail.decisions} open={traceOpen} onToggle={() => setTraceOpen(value => !value)} />
      </>}
      <footer className="page-footer"><span>Discover · An editorial learning project</span><span>Human judgment, recorded.</span></footer>
    </main>
  </div>;
}
