"""Bounded editorial regeneration shared by the sequential and graph pipelines."""

import headlines
import regenerate
import reviewer
import tagger
from shared_state import RegenerationRound, SuggestionVersion


AGENT_FOR_KIND = {"headline": "headlines", "tag": "tags", "link": "links"}


def validate_round_limit(limit):
    if type(limit) is not int or limit not in (0, 1, 2):
        raise ValueError("Regeneration is limited to zero, one or two extra rounds.")


def seed_history(state):
    """Assign stable lineages once, including code rejections omitted from review."""
    if state.suggestion_history:
        return
    items = list(state.review.items) if state.review else []
    if not state.review and state.review_input:
        for kind, values in (
            ("headline", [item.text for item in state.review_input.headlines]),
            ("tag", state.review_input.tags), ("link", state.review_input.links),
        ):
            items.extend(reviewer.ReviewedItem(
                suggestion_id=f"{kind}-{index + 1}", kind=kind, suggestion=value,
                reasons=["No valid model review is available for this suggestion."],
            ) for index, value in enumerate(values))
    for kind in AGENT_FOR_KIND:
        group = [item for item in items if item.kind == kind]
        for item in group:
            add_initial(state, kind, item.suggestion, item.status, item.reviewed_by, item.reasons, item.suggestion_id)
        if kind == "headline" and state.headlines:
            for item in state.headlines.rejected:
                add_initial(state, kind, item.text, "rejected", "code", item.reasons)
        if kind == "tag" and state.tags:
            for item in state.tags.rejected:
                add_initial(state, kind, item.tag, "rejected", "code", item.reasons)


def add_initial(state, kind, suggestion, status, reviewed_by, reasons, review_id=None):
    index = 1 + sum(item.kind == kind for item in state.suggestion_history)
    lineage = f"{kind}-{index}"
    item = SuggestionVersion(
        version_id=f"{lineage}-v0", lineage_id=lineage, initial_review_id=review_id,
        kind=kind, agent=AGENT_FOR_KIND[kind], attempt=0, suggestion=suggestion,
        status=status, reviewed_by=reviewed_by, reasons=list(reasons),
    )
    state.suggestion_history.append(item)
    state.current_suggestion_ids.append(item.version_id)


def current_items(state):
    by_id = {item.version_id: item for item in state.suggestion_history}
    return [by_id[version_id] for version_id in state.current_suggestion_ids]


def update_final_selection(state):
    state.final_accepted_ids = [item.version_id for item in current_items(state) if item.status == "accepted"]


def unchanged(parent, replacement):
    if parent.kind == "headline":
        normalize = lambda text: headlines.comparison_text(text).rstrip(".!?…")
        return normalize(parent.suggestion) == normalize(replacement)
    return parent.suggestion == replacement


def apply_replacements(state, response, rejected, round_record):
    decisions = {decision.replaces_id: decision for decision in response.decisions}
    new_items = []
    for parent in rejected:
        decision = decisions[parent.version_id]
        replacement = decision.replacement
        if isinstance(replacement, headlines.HeadlineDraft):
            replacement = replacement.text
        elif isinstance(replacement, reviewer.ReviewLink):
            replacement = reviewer.ReviewLink.model_validate(replacement.model_dump())
        is_unchanged = replacement is not None and unchanged(parent, replacement)
        item = SuggestionVersion(
            version_id=f"{parent.lineage_id}-v{parent.attempt + 1}",
            lineage_id=parent.lineage_id, parent_id=parent.version_id,
            kind=parent.kind, agent=parent.agent, attempt=parent.attempt + 1,
            suggestion=replacement,
            status="withdrawn" if replacement is None else "rejected" if is_unchanged else "unreviewed",
            reviewed_by="model" if replacement is None else "code" if is_unchanged else None,
            reasons=[decision.reason] if replacement is None else ["Replacement is unchanged; no further regeneration for this item."] if is_unchanged else [],
            generation_reason=decision.reason, retryable=not (replacement is None or is_unchanged),
        )
        state.suggestion_history.append(item)
        index = state.current_suggestion_ids.index(parent.version_id)
        state.current_suggestion_ids[index] = item.version_id
        round_record.replacement_ids.append(item.version_id)
        new_items.append(item)
    return new_items


def as_reviewed_item(item):
    return reviewer.ReviewedItem(
        suggestion_id=item.version_id, kind=item.kind, suggestion=item.suggestion,
        status=item.status, reviewed_by=item.reviewed_by, reasons=item.reasons,
    )


def check_replacements(state, new_items, accepted, targets):
    """Check the combined selection, applying verdicts only to new versions."""
    active = accepted + [item for item in new_items if item.status == "unreviewed"]
    ordered = [item for kind in AGENT_FOR_KIND for item in active if item.kind == kind]
    submission = reviewer.ReviewInput(
        article_id=state.article_id,
        headlines=[headlines.HeadlineDraft(text=item.suggestion) for item in ordered if item.kind == "headline"],
        tags=[item.suggestion for item in ordered if item.kind == "tag"],
        links=[item.suggestion for item in ordered if item.kind == "link"],
    )
    checked = reviewer.check_suggestions(submission, targets, tagger.load_vocabulary())
    for item, verdict in zip(ordered, checked, strict=True):
        if item.status == "accepted":
            continue
        if verdict.status == "rejected":
            item.status, item.reviewed_by, item.reasons = "rejected", "code", verdict.reasons
    return [item for item in new_items if item.status == "unreviewed"]


