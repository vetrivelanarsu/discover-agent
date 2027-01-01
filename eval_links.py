import argparse
import json
import os
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import psycopg
from dotenv import load_dotenv
from google import genai
from google.genai import errors
from pgvector.psycopg import register_vector

from rerank import (
    MODEL, MAX_OUTPUT_TOKENS, RequestBudget, SuggestedLink, api_error_message,
    rerank_article, retrieve_candidates, select_links,
)


CASES_PATH = Path(__file__).parent / "eval" / "link_cases.json"
RUNS_DIR = Path(__file__).parent / "eval" / "runs"
METRICS = ("should_link", "acceptable", "should_reject", "missed")
NO_LINK_METRICS = ("expect_none_pass", "expect_none_fail")
ALL_METRICS = METRICS + NO_LINK_METRICS


def positive_int(value: str) -> int:
    parsed = int(value)
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return parsed


def required_link_groups(case: dict[str, Any]) -> list[set[int]]:
    """Each disjoint group is one requirement, satisfied by any member."""
    used = set(
        case.get("should_link", [])
        + case.get("acceptable", [])
        + case.get("should_reject", [])
    )
    groups = []
    for ids in case.get("should_link_one_of", []):
        group = set(ids)
        if not group:
            raise ValueError("A should_link_one_of group must contain at least one id.")
        if len(group) != len(ids) or group & used:
            raise ValueError("Alternative link ids must be unique across groups and labels.")
        groups.append(group)
        used.update(group)
    return groups


def score(chosen_ids: list[int], case: dict[str, Any]) -> dict[str, int]:
    chosen = set(chosen_ids)
    should_link = set(case.get("should_link", []))
    groups = required_link_groups(case)
    satisfied_groups = sum(bool(chosen & group) for group in groups)
    expect_none = bool(case.get("expect_none"))
    return {
        "should_link": len(chosen & should_link) + satisfied_groups,
        "acceptable": len(chosen & set(case.get("acceptable", []))),
        "should_reject": len(chosen & set(case.get("should_reject", []))),
        "missed": len(should_link - chosen) + len(groups) - satisfied_groups,
        "expect_none_pass": int(expect_none and not chosen),
        "expect_none_fail": int(expect_none and bool(chosen)),
    }


def print_table(headers: list[str], rows: list[list[str]]) -> None:
    widths = [
        max(len(header), *(len(row[index]) for row in rows))
        for index, header in enumerate(headers)
    ]
    separator = "-+-".join("-" * width for width in widths)

    print(" | ".join(header.ljust(width) for header, width in zip(headers, widths)))
    print(separator)
    for row in rows:
        print(" | ".join(value.ljust(width) for value, width in zip(row, widths)))


def add_metrics(total: dict[str, int], result: dict[str, int]) -> None:
    for metric in ALL_METRICS:
        total[metric] += result[metric]


def format_frequencies(counts: Counter, total: int) -> str:
    if not counts:
        return "none"
    return ", ".join(
        f"{value}: {count}/{total}"
        for value, count in sorted(
            counts.items(),
            key=lambda item: (-item[1], str(item[0])),
        )
    )


def actual_model_label(requested_model: str, actual_model: str | None) -> str:
    if actual_model is None:
        return "none"
    if actual_model != requested_model:
        return f"{actual_model} (FALLBACK)"
    return actual_model


def safe_model_name(model: str) -> str:
    return "".join(character if character.isalnum() else "-" for character in model)


def saved_candidate(link: SuggestedLink, selected_ids: set[int]) -> dict[str, Any]:
    return {
        "id": link.id,
        "title": link.title,
        "label": link.classification,
        "usefulness": link.usefulness,
        "reason": link.reason,
        "similarity": link.similarity,
        "selected": link.id in selected_ids,
    }


def candidate_from_saved(candidate: dict[str, Any]) -> SuggestedLink:
    return SuggestedLink(
        id=candidate["id"],
        title=candidate.get("title", f"Article {candidate['id']}"),
        similarity=candidate["similarity"],
        classification=candidate["label"],
        usefulness=candidate["usefulness"],
        reason=candidate["reason"],
    )


def selected_ids_from_saved(run: dict[str, Any]) -> list[int]:
    candidates = [candidate_from_saved(candidate) for candidate in run["candidates"]]
    return [candidate.id for candidate in select_links(candidates)]


def save_run_file(run_data: dict[str, Any]) -> Path:
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = RUNS_DIR / f"{safe_model_name(run_data['model'])}-{timestamp}.json"
    path.write_text(json.dumps(run_data, indent=2), encoding="utf-8")
    return path


