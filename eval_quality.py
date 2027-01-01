"""Prepare masked human evaluations and score completed ratings without API calls."""

import argparse
import hashlib
import json
import random
from collections import Counter, defaultdict
from pathlib import Path
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from headlines import HeadlineResult
from reviewer import ArticleEvidence, ReviewLink, ReviewResult
from shared_state import RunState
from tagger import VOCABULARY_PATH, load_vocabulary


ROOT = Path(__file__).resolve().parent
RUBRIC_VERSION = "quality_rubric_v1"
TEMPLATE = ROOT / "eval" / "rating_page.html"


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ReviewFile(StrictModel):
    path: str
    cohort: Literal["manual_smoke", "pipeline"]


class Inputs(StrictModel):
    schema_version: Literal["quality_inputs_v1"]
    corpus: str
    headline_runs: list[str]
    review_runs: list[ReviewFile]
    previously_exposed_article_ids: list[int] = Field(default_factory=list)
    golden_links: str | None = None


class Rating(StrictModel):
    item_id: str
    accuracy: Literal["supported", "unsupported", "unsure"] | None = None
    clarity: int | None = Field(default=None, strict=True, ge=1, le=5)
    usefulness: int | None = Field(default=None, strict=True, ge=1, le=5)
    decision: Literal["accept", "reject", "unsure"] | None = None
    familiarity: Literal["seen", "new", "unsure"] | None = None
    note: str = Field(default="", strict=True, max_length=2000)


class Ratings(StrictModel):
    schema_version: Literal["quality_ratings_v1"]
    package_id: str
    rubric_version: Literal["quality_rubric_v1"]
    section: Literal["headlines", "reviewer"]
    rater: str = Field(default="", strict=True, max_length=120)
    ratings: list[Rating]


def read_json(path):
    path = Path(path)
    if path.stat().st_size > 20_000_000:
        raise ValueError("An evaluation input exceeds the 20 MB file limit.")
    return json.loads(path.read_text(encoding="utf-8"))


def opaque_id():
    return uuid4().hex


def unique_files(paths, base):
    seen = set()
    for name in paths:
        path = base / name
        data = read_json(path)
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if digest not in seen:
            seen.add(digest)
            yield name, data


def verify_source(result, source):
    if result.article_id != source.id or result.source_title != source.title:
        raise ValueError("Saved output and article snapshot identifiers/titles do not match.")
    if not source.body.strip():
        raise ValueError("An article snapshot has no body evidence.")


def hide_heading(source):
    lines = source.body.splitlines(keepends=True)
    first = next((index for index, line in enumerate(lines) if line.strip()), None)
    removed = first is not None and lines[first].strip() == source.title.strip()
    if removed:
        del lines[first]
    body = "".join(lines).strip()
    # Never silently rewrite substantive sentences to hide an origin cue.
    if source.title.strip() and source.title.strip() in body:
        raise ValueError("The source title appears elsewhere in the body; inspect the evidence before masking it.")
    if not body:
        raise ValueError("No body remains after hiding the source heading.")
    return body, removed


def excerpt(article, info):
    if article.id != info.article_id or not 0 < info.body_chars <= len(article.body):
        raise ValueError("Saved excerpt metadata does not match available evidence.")
    if not info.body_truncated and len(article.body) != info.body_chars:
        raise ValueError("Untruncated evidence length differs from the saved response metadata.")
    return {"title": article.title, "body": article.body[:info.body_chars], "truncated": info.body_truncated}


def load_headlines(spec, base, corpus):
    cases = {}
    for name, data in unique_files(spec.headline_runs, base):
        if data.get("schema_version") == "run_v1":
            state = RunState.model_validate(data)
            result, source = state.headlines, state.source
            if result is None:
                continue
            if source is None:
                raise ValueError("A headline run is missing its source snapshot.")
        else:
            result = HeadlineResult.model_validate(data)
            source = corpus[result.article_id]
        verify_source(result, source)
        if not 0 < result.body_chars_supplied <= len(source.body) or (not result.body_truncated and result.body_chars_supplied != len(source.body)):
            raise ValueError("Headline output evidence length differs from the available article snapshot.")
        if source.id in cases and cases[source.id]["source"] != source:
            raise ValueError("Different source snapshots cannot share one comparison case.")
        case = cases.setdefault(source.id, {"source": source, "texts": {source.title: [{"origin": "original"}]}})
        for item in [*result.ready_for_review, *result.rejected]:
            reference = {"origin": "generated", "model": result.model, "prompt": result.prompt_version, "file": name,
                         "generation_body_chars": result.body_chars_supplied, "generation_body_truncated": result.body_truncated}
            references = case["texts"].setdefault(item.text, [])
            if reference not in references:
                references.append(reference)
    return cases


