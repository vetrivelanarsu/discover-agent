"""Measure pipeline elapsed time and estimate Gemini text costs without API calls."""

import argparse
import json
import time
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field


DEFAULT_PRICING = Path(__file__).parent / "config" / "pricing_v1.json"
BillingTier = Literal["unknown", "free", "paid"]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class ModelRate(StrictModel):
    input_per_million: Decimal = Field(ge=0)
    output_per_million: Decimal = Field(ge=0)
    free_tier_available: bool = Field(strict=True)


class Pricing(StrictModel):
    schema_version: Literal["pricing_v1"]
    as_of: date
    currency: Literal["USD"]
    basis: Literal["standard_uncached_text"]
    source: str = Field(min_length=1)
    models: dict[str, ModelRate]


class AttemptCost(StrictModel):
    attempt_id: str
    requests: int = Field(ge=0)
    input_tokens: int | None = Field(default=None, ge=0)
    output_tokens_including_thinking: int | None = Field(default=None, ge=0)
    paid_reference_usd: Decimal | None = Field(default=None, ge=0)
    reason: str | None = None


class CostSummary(StrictModel):
    currency: Literal["USD"] = "USD"
    billing_tier: BillingTier = "unknown"
    basis: Literal["standard_uncached_text"] = "standard_uncached_text"
    pricing_as_of: date
    pricing_source: str
    model: str
    rate: ModelRate | None = None
    requests: int = Field(ge=0)
    priced_requests: int = Field(ge=0)
    unknown_requests: int = Field(ge=0)
    paid_reference_usd: Decimal | None = Field(default=None, ge=0)
    known_paid_reference_usd: Decimal = Field(default=Decimal(0), ge=0)
    estimated_cost_usd: Decimal | None = Field(default=None, ge=0)
    known_cost_usd: Decimal | None = Field(default=None, ge=0)
    complete: bool = False
    reason: str | None = None
    attempts: list[AttemptCost] = Field(default_factory=list)


class RunMetrics(StrictModel):
    schema_version: Literal["run_metrics_v1"] = "run_metrics_v1"
    started_at: AwareDatetime | None = None
    finished_at: AwareDatetime | None = None
    elapsed_seconds: float | None = Field(default=None, ge=0)
    timing_scope: Literal["pipeline", "connection_setup", "not_recorded"] = "not_recorded"
    dry_run: bool = False
    cost: CostSummary


class RunTimer:
    """Wall-clock labels and monotonic duration for one pipeline invocation."""

    def __init__(self):
        self.started_at = datetime.now(timezone.utc)
        self.started_clock = time.perf_counter()

    def finish(self, state, pricing, billing_tier="unknown", dry_run=False, scope="pipeline"):
        # Stop the timer before formatting/estimating costs or saving output.
        elapsed = max(0.0, time.perf_counter() - self.started_clock)
        finished_at = datetime.now(timezone.utc)
        state.metrics = RunMetrics(
            started_at=self.started_at, finished_at=finished_at, elapsed_seconds=elapsed,
            timing_scope=scope, dry_run=dry_run, cost=estimate_cost(state, pricing, billing_tier),
        )
        return state


def load_pricing(path=DEFAULT_PRICING):
    return Pricing.model_validate_json(Path(path).read_text(encoding="utf-8"))


def resolve_pricing(pricing, billing_tier):
    if billing_tier not in ("unknown", "free", "paid"):
        raise ValueError("Unknown billing tier.")
    return load_pricing() if pricing is None else Pricing.model_validate(pricing)


def token_counts(usage):
    """Infer output from a complete total for this text-only, tool-free pipeline."""
    names = ("prompt_token_count", "candidates_token_count", "thoughts_token_count", "total_token_count")
    for name in names:
        value = usage.get(name)
        if value is not None and (type(value) is not int or value < 0):
            return None
    prompt, candidates, thoughts, total = (usage.get(name) for name in names)
    if prompt is None:
        return None
    if total is not None:
        output = total - prompt
        if output < 0 or (candidates is not None and candidates > output) or (thoughts is not None and thoughts > output):
            return None
        if candidates is not None and thoughts is not None and output != candidates + thoughts:
            return None
        return prompt, output
    if candidates is None or thoughts is None:
        return None
    return prompt, candidates + thoughts