def collect_live_run_data(
    model: str, runs: int, article_id: int | None = None, max_requests: int = 3,
) -> tuple[dict[str, Any], Path]:
    cases = json.loads(CASES_PATH.read_text(encoding="utf-8"))
    if article_id is not None:
        if str(article_id) not in cases:
            raise ValueError(f"No golden case for article {article_id}.")
        cases = {str(article_id): cases[str(article_id)]}
    for case in cases.values():
        required_link_groups(case)
    planned_requests = len(cases) * runs
    if planned_requests > max_requests:
        raise ValueError(
            f"Evaluation needs at least {planned_requests} requests, exceeding "
            f"--max-requests {max_requests}. Select fewer cases/runs or explicitly "
            "increase the request budget."
        )
    budget = RequestBudget(max_requests=max_requests)
    print(
        f"Planned generations {planned_requests}, hard request limit {max_requests} "
        f"including fallback, output cap {MAX_OUTPUT_TOKENS} tokens per request.",
        flush=True,
    )
    run_data = {
        "version": 1,
        "model": model,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "runs": runs,
        "cases": {},
        "max_requests": max_requests,
    }

    with (
        psycopg.connect(os.environ["DATABASE_URL"]) as conn,
        genai.Client(api_key=os.environ["GEMINI_API_KEY"]) as client,
    ):
        register_vector(conn)

        for article_id_text, case in cases.items():
            article_id = int(article_id_text)
            _, _, candidates = retrieve_candidates(conn, article_id)
            case_data = {
                "case": case,
                "baseline_ids": [candidate.id for candidate in candidates[:3]],
                "runs": [],
            }
            run_data["cases"][article_id_text] = case_data

            for run_number in range(1, runs + 1):
                if runs > 1:
                    print(
                        f"Case {article_id_text}: reranker run "
                        f"{run_number}/{runs}",
                        flush=True,
                    )
                try:
                    reranked = rerank_article(
                        conn, client, article_id, model=model, budget=budget,
                    )
                except (errors.APIError, httpx.HTTPError, ValueError):
                    run_data["incomplete"] = True
                    run_data["requests_used"] = budget.used
                    print(f"Saved incomplete evaluation to {save_run_file(run_data)}")
                    raise
                selected_ids = {link.id for link in reranked.chosen}
                case_data["runs"].append(
                    {
                        "run_number": run_number,
                        "requested_model": reranked.requested_model,
                        "actual_model": reranked.model,
                        "requests": reranked.requests,
                        "token_usage": reranked.token_usage,
                        "candidates": [
                            saved_candidate(candidate, selected_ids)
                            for candidate in reranked.candidates
                        ],
                    }
                )
                print(f"Returned token usage: {json.dumps(reranked.token_usage)}", flush=True)

    run_data["requests_used"] = budget.used
    return run_data, save_run_file(run_data)