def load_reviews(spec, base, corpus):
    cases, excluded, seen = [], Counter(), set()
    for entry in spec.review_runs:
        data = read_json(base / entry.path)
        raw = (base / entry.path).read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if digest in seen:
            continue
        seen.add(digest)
        targets = dict(corpus)
        if data.get("schema_version") == "run_v1":
            state = RunState.model_validate(data)
            result, source = state.review, state.source
            if result is None:
                excluded["unreviewed"] += sum(item.status == "unreviewed" for item in state.suggestion_history)
                excluded["runs_without_review"] += 1
                continue
            if source is None:
                raise ValueError("A reviewed run is missing source evidence.")
            targets = {item.id: ArticleEvidence(id=item.id, title=item.title, body=item.body) for item in state.link_candidates}
            targets.update(state.link_evidence)
            provenance = "same_run_snapshot"
        else:
            result = ReviewResult.model_validate(data)
            source = corpus[result.article_id]
            provenance = "reconstructed_snapshot"
        verify_source(result, source)
        if result.prompt_version != "reviewer_v1" or result.vocabulary_version != VOCABULARY_PATH.stem:
            raise ValueError("The rating rubric does not cover this Reviewer or vocabulary version.")
        evidence = excerpt(source, result.source_excerpt)
        target_info = {item.article_id: item for item in result.link_excerpts}
        items = []
        for item in result.items:
            if item.status == "unreviewed":
                excluded["unreviewed"] += 1
                continue
            if item.reviewed_by != "model":
                excluded["code_only"] += 1
                continue
            if not result.model:
                raise ValueError("A model verdict is missing its model identifier.")
            public = {"kind": item.kind}
            if isinstance(item.suggestion, ReviewLink):
                public["text"] = targets[item.suggestion.id].title
                public["target"] = excerpt(targets[item.suggestion.id], target_info[item.suggestion.id])
                public["proposed_category"] = item.suggestion.classification
                public["proposed_usefulness"] = item.suggestion.usefulness
            else:
                public["text"] = item.suggestion
            private = {"article_id": source.id, "file": entry.path, "cohort": entry.cohort,
                       "model": result.model, "prompt": result.prompt_version,
                       "machine_verdict": item.status, "machine_reasons": item.reasons,
                       "suggestion": item.model_dump(mode="json"), "evidence_provenance": provenance}
            items.append((public, private))
        if items:
            cases.append({"source": source, "evidence": evidence, "items": items})
    return cases, dict(excluded)


