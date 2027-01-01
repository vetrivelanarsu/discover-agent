import re
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Callable, Literal, Mapping


@dataclass(frozen=True)
class NodeOutcome:
    status: Literal["completed", "failed", "skipped"]
    value: Any = None
    error: Exception | None = None
    detail: str | None = None


@dataclass(frozen=True)
class Node:
    name: str
    run: Callable[[Mapping[str, NodeOutcome]], Any]
    background: bool = False


@dataclass(frozen=True)
class Edge:
    source: str
    target: str
    condition: Callable[[Mapping[str, NodeOutcome]], bool] | None = None
    label: str = "source completed"


def validate_graph(nodes: list[Node], edges: list[Edge]) -> dict[str, list[Edge]]:
    names = [node.name for node in nodes]
    if not names or len(set(names)) != len(names):
        raise ValueError("A graph needs unique node identifiers.")
    if any(not re.fullmatch(r"[a-z][a-z0-9_]*", name) for name in names):
        raise ValueError("Graph identifiers must use lowercase words, digits and underscores.")
    if any(not callable(node.run) for node in nodes):
        raise ValueError("Every graph node needs a callable function.")
    incoming = {name: [] for name in names}
    children = {name: [] for name in names}
    seen = set()
    for edge in edges:
        if edge.source not in incoming or edge.target not in incoming:
            raise ValueError("Graph edges must reference existing nodes.")
        if (edge.source, edge.target) in seen:
            raise ValueError("Graph edges must not be duplicated.")
        if edge.condition is not None and not callable(edge.condition):
            raise ValueError("Edge conditions must be callable.")
        seen.add((edge.source, edge.target))
        incoming[edge.target].append(edge)
        children[edge.source].append(edge.target)
    remaining = {name: len(parents) for name, parents in incoming.items()}
    ready = [name for name in names if not remaining[name]]
    visited = 0
    while ready:
        name = ready.pop()
        visited += 1
        for child in children[name]:
            remaining[child] -= 1
            if not remaining[child]:
                ready.append(child)
    if visited != len(names):
        raise ValueError("Graph contains a cycle. Review loops belong outside this DAG.")
    return incoming


def run_node(node: Node, outcomes: Mapping[str, NodeOutcome]) -> NodeOutcome:
    try:
        value = node.run(outcomes)
        outcome = value if isinstance(value, NodeOutcome) else NodeOutcome("completed", value=value)
        if outcome.status not in {"completed", "failed", "skipped"}:
            raise ValueError("Node returned a nonterminal outcome.")
        return outcome
    except Exception as exc:  # pylint: disable=broad-exception-caught  # Preserve safe failure reporting.
        # The controller decides how to report an exception safely. Never log it here.
        return NodeOutcome("failed", error=exc)


def execute_graph(
    nodes: list[Node], edges: list[Edge], max_workers: int = 3,
    on_start=None, on_result=None, on_edge=None,
) -> dict[str, NodeOutcome]:
    """Wait for all parents, then run a node if any incoming edge is enabled.

    Ordinary edges require a completed source. Cleanup joins can use explicit
    conditions to accept failed/skipped sources. All callbacks run on the caller
    thread; only nodes marked background run in worker threads.
    """
    incoming = validate_graph(nodes, edges)
    if max_workers < 1:
        raise ValueError("At least one graph worker is required.")
    outcomes = {}
    pending = {node.name: node for node in nodes}
    running = {}

    def finish(name, outcome):
        outcomes[name] = outcome
        if on_result:
            on_result(name, outcome)

    with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="discover-graph") as pool:
        while pending or running:
            progressed = False
            for name, node in list(pending.items()):
                if not all(edge.source in outcomes for edge in incoming[name]):
                    continue
                snapshot = MappingProxyType(dict(outcomes))
                del pending[name]
                progressed = True
                try:
                    choices = []
                    for edge in incoming[name]:
                        enabled = edge.condition(snapshot) if edge.condition else snapshot[edge.source].status == "completed"
                        if not isinstance(enabled, bool):
                            raise ValueError("Edge predicates must return a boolean.")
                        choices.append(enabled)
                        if on_edge:
                            on_edge(edge, enabled)
                except Exception as exc:  # pylint: disable=broad-exception-caught  # Preserve safe failure reporting.
                    finish(name, NodeOutcome("failed", error=exc))
                    continue
                if choices and not any(choices):
                    finish(name, NodeOutcome("skipped", detail="No incoming route was enabled."))
                    continue
                if on_start:
                    on_start(name)
                if node.background:
                    running[pool.submit(run_node, node, snapshot)] = name
                else:
                    finish(name, run_node(node, snapshot))
            if running:
                done, _ = wait(running, return_when=FIRST_COMPLETED)
                for future in done:
                    name = running.pop(future)
                    finish(name, future.result())
            elif pending and not progressed:
                raise ValueError("Graph cannot make progress.")
    return outcomes
