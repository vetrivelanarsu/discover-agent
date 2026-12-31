begin;

-- Terminal run snapshots are immutable through the persistence API. Keep the
-- requested id even when loading an absent article failed before generation.
create table public.agent_runs (
  run_id text primary key check (length(btrim(run_id)) > 0),
  requested_article_id bigint not null check (requested_article_id > 0),
  article_id bigint references public.articles(id) on delete set null,
  status text not null check (status in ('complete', 'incomplete')),
  executor text not null check (executor in ('sequential', 'graph')),
  requested_model text not null,
  requests integer not null check (requests >= 0),
  reported_token_usage jsonb not null check (jsonb_typeof(reported_token_usage) = 'object'),
  token_usage_complete jsonb not null check (jsonb_typeof(token_usage_complete) = 'object'),
  output_tokens_reserved integer not null check (output_tokens_reserved >= 0),
  output_token_limit integer not null check (output_token_limit >= 0),
  state jsonb not null check (jsonb_typeof(state) = 'object'),
  persisted_at timestamptz not null default clock_timestamp()
);

create index agent_runs_article_idx
  on public.agent_runs (requested_article_id, persisted_at desc);

create table public.agent_suggestions (
  run_id text not null references public.agent_runs(run_id),
  version_id text not null,
  lineage_id text not null,
  parent_id text,
  kind text not null check (kind in ('headline', 'tag', 'link')),
  agent text not null check (agent in ('headlines', 'tags', 'links')),
  attempt integer not null check (attempt between 0 and 2),
  suggestion jsonb not null,
  review_status text not null check (review_status in ('accepted', 'rejected', 'unreviewed', 'withdrawn')),
  reviewed_by text check (reviewed_by in ('code', 'model')),
  reasons jsonb not null check (jsonb_typeof(reasons) = 'array'),
  generation_reason text,
  retryable boolean not null,
  is_current boolean not null,
  is_final_accepted boolean not null,
  primary key (run_id, version_id),
  unique (run_id, lineage_id, attempt),
  foreign key (run_id, parent_id) references public.agent_suggestions(run_id, version_id)
    deferrable initially deferred,
  check ((attempt = 0 and parent_id is null) or (attempt > 0 and parent_id is not null)),
  check ((kind = 'headline' and agent = 'headlines') or
         (kind = 'tag' and agent = 'tags') or (kind = 'link' and agent = 'links')),
  check ((review_status = 'withdrawn' and suggestion = 'null'::jsonb) or
         (review_status <> 'withdrawn' and
          ((kind in ('headline', 'tag') and jsonb_typeof(suggestion) = 'string') or
           (kind = 'link' and jsonb_typeof(suggestion) = 'object')))),
  check (not is_final_accepted or (is_current and review_status = 'accepted'))
);

create unique index agent_suggestions_current_idx
  on public.agent_suggestions (run_id, lineage_id) where is_current;

-- A fresh decision_id means a new editorial event. Reusing the same id is an
-- idempotent delivery retry, not permission to overwrite the earlier decision.
create table public.editor_decisions (
  decision_id uuid primary key,
  event_no bigint generated always as identity unique,
  run_id text not null,
  version_id text not null,
  decision text not null check (decision in ('accept', 'reject')),
  editor_id text not null check (length(btrim(editor_id)) between 1 and 120),
  note text check (length(note) <= 2000),
  decided_at timestamptz not null default clock_timestamp(),
  foreign key (run_id, version_id) references public.agent_suggestions(run_id, version_id)
);

create index editor_decisions_history_idx
  on public.editor_decisions (run_id, version_id, event_no desc);

create function public.keep_editor_decisions_append_only()
returns trigger language plpgsql as $$
begin
  raise exception 'Editor decisions are append-only; record a new decision instead.'
    using errcode = '55000';
end;
$$;

create trigger editor_decisions_append_only
  before update or delete on public.editor_decisions
  for each row execute function public.keep_editor_decisions_append_only();

-- No browser/Data API access is granted by this migration. The Python backend
-- uses DATABASE_URL. Authentication and UI policies belong to the UI task.
alter table public.agent_runs enable row level security;
alter table public.agent_suggestions enable row level security;
alter table public.editor_decisions enable row level security;

commit;