def estimate_cost(state, pricing, billing_tier="unknown"):
    if billing_tier not in ("unknown", "free", "paid"):
        raise ValueError("Unknown billing tier.")
    model = state.requested_model.removeprefix("models/")
    rate = pricing.models.get(model)
    records = [(item.attempt_id, item) for item in state.model_attempts] if state.model_attempts else list(state.stages.items())
    attempts, priced_requests, subtotal, recorded_requests = [], 0, Decimal(0), 0
    for name, record in records:
        requests = record.requests
        recorded_requests += requests
        entry = AttemptCost(attempt_id=name, requests=requests)
        if requests == 0:
            entry.paid_reference_usd = Decimal(0)
        elif requests != 1:
            entry.reason = "Combined requests cannot be priced individually."
        elif rate is None:
            entry.reason = "No price is configured for this exact model."
        else:
            counts = token_counts(record.token_usage)
            if counts is None:
                entry.reason = "Usage is missing or inconsistent; unknown tokens are not zero."
            else:
                entry.input_tokens, entry.output_tokens_including_thinking = counts
                entry.paid_reference_usd = (Decimal(counts[0]) * rate.input_per_million + Decimal(counts[1]) * rate.output_per_million) / Decimal(1_000_000)
                subtotal += entry.paid_reference_usd
                priced_requests += 1
        attempts.append(entry)
    consistent = recorded_requests == state.requests
    if not consistent:
        # Do not trust a partial/contradictory ledger as a complete total.
        priced_requests = 0
        subtotal = Decimal(0)
    unknown = state.requests - priced_requests
    reference = subtotal if not unknown and consistent else None
    estimate, known, reason = None, None, None
    if not consistent:
        reason = "Request count does not match the attempt ledger."
    elif state.requests == 0:
        estimate = known = Decimal(0)
    elif billing_tier == "unknown":
        reason = "Billing tier is unspecified; the paid reference is not an invoice."
    elif billing_tier == "free" and (rate is None or not rate.free_tier_available):
        reason = "Free-tier availability is not configured for this model."
    else:
        known = Decimal(0) if billing_tier == "free" else subtotal
        estimate = known if not unknown else None
        if unknown:
            reason = "Some requests have unknown usage or pricing; only a subtotal is available."
    return CostSummary(
        billing_tier=billing_tier, pricing_as_of=pricing.as_of, pricing_source=pricing.source,
        model=model, rate=rate, requests=state.requests, priced_requests=priced_requests,
        unknown_requests=unknown, paid_reference_usd=reference, known_paid_reference_usd=subtotal,
        estimated_cost_usd=estimate, known_cost_usd=known, complete=estimate is not None,
        reason=reason, attempts=attempts,
    )


def print_metrics(metrics):
    if metrics is None:
        print("Cost and elapsed time were not recorded for this run.")
        return
    if metrics.elapsed_seconds is None:
        print("Elapsed time not recorded for this saved run.")
    else:
        label = "Dry-run preparation" if metrics.dry_run else "Pipeline" if metrics.timing_scope == "pipeline" else "Connection setup"
        print(f"{label} elapsed {metrics.elapsed_seconds:.3f}s; output saving is excluded.")
    cost = metrics.cost
    estimate = "unknown" if cost.estimated_cost_usd is None else f"USD {cost.estimated_cost_usd:.8f}"
    print(f"Estimated API cost {estimate}; billing tier {cost.billing_tier}.")
    print(f"Known uncached paid reference USD {cost.known_paid_reference_usd:.8f}; priced requests {cost.priced_requests}/{cost.requests}.")
    print(f"Price snapshot {cost.pricing_as_of}; reference uses standard text rates, including thinking output.")
    if cost.reason:
        print(cost.reason)


def main(argv=None):
    # Local import avoids a dependency cycle with the stored state schema.
    from shared_state import RunState

    parser = argparse.ArgumentParser(description="Inspect/re-estimate saved run metrics offline; never re-run agents")
    parser.add_argument("run", type=Path)
    parser.add_argument("--pricing", type=Path, help="Override the saved/default price snapshot")
    parser.add_argument("--billing-tier", choices=("unknown", "free", "paid"), help="Declare billing tier; defaults to the saved declaration or unknown")
    parser.add_argument("--output", type=Path, help="Write a separate metrics report without changing the run")
    args = parser.parse_args(argv)
    try:
        state = RunState.model_validate_json(args.run.read_text(encoding="utf-8"))
        if state.metrics is not None and args.pricing is None and args.billing_tier is None:
            metrics = state.metrics
        else:
            if args.pricing:
                pricing = load_pricing(args.pricing)
            elif state.metrics:
                saved = state.metrics.cost
                pricing = Pricing(schema_version="pricing_v1", as_of=saved.pricing_as_of,
                                  source=saved.pricing_source, currency=saved.currency, basis=saved.basis,
                                  models={saved.model: saved.rate} if saved.rate else {})
            else:
                pricing = load_pricing()
            tier = args.billing_tier or (state.metrics.cost.billing_tier if state.metrics else "unknown")
            cost = estimate_cost(state, pricing, tier)
            metrics = state.metrics.model_copy(update={"cost": cost}) if state.metrics else RunMetrics(cost=cost, dry_run=state.status == "planned")
        print_metrics(metrics)
        if args.output:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            report = {"schema_version": "run_metrics_report_v1", "run_id": state.run_id, "run_status": state.status,
                      "metrics": metrics.model_dump(mode="json")}
            with args.output.open("x", encoding="utf-8") as handle:
                json.dump(report, handle, indent=2)
            print(f"Saved {args.output}")
        return 0
    except (OSError, ValueError, TypeError):
        print("Could not read valid run/pricing data or write a new report. The saved run was not changed.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