def run_round(state, factory, budget, rejected, number):
    # Local import keeps the agent modules independent of the pipeline controller.
    from orchestrate import record_attempt, refresh_usage, safe_error

    record = RegenerationRound(number=number, rejected_ids=[item.version_id for item in rejected])
    state.regeneration_rounds.append(record)
    accepted = [item for item in current_items(state) if item.status == "accepted"]
    targets = {
        item.id: reviewer.ArticleEvidence(id=item.id, title=item.title, body=item.body)
        for item in state.link_candidates
    }
    new_items = []
    local_budget = None
    stage = None
    try:
        # Build every generator prompt before spending on this round.
        groups = {name: [item for item in rejected if item.agent == name] for name in regenerate.SCHEMAS}
        prompts = {name: regenerate.build_prompt(state, name, group, accepted) for name, group in groups.items() if group}
        for stage, prompt in prompts.items():
            local_budget = budget.for_stage(f"{state.run_id}:{number}:{stage}", regenerate.OUTPUT_CAPS[stage])
            with factory() as client:
                response = regenerate.generate(client, state.requested_model, prompt, regenerate.SCHEMAS[stage],
                                               local_budget, regenerate.OUTPUT_CAPS[stage])
            regenerate.validate_replacements(response, groups[stage])
            new_items.extend(apply_replacements(state, response, groups[stage], record))
            attempt = record_attempt(state, stage, number, local_budget, "completed",
                                     prompt_version=regenerate.PROMPT_PATHS[stage].stem)
            record.attempt_ids.append(attempt.attempt_id)
            local_budget = None

        pending = check_replacements(state, new_items, accepted, targets)
        if pending:
            stage = "review"
            local_budget = budget.for_stage(f"{state.run_id}:{number}:review", regenerate.OUTPUT_CAPS[stage])
            pending_review = [as_reviewed_item(item) for item in pending]
            prompt = reviewer.build_prompt(
                state.source, pending_review, targets, tagger.load_vocabulary(),
                accepted_context=[as_reviewed_item(item) for item in accepted],
                prompt_path=regenerate.PROMPT_PATHS[stage],
            )
            with factory() as client:
                response = regenerate.generate(client, state.requested_model, prompt, reviewer.ReviewResponse,
                                               local_budget, regenerate.OUTPUT_CAPS[stage])
            reviewer.validate_decisions(response, pending_review)
            decisions = {decision.suggestion_id: decision for decision in response.decisions}
            for item in pending:
                decision = decisions[item.version_id]
                item.status = "accepted" if decision.verdict == "accept" else "rejected"
                item.reviewed_by, item.reasons = "model", [decision.reason]
            attempt = record_attempt(state, stage, number, local_budget, "completed",
                                     prompt_version=regenerate.PROMPT_PATHS[stage].stem)
            record.attempt_ids.append(attempt.attempt_id)
            local_budget = None
        record.status = "completed"
        return True
    except Exception as exc:  # pylint: disable=broad-exception-caught  # Preserve safe failure reporting.
        budget.stop()
        message = safe_error(exc)
        if local_budget is not None:
            attempt = record_attempt(state, stage, number, local_budget, "failed", error=message,
                                     prompt_version=regenerate.PROMPT_PATHS[stage].stem)
            record.attempt_ids.append(attempt.attempt_id)
        record.status, record.error = "failed", message
        for item in new_items:
            if item.status == "unreviewed":
                item.reasons = ["No valid model review is available for this replacement."]
        state.status, state.error, state.loop_stop_reason = "incomplete", message, "failure"
        return False
    finally:
        refresh_usage(state)
        update_final_selection(state)


def finish_pipeline(state, factory, budget, max_regenerations, dry_run=False):
    from orchestrate import refresh_usage

    state.max_regenerations = max_regenerations
    if dry_run:
        state.loop_stop_reason = "dry_run" if state.status == "planned" else "failure"
        return state
    seed_history(state)
    update_final_selection(state)
    refresh_usage(state)
    if state.status != "complete" or budget.stopped:
        state.loop_stop_reason = "failure"
        return state
    if not max_regenerations:
        state.loop_stop_reason = "disabled"
        return state

    while True:
        current = current_items(state)
        rejected = [item for item in current if item.status == "rejected" and item.retryable]
        if not rejected:
            state.loop_stop_reason = "withdrawn_or_unchanged" if any(item.status in {"withdrawn", "rejected"} for item in current) else "no_rejections"
            break
        if len(state.regeneration_rounds) >= max_regenerations or any(item.attempt >= 2 for item in rejected):
            state.loop_stop_reason = "iteration_limit"
            break
        if not state.token_usage_complete["total_token_count"]:
            state.loop_stop_reason = "unknown_total_usage"
            break
        agents = {item.agent for item in rejected}
        calls_needed = len(agents) + 1
        output_needed = sum(regenerate.OUTPUT_CAPS[name] for name in agents) + reviewer.MAX_OUTPUT_TOKENS
        if budget.max_requests - budget.used < calls_needed or budget.max_output_tokens - budget.output_tokens_used < output_needed:
            state.loop_stop_reason = "budget_limit"
            break
        if not run_round(state, factory, budget, rejected, len(state.regeneration_rounds) + 1):
            break
    return state