def prepare(manifest, rng=None):
    manifest = Path(manifest)
    spec = Inputs.model_validate(read_json(manifest))
    base = manifest.parent
    corpus_data = read_json(base / spec.corpus)
    corpus = {item["id"]: ArticleEvidence(id=item["id"], title=item["title"], body=item["body"]) for item in corpus_data["articles"]}
    if len(corpus) != len(corpus_data["articles"]):
        raise ValueError("Duplicate article identifiers in corpus snapshot.")
    randomizer = rng if rng is not None else random.SystemRandom()
    package_id = opaque_id()
    packets = {section: {"schema_version": "quality_packet_v1", "package_id": package_id,
                         "rubric_version": RUBRIC_VERSION, "section": section, "cases": []}
               for section in ("headlines", "reviewer")}
    key = {"schema_version": "quality_key_v1", "package_id": package_id, "rubric_version": RUBRIC_VERSION,
           "items": {}, "cases": {}, "excluded": {}, "golden_link_comparisons": []}
    for case in load_headlines(spec, base, corpus).values():
        source = case["source"]
        body, removed = hide_heading(source)
        case_id = opaque_id()
        public = {"id": case_id, "source_body": body, "heading_removed": removed, "items": []}
        key["cases"][case_id] = {"article_id": source.id, "previously_exposed": source.id in spec.previously_exposed_article_ids}
        for text, origins in case["texts"].items():
            item_id = opaque_id()
            public["items"].append({"id": item_id, "kind": "headline", "text": text})
            key["items"][item_id] = {"section": "headlines", "case_id": case_id, "origins": origins}
        randomizer.shuffle(public["items"])
        packets["headlines"]["cases"].append(public)
    reviews, key["excluded"] = load_reviews(spec, base, corpus)
    golden = read_json(base / spec.golden_links) if spec.golden_links else {}
    for case in reviews:
        source, case_id = case["source"], opaque_id()
        public = {"id": case_id, "source_title": case["evidence"]["title"], "source_body": case["evidence"]["body"],
                  "source_truncated": case["evidence"]["truncated"], "items": []}
        public["evidence_note"] = ("Evidence reconstructed from a saved corpus snapshot; exact original request text is unavailable."
                                   if case["items"][0][1]["evidence_provenance"] == "reconstructed_snapshot"
                                   else "Evidence taken from the saved run snapshot.")
        key["cases"][case_id] = {"article_id": source.id, "previously_exposed": source.id in spec.previously_exposed_article_ids}
        for display, private in case["items"]:
            item_id = opaque_id()
            public["items"].append({"id": item_id, **display})
            key["items"][item_id] = {"section": "reviewer", "case_id": case_id, **private}
            if display["kind"] == "link":
                target_id = private["suggestion"]["suggestion"]["id"]
                labels = golden.get(str(source.id), {})
                expected = "accept" if target_id in labels.get("should_link", []) else "reject" if target_id in labels.get("should_reject", []) else None
                if expected:
                    key["golden_link_comparisons"].append({"article_id": source.id, "target_id": target_id,
                        "expected": expected, "machine_verdict": private["machine_verdict"], "cohort": private["cohort"],
                        "label_source": spec.golden_links})
        randomizer.shuffle(public["items"])
        packets["reviewer"]["cases"].append(public)
    for packet in packets.values():
        randomizer.shuffle(packet["cases"])
        packet["notice"] = "Pilot using saved examples. Masked labels do not erase prior familiarity. Mark remembered items honestly."
    packets["reviewer"]["tag_definitions"] = load_vocabulary()
    if not key["items"]:
        raise ValueError("No eligible saved items were found.")
    key["packets"] = packets
    return key


def blank_ratings(packet):
    return Ratings(schema_version="quality_ratings_v1", package_id=packet["package_id"],
                   rubric_version=RUBRIC_VERSION, section=packet["section"],
                   ratings=[Rating(item_id=item["id"]) for case in packet["cases"] for item in case["items"]]).model_dump(mode="json")


def write_package(key, directory):
    directory = Path(directory)
    if directory.exists():
        raise ValueError("Output directory already exists; use a new directory to preserve previous ordering and ratings.")
    template = TEMPLATE.read_text(encoding="utf-8")
    if template.count("__PACKET_JSON__") != 1:
        raise ValueError("Rating page template is invalid.")
    directory.mkdir(parents=True)
    (directory / "answer_key.json").write_text(json.dumps(key, ensure_ascii=False, indent=2), encoding="utf-8")
    for section, packet in key["packets"].items():
        payload = json.dumps(packet, ensure_ascii=True).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")
        (directory / f"{section}.html").write_text(template.replace("__PACKET_JSON__", payload), encoding="utf-8")
        (directory / f"{section}_ratings.blank.json").write_text(json.dumps(blank_ratings(packet), indent=2), encoding="utf-8")


