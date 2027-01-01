import React from 'react';
import {Badge, Icon} from './ui.jsx';
import {dateLabel, number} from './api.js';

const stageNames = {load: 'Load article', classify: 'Classify', headlines: 'Headlines', tags: 'Tags', links: 'Links', review: 'Review'};
const dollars = value => value == null ? 'Unknown' : `USD ${Number(value).toFixed(8)}`;

export default function TracePanel({state, decisions, open, onToggle}) {
  const totalKnown = state.token_usage_complete?.total_token_count;
  const metrics = state.metrics;
  const cost = metrics?.cost;
  const events = state.executor === 'graph' && state.graph_trace?.length ? state.graph_trace : state.trace || [];
  return <section className="trace-panel" id="execution-trace">
    <button className="trace-toggle" onClick={onToggle} aria-expanded={open} aria-controls="trace-content">
      <span className="trace-heading"><Icon name="trace" /><span>Execution trace</span><span className="trace-executor">{state.executor}</span></span>
      <span className="trace-toggle-end">{state.requests} requests<Icon name="chevron" className={open ? 'rotated' : ''} /></span>
    </button>
    {open && <div id="trace-content" className="trace-content">
      <div className="trace-metrics">
        <div><span>Model requests</span><strong>{state.requests}<small> / {state.request_limit} limit</small></strong></div>
        <div><span>Reported tokens</span><strong>{number(state.reported_token_usage?.total_token_count)}{!totalKnown && <small> + unknown usage</small>}</strong></div>
        <div><span>Output allowance reserved</span><strong>{number(state.output_tokens_reserved)}<small> / {number(state.output_token_limit)}</small></strong></div>
        <div><span>Regeneration rounds</span><strong>{state.regeneration_rounds?.length || 0}<small> / {state.max_regenerations}</small></strong></div>
        <div><span>{metrics?.dry_run ? 'Preparation time' : 'Elapsed time'}</span><strong>{metrics?.elapsed_seconds == null ? 'Not recorded' : `${metrics.elapsed_seconds.toFixed(3)} s`}</strong></div>
        <div><span>Estimated API cost</span><strong>{cost ? dollars(cost.estimated_cost_usd) : 'Not recorded'}</strong></div>
      </div>
      {cost && <div className="trace-note" data-testid="cost-details"><div>
        <p>Declared billing tier: {cost.billing_tier}. {cost.reason || 'Estimate uses the saved price snapshot; it is not an invoice.'}</p>
        <p>Known uncached paid reference: {dollars(cost.known_paid_reference_usd)} · {cost.priced_requests}/{cost.requests} requests priced · Prices as of {cost.pricing_as_of}.</p>
        <p>Standard text estimate includes thinking output. Cache discounts, other services and taxes are excluded. Elapsed time covers {metrics.timing_scope === 'connection_setup' ? 'connection setup' : 'pipeline work including request pacing and regeneration'}; output saving is excluded.</p>
      </div></div>}
      {!totalKnown && <p className="trace-note"><Icon name="info" />Some requests did not report usage. Unknown tokens are not counted as zero.</p>}
      <p className="trace-note">Output allowances are configured limits. Input tokens are additional.</p>
      <h3>Initial pipeline</h3>
      <div className="stage-strip">{Object.entries(state.stages || {}).map(([name, stage]) => <div className={`stage stage-${stage.status}`} key={name}>
        <span className="stage-icon"><Icon name={stage.status === 'completed' ? 'check' : stage.status === 'failed' ? 'close' : 'clock'} size={15} /></span>
        <strong>{stageNames[name] || name}</strong><span>{stage.status}</span><small>{stage.requests} request{stage.requests !== 1 ? 's' : ''}</small>
      </div>)}</div>
      {Object.entries(state.stages || {}).filter(([, item]) => item.detail).map(([name, item]) => <p className="stage-detail" key={name}><strong>{stageNames[name]}:</strong> {item.detail}</p>)}
      <details className="trace-details"><summary>Model attempts and token usage <span>{state.model_attempts?.length || 0}</span></summary>
        {state.model_attempts?.length ? <div className="table-scroll"><table><thead><tr><th>Stage</th><th>Round</th><th>Status</th><th>Prompt</th><th>Reported tokens</th></tr></thead><tbody>{state.model_attempts.map(item => <tr key={item.attempt_id}>
          <td>{stageNames[item.stage] || item.stage}</td><td>{item.round === 0 ? 'Initial' : item.round}</td><td>{item.status}</td><td><code>{item.prompt_version}</code></td><td>{!item.requests ? 'No request' : item.token_usage?.total_token_count == null ? 'Unknown' : number(item.token_usage.total_token_count)}</td>
        </tr>)}</tbody></table></div> : <p className="muted">This saved run has no per-attempt records.</p>}
      </details>
      {state.graph_edges?.length > 0 && <details className="trace-details"><summary>Graph routes <span>{state.graph_edges.length}</span></summary>
        <ul className="route-list">{state.graph_edges.map(edge => <li key={`${edge.source}-${edge.target}`}><code>{edge.source} → {edge.target}</code><Badge status={edge.state}>{edge.state}</Badge><small>{edge.condition}</small></li>)}</ul>
      </details>}
      <details className="trace-details"><summary>Execution events <span>{events.length}</span></summary><ol className="event-list">{events.map((event, index) => <li key={index}><code>{event.node || event.stage}</code><span>{event.status}</span>{event.detail && <small>{event.detail}</small>}</li>)}</ol></details>
      <details className="trace-details"><summary>Regeneration history <span>{state.regeneration_rounds?.length || 0}</span></summary>
        <p className="muted">Loop stopped: {(state.loop_stop_reason || 'not recorded').replaceAll('_', ' ')}.</p>
        {state.regeneration_rounds?.map(round => <div className="round-record" key={round.number}><strong>Round {round.number} · {round.status}</strong><p>Rejected: {round.rejected_ids.join(', ')}</p><p>Replacements: {round.replacement_ids.join(', ') || 'None'}</p>{round.error && <p>{round.error}</p>}</div>)}
      </details>
      <details className="trace-details"><summary>Editor decision log <span>{decisions.length}</span></summary>
        {!decisions.length ? <p className="muted">No editor decisions have been recorded.</p> : <ol className="decision-log">{decisions.map(item => <li key={item.decision_id}><strong>{item.editor_id} · {item.decision === 'accept' ? 'Accepted' : 'Rejected'}</strong><code>{item.version_id}</code><time>{dateLabel(item.decided_at)}</time>{item.note && <p>{item.note}</p>}</li>)}</ol>}
      </details>
      <div className="run-meta"><span>Model <code>{state.requested_model}</code></span><span>Run <code>{state.run_id}</code></span></div>
    </div>}
  </section>;
}