def load_replay_file(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("incomplete"):
        raise ValueError(
            "This evaluation stopped early. Its saved assessments remain "
            "available in the JSON file."
        )
    return data


def evaluate_run_data(
    run_data: dict[str, Any], current_cases: dict[str, Any] | None = None,
) -> None:
    cases = run_data["cases"]
    if current_cases is not None:
        missing = set(cases) - set(current_cases)
        if missing:
            raise ValueError(f"Current golden set is missing saved cases {sorted(missing)}.")
    labels = {
        article_id: current_cases[article_id] if current_cases is not None else case_data["case"]
        for article_id, case_data in cases.items()
    }
    for case in labels.values():
        required_link_groups(case)
    model = run_data["model"]
    rows = []
    stability_rows = []
    totals = {
        "baseline": {metric: 0 for metric in ALL_METRICS},
        "reranker": {metric: 0 for metric in ALL_METRICS},
    }
    total_models = {
        "baseline": Counter(),
        "reranker": Counter(),
    }
    total_evaluations = 0

    for article_id_text, case_data in cases.items():
        case = labels[article_id_text]
        reranker_runs = case_data["runs"]
        runs = len(reranker_runs)
        total_evaluations += runs

        baseline_ids = case_data["baseline_ids"]
        baseline_result = score(baseline_ids, case)
        baseline_metrics = {
            metric: baseline_result[metric] * runs for metric in ALL_METRICS
        }
        add_metrics(totals["baseline"], baseline_metrics)
        baseline_frequency = Counter({candidate_id: runs for candidate_id in baseline_ids})
        baseline_models = Counter({"similarity-only": runs})
        total_models["baseline"].update(baseline_models)

        reranker_metrics = {metric: 0 for metric in ALL_METRICS}
        reranker_frequency = Counter()
        reranker_models = Counter()

        for run in reranker_runs:
            reranked_ids = selected_ids_from_saved(run)
            reranker_frequency.update(reranked_ids)
            model_label = actual_model_label(
                run.get("requested_model", model),
                run.get("actual_model"),
            )
            reranker_models[model_label] += 1
            add_metrics(reranker_metrics, score(reranked_ids, case))

        add_metrics(totals["reranker"], reranker_metrics)
        total_models["reranker"].update(reranker_models)

        for method, requested_model, models, frequency, metrics in (
            (
                "baseline",
                "n/a",
                baseline_models,
                baseline_frequency,
                baseline_metrics,
            ),
            (
                "reranker",
                model,
                reranker_models,
                reranker_frequency,
                reranker_metrics,
            ),
        ):
            rows.append(
                [
                    article_id_text,
                    method,
                    requested_model,
                    format_frequencies(models, runs),
                    format_frequencies(frequency, runs),
                    *(f"{metrics[metric] / runs:.2f}" for metric in METRICS),
                ]
            )

        watched_ids = (
            case.get("should_link", [])
            + case.get("acceptable", [])
            + case.get("should_reject", [])
            + [
                candidate_id
                for group in case.get("should_link_one_of", [])
                for candidate_id in group
            ]
        )
        for candidate_id in dict.fromkeys(watched_ids):
            per_run = []
            appeared = False
            for run in reranker_runs:
                candidates_by_id = {
                    candidate["id"]: candidate for candidate in run["candidates"]
                }
                candidate = candidates_by_id.get(candidate_id)
                if candidate is None:
                    per_run.append("-")
                    continue
                appeared = True
                per_run.append(f"{candidate['label']} {candidate['usefulness']}")
            if appeared:
                stability_rows.append(
                    [article_id_text, str(candidate_id), ", ".join(per_run)]
                )

    if any(case.get("should_link_one_of") for case in labels.values()):
        print("\nEach alternative group counts as one required link, fulfilled by any member.")
    print("\nPer-case results")
    print_table(
        [
            "Case",
            "Method",
            "Requested model",
            "Actual model frequency",
            "Chosen id frequency",
            "Avg should",
            "Avg acceptable",
            "Avg reject",
            "Avg missed",
        ],
        rows,
    )

    total_rows = [
        [
            method,
            "n/a" if method == "baseline" else model,
            format_frequencies(total_models[method], total_evaluations),
            *(f"{totals[method][metric] / run_data['runs']:.2f}" for metric in METRICS),
        ]
        for method in ("baseline", "reranker")
    ]
    print("\nAverage totals per run")
    print_table(
        [
            "Method",
            "Requested model",
            "Actual model frequency",
            "Avg should",
            "Avg acceptable",
            "Avg reject",
            "Avg missed",
        ],
        total_rows,
    )

    no_link_rows = [
        [
            method,
            f"{totals[method]['expect_none_pass'] / run_data['runs']:.2f}",
            f"{totals[method]['expect_none_fail'] / run_data['runs']:.2f}",
        ]
        for method in ("baseline", "reranker")
    ]
    print("\nNo-link expectation totals per run")
    print_table(["Method", "Avg expect-none pass", "Avg expect-none fail"], no_link_rows)

    print("\nStability by case")
    print_table(["Case", "Candidate", "Label/usefulness by run"], stability_rows)

    if len(total_models["reranker"]) > 1:
        print(
            "\nWarning: reranker averages include results from different actual "
            "models, which are not directly comparable."
        )


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(description="Evaluate internal link retrieval")
    parser.add_argument(
        "--model",
        default=MODEL,
        help=f"Gemini model to use (default: {MODEL})",
    )
    parser.add_argument(
        "--runs",
        type=positive_int,
        default=1,
        help="Number of times to rerank each case (default: 1)",
    )
    parser.add_argument(
        "--article-id", type=positive_int,
        help="Evaluate one golden case to conserve quota",
    )
    parser.add_argument(
        "--max-requests", type=positive_int, default=3,
        help="Hard generation request limit, including fallback (default: 3)",
    )
    parser.add_argument(
        "--replay",
        type=Path,
        help="Replay a saved eval run without calling Gemini",
    )
    parser.add_argument(
        "--use-current-cases", action="store_true",
        help="Score saved assessments against today's golden labels (requires --replay)",
    )
    args = parser.parse_args()
    if args.use_current_cases and args.replay is None:
        parser.error("--use-current-cases requires --replay")

    try:
        if args.replay:
            current_cases = None
            if args.use_current_cases:
                current_cases = json.loads(CASES_PATH.read_text(encoding="utf-8"))
                print(f"Using current golden labels from {CASES_PATH}")
            else:
                print("Using golden labels stored in the saved evaluation")
            evaluate_run_data(load_replay_file(args.replay), current_cases)
            return
        run_data, saved_path = collect_live_run_data(
            args.model, args.runs, args.article_id, args.max_requests,
        )
    except errors.APIError as exc:
        print(api_error_message(exc))
        raise SystemExit(1) from None
    except httpx.HTTPError:
        print("Gemini connection failed. Stopped without retrying.")
        raise SystemExit(1) from None
    except ValueError as exc:
        print(exc)
        raise SystemExit(1) from None
    print(f"\nSaved run file: {saved_path}")
    evaluate_run_data(run_data)


if __name__ == "__main__":
    main()