def load_ratings(key, paths):
    ratings, raters, sections = {}, {}, set()
    for path in paths:
        data = Ratings.model_validate(read_json(path))
        if data.package_id != key["package_id"] or data.rubric_version != key["rubric_version"]:
            raise ValueError("Ratings belong to a different package or rubric.")
        if data.section in sections:
            raise ValueError("Provide at most one ratings file per section.")
        sections.add(data.section)
        raters[data.section] = data.rater.strip() or None
        for row in data.ratings:
            if row.item_id in ratings or row.item_id not in key["items"] or key["items"][row.item_id]["section"] != data.section:
                raise ValueError("Duplicate, unknown or wrong-section rating identifier.")
            if data.section == "headlines" and row.decision is not None:
                raise ValueError("Headline ratings cannot contain Reviewer judgments.")
            if data.section == "reviewer" and any(value is not None for value in (row.accuracy, row.clarity, row.usefulness)):
                raise ValueError("Reviewer ratings cannot contain headline scores.")
            if any(value is not None for value in (row.accuracy, row.clarity, row.usefulness, row.decision, row.familiarity)) or row.note:
                if not data.rater.strip():
                    raise ValueError("Human ratings require a rater name.")
            ratings[row.item_id] = row
    return ratings, raters


def ratio(numerator, denominator):
    return {"numerator": numerator, "denominator": denominator,
            "value": numerator / denominator if denominator else None}


def average(values):
    values = [value for value in values if value is not None]
    return {"n": len(values), "mean": sum(values) / len(values) if values else None}


def headline_summary(rows):
    support = Counter(row.accuracy for _, row in rows)
    return {"texts": len(rows), "source_articles": len({article for article, _ in rows}),
            "clarity": average([row.clarity for _, row in rows]),
            "usefulness": average([row.usefulness for _, row in rows]),
            "factual_support": ratio(support["supported"], support["supported"] + support["unsupported"]),
            "factual_unsure": support["unsure"], "factual_unrated": support[None]}


def headline_scores(key, ratings, unexposed=False):
    groups, paired = defaultdict(list), defaultdict(lambda: defaultdict(list))
    for item_id, metadata in key["items"].items():
        if metadata["section"] != "headlines":
            continue
        case = key["cases"][metadata["case_id"]]
        if unexposed:
            peers = [ratings.get(peer, Rating(item_id=peer)) for peer, record in key["items"].items()
                     if record["section"] == "headlines" and record["case_id"] == metadata["case_id"]]
            if case["previously_exposed"] or any(row.familiarity != "new" or
                    any(value is None for value in (row.accuracy, row.clarity, row.usefulness)) for row in peers):
                continue
        row = ratings.get(item_id, Rating(item_id=item_id))
        labels = {("original", "", "") if reference["origin"] == "original" else
                  ("generated", reference["model"], reference["prompt"]) for reference in metadata["origins"]}
        for label in labels:
            groups[label].append((case["article_id"], row))
            paired[case["article_id"]][label].append(row)
    results = []
    for (origin, model, prompt), rows in sorted(groups.items()):
        output = {"origin": origin, "model": model or None, "prompt": prompt or None, **headline_summary(rows)}
        if origin == "generated":
            deltas = {"clarity": [], "usefulness": []}
            for article_groups in paired.values():
                originals = article_groups.get(("original", "", ""), [])
                generated = article_groups.get((origin, model, prompt), [])
                for dimension in deltas:
                    baseline = average([getattr(row, dimension) for row in originals])["mean"]
                    value = average([getattr(row, dimension) for row in generated])["mean"]
                    if baseline is not None and value is not None:
                        deltas[dimension].append(value - baseline)
            output["paired_article_mean_difference"] = {name: average(values) for name, values in deltas.items()}
        results.append(output)
    return results


def review_summary(rows):
    counts = Counter()
    for metadata, row in rows:
        if row.decision is None:
            counts["unrated"] += 1
        elif row.decision == "unsure":
            counts["unsure"] += 1
        elif metadata["machine_verdict"] == "rejected":
            counts["true_catches" if row.decision == "reject" else "false_rejections"] += 1
        else:
            counts["missed_problems" if row.decision == "reject" else "correct_acceptances"] += 1
    tp, fp, fn, tn = (counts[name] for name in ("true_catches", "false_rejections", "missed_problems", "correct_acceptances"))
    return {"items": len(rows), "source_articles": len({metadata["article_id"] for metadata, _ in rows}),
            **{name: counts[name] for name in ("true_catches", "false_rejections", "missed_problems", "correct_acceptances", "unrated", "unsure")},
            "problem_recall": ratio(tp, tp + fn), "rejection_precision": ratio(tp, tp + fp),
            "false_rejection_rate": ratio(fp, fp + tn), "agreement": ratio(tp + tn, tp + tn + fp + fn)}


