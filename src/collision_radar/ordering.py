"""Fold pairwise SERIALIZE findings into one deterministic merge order.

Only findings that name a side which must land first constrain the order; every
other signal is real risk but says nothing about sequence. Constraints that form
a cycle are reported as a cycle rather than broken arbitrarily.
"""

from __future__ import annotations

from dataclasses import dataclass

from .models import Finding, WorktreeSnapshot

ORDERING_KINDS = {"signature_caller_risk"}


@dataclass(frozen=True)
class MergeConstraint:
    before: str
    after: str
    reason: str


@dataclass(frozen=True)
class MergeStep:
    label: str
    after: list[str]


@dataclass(frozen=True)
class MergePlan:
    steps: list[MergeStep]
    constraints: list[MergeConstraint]
    cycles: list[list[str]]
    blocked: list[str]

    def to_dict(self) -> dict[str, object]:
        return {
            "steps": [{"label": step.label, "after": step.after} for step in self.steps],
            "constraints": [
                {"before": item.before, "after": item.after, "reason": item.reason}
                for item in self.constraints
            ],
            "cycles": self.cycles,
            "blocked": self.blocked,
        }


def merge_plan(snapshots: list[WorktreeSnapshot], report: list[Finding]) -> MergePlan:
    labels = [snapshot.label for snapshot in snapshots]
    rank = {label: index for index, label in enumerate(labels)}
    constraints = _constraints(report, rank)
    predecessors: dict[str, list[str]] = {label: [] for label in labels}
    successors: dict[str, list[str]] = {label: [] for label in labels}
    for constraint in constraints:
        predecessors[constraint.after].append(constraint.before)
        successors[constraint.before].append(constraint.after)
    # A worktree no constraint names can merge at any time; giving it a position
    # would claim a dependency the evidence does not support.
    labels = [label for label in labels if predecessors[label] or successors[label]]
    # Kahn's algorithm, breaking ties by the order the worktrees were discovered,
    # so the same repository always yields the same plan.
    pending = {label: len(predecessors[label]) for label in labels}
    ready = sorted((label for label in labels if not pending[label]), key=rank.get)
    steps: list[MergeStep] = []
    while ready:
        label = ready.pop(0)
        steps.append(MergeStep(label, sorted(predecessors[label], key=rank.get)))
        for successor in successors[label]:
            pending[successor] -= 1
            if not pending[successor]:
                ready.append(successor)
        ready.sort(key=rank.get)
    placed = {step.label for step in steps}
    cycles, blocked = _residual(([label for label in labels if label not in placed]), successors, rank)
    return MergePlan(steps, constraints, cycles, blocked)


def _constraints(report: list[Finding], rank: dict[str, int]) -> list[MergeConstraint]:
    """Edges from the worktree that must merge first to the one that must follow."""
    constraints: list[MergeConstraint] = []
    seen: set[tuple[str, str]] = set()
    for finding in report:
        edge = (finding.left, finding.right)
        if finding.severity != "SERIALIZE" or finding.kind not in ORDERING_KINDS:
            continue
        if edge in seen or edge[0] == edge[1] or not set(edge) <= rank.keys():
            continue
        seen.add(edge)
        constraints.append(MergeConstraint(*edge, finding.message))
    return constraints


def _residual(residual: list[str], successors: dict[str, list[str]], rank: dict[str, int]):
    """Split the worktrees Kahn could not place into cycles and cycle-blocked followers."""
    remaining = set(residual)
    reach = {label: {other for other in successors[label] if other in remaining} for label in residual}
    growing = True
    while growing:
        growing = False
        for label in residual:
            expanded = reach[label] | {far for near in reach[label] for far in reach[near]}
            if expanded != reach[label]:
                reach[label] = expanded
                growing = True
    cycles: list[list[str]] = []
    blocked: list[str] = []
    grouped: set[str] = set()
    for label in residual:
        if label in grouped:
            continue
        if label not in reach[label]:
            blocked.append(label)
            continue
        cycle = sorted({other for other in residual if other in reach[label] and label in reach[other]}, key=rank.get)
        grouped |= set(cycle)
        cycles.append(cycle)
    return cycles, blocked
