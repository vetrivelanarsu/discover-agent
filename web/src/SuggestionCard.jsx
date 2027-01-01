import React, {useState} from 'react';
import {Badge, Icon} from './ui.jsx';
import {dateLabel} from './api.js';

function Value({item, targets}) {
  if (item.status === 'withdrawn') return <p className="withdrawn-text">This suggestion was withdrawn.</p>;
  if (item.kind !== 'link') return <p className={`suggestion-value ${item.kind === 'tag' ? 'tag-value' : ''}`}>{item.suggestion}</p>;
  const target = targets[item.suggestion.id];
  return <div className="link-suggestion"><Icon name="link" /><div><p className="suggestion-value">{target?.title || `Article ${item.suggestion.id}`}</p><div className="link-meta">{item.suggestion.classification.replaceAll('_', ' ')}<span>Usefulness {item.suggestion.usefulness}/5</span></div>
    {target?.body ? <details className="target-evidence"><summary>Read linked article evidence</summary><p>{target.body}</p></details> : <p className="muted">Linked article evidence was not saved.</p>}
  </div></div>;
}

export default function SuggestionCard({item, index, history, human, targets, pending, busy, error, canReview, onDecide, onRetry}) {
  const [note, setNote] = useState('');
  const [noteOpen, setNoteOpen] = useState(false);
  const isWithdrawn = item.status === 'withdrawn';
  return <article className={`suggestion-card ${human ? `editor-${human.decision}` : ''}`} aria-label={`${item.kind} suggestion ${index + 1}`}>
    <div className="suggestion-top"><span className="item-number">{String(index + 1).padStart(2, '0')}</span><span className="machine-status">{item.reviewed_by === 'code' ? 'Code check' : 'Model'}<Badge status={item.status}>{item.status}</Badge></span></div>
    <Value item={item} targets={targets} />
    {item.reasons?.length > 0 && <p className="suggestion-reason">{item.reasons.join(' ')}</p>}
    {human && <div className={`editor-verdict verdict-${human.decision}`}><Icon name={human.decision === 'accept' ? 'check' : 'close'} size={15} /><span>{human.decision === 'accept' ? 'Accepted' : 'Rejected'} by {human.editor_id}<small>{dateLabel(human.decided_at)}</small></span></div>}
    {human?.note && <p className="saved-note">“{human.note}”</p>}
    {!isWithdrawn && <>
      {noteOpen && <label className="decision-note">Decision note <span>optional</span><textarea aria-label={`Decision note for ${item.version_id}`} maxLength={2000} rows={2} value={pending?.note ?? note} disabled={busy || !!pending} onChange={event => setNote(event.target.value)} placeholder="What informed your decision?" /></label>}
      <div className="decision-actions"><div className="decision-buttons">
        <button className={`accept-button ${human?.decision === 'accept' ? 'selected' : ''}`} aria-pressed={human?.decision === 'accept'} disabled={!canReview || busy || !!pending || human?.decision === 'accept'} onClick={() => onDecide('accept', note.trim() || null)}><Icon name="check" size={16} />Accept</button>
        <button className={`reject-button ${human?.decision === 'reject' ? 'selected' : ''}`} aria-pressed={human?.decision === 'reject'} disabled={!canReview || busy || !!pending || human?.decision === 'reject'} onClick={() => onDecide('reject', note.trim() || null)}><Icon name="close" size={16} />Reject</button>
      </div><button className="text-button note-toggle" aria-expanded={noteOpen} onClick={() => setNoteOpen(!noteOpen)}>{noteOpen ? 'Hide note' : 'Add note'}</button></div>
    </>}
    <div aria-live="polite" className="save-feedback">
      {busy && <span className="saving"><span className="spinner" />Saving decision…</span>}
      {pending && !busy && <div className="save-error"><p>{error || 'A previous save has not been confirmed.'}</p><button className="text-button" onClick={onRetry} disabled={!canReview}><Icon name="refresh" size={14} />Retry save</button></div>}
      {!pending && error && <p className="save-error">{error}</p>}
    </div>
    {history.length > 1 && <details className="version-history"><summary>Previous versions <span>{history.length - 1}</span></summary>{history.filter(old => old.version_id !== item.version_id).map(old => <div className="old-version" key={old.version_id}><span className="old-version-label">Version {old.attempt} · {old.status}</span><Value item={old} targets={targets} /><p className="muted">{old.reasons.join(' ')}</p></div>)}</details>}
  </article>;
}