def reviewer_scores(key, ratings, unexposed=False):
    groups = defaultdict(list)
    for item_id, metadata in key["items"].items():
        if metadata["section"] != "reviewer":
            continue
        row = ratings.get(item_id, Rating(item_id=item_id))
        if unexposed and (key["cases"][metadata["case_id"]]["previously_exposed"] or row.familiarity != "new" or row.decision is None
                          or metadata["evidence_provenance"] != "same_run_snapshot" or metadata["cohort"] != "pipeline"):
            continue
        groups[(metadata["cohort"], metadata["model"], metadata["prompt"])].append((metadata, row))
    output = []
    for (cohort, model, prompt), rows in sorted(groups.items()):
        kinds = {metadata["suggestion"]["kind"] for metadata, _ in rows}
        output.append({"cohort": cohort, "model": model, "prompt": prompt, **review_summary(rows),
                       "evidence_provenance": dict(Counter(metadata["evidence_provenance"] for metadata, _ in rows)),
                       "by_kind": {kind: review_summary([pair for pair in rows if pair[0]["suggestion"]["kind"] == kind]) for kind in sorted(kinds)}})
    return output


def score(key, paths):
    if key.get("schema_version") != "quality_key_v1" or key.get("rubric_version") != RUBRIC_VERSION:
        raise ValueError("Unsupported evaluation answer key.")
    ratings, raters = load_ratings(key, paths)
    complete, started = 0, False
    for item_id, metadata in key["items"].items():
        row = ratings.get(item_id, Rating(item_id=item_id))
        required = (row.accuracy, row.clarity, row.usefulness, row.familiarity) if metadata["section"] == "headlines" else (row.decision, row.familiarity)
        complete += all(value is not None for value in required)
        started = started or any(value is not None for value in required) or bool(row.note)
    golden = [dict(item, agrees=(item["machine_verdict"] == ("accepted" if item["expected"] == "accept" else "rejected")))
              for item in key["golden_link_comparisons"]]
    return {"schema_version": "quality_report_v1", "package_id": key["package_id"], "rubric_version": RUBRIC_VERSION,
            "status": "awaiting_ratings" if not started else "complete" if complete == len(key["items"]) else "partial",
            "completed_items": complete, "expected_items": len(key["items"]), "raters": raters,
            "headline_exploratory": headline_scores(key, ratings), "headline_unexposed": headline_scores(key, ratings, True),
            "reviewer_exploratory": reviewer_scores(key, ratings), "reviewer_unexposed": reviewer_scores(key, ratings, True),
            "excluded_from_model_review": key["excluded"], "existing_golden_link_comparisons": golden,
            "limitations": ["One source can supply several correlated items; item counts are not independent article counts.",
                            "Exploratory summaries include prior exposure and reconstructed evidence; they are not a fully blind benchmark.",
                            "Human ratings and existing golden-link comparisons are separate evidence.",
                            "Generators received the original title; headline comparisons measure assisted rewriting."]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("prepare")
    build.add_argument("--manifest", type=Path, default=ROOT / "eval" / "task13_inputs.json")
    build.add_argument("--output", type=Path, required=True)
    evaluate = commands.add_parser("score")
    evaluate.add_argument("--key", type=Path, required=True)
    evaluate.add_argument("--ratings", type=Path, nargs="+", required=True)
    evaluate.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "prepare":
            key = prepare(args.manifest)
            write_package(key, args.output)
            counts = Counter(item["section"] for item in key["items"].values())
            print(f"Prepared {counts['headlines']} headline texts and {counts['reviewer']} Reviewer items in {args.output}.")
            print("Complete headlines.html first, then reviewer.html. Keep answer_key.json closed until ratings are final.")
        else:
            report = score(read_json(args.key), args.ratings)
            args.output.parent.mkdir(parents=True, exist_ok=True)
            with args.output.open("x", encoding="utf-8") as handle:
                json.dump(report, handle, ensure_ascii=False, indent=2)
            print(f"{report['status']}: {report['completed_items']}/{report['expected_items']} completed ratings. Saved {args.output}.")
        return 0
    except (OSError, ValueError, KeyError, TypeError):
        print("Evaluation could not complete. Check input schemas, snapshot matches, rating identifiers and that output paths are new.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
