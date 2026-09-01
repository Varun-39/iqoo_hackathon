from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from itertools import combinations
from pathlib import Path

from .git import dirty_snapshots, head, merge_base, read_source, repository_root, resolve_commit, show_file, worktree_diff, worktrees
from .models import Finding, WorktreeSnapshot
from .go_analysis import GO_SUFFIXES, analyze_go_changes, go_module_path
from .python_analysis import analyze_python_change, python_reexports
from .typescript_analysis import NODE_SUFFIXES, analyze_typescript_changes, typescript_reexports


def scan(repo: Path, base: str | None = None) -> list[WorktreeSnapshot]:
    root = repository_root(repo)
    records = [(Path(record["worktree"]), record) for record in worktrees(root)]
    heads = {path: head(path) for path, _ in records}
    # `node_modules` is untracked, so it exists in the primary worktree and nowhere
    # else; the sidecar is offered that first when it needs a TypeScript compiler.
    node_roots = [records[0][0] if records else root, root]
    # An explicit base answers "what breaks when these land there?"; without one,
    # diffing from the shared ancestor keeps committed-but-unmerged work visible.
    # A single worktree, or histories with no ancestor, falls back to its own HEAD.
    base = resolve_commit(root, base) if base else merge_base(root, [commit for commit in heads.values() if commit])
    snapshots: list[WorktreeSnapshot] = []
    for path, record in records:
        # Compare from where this worktree left the base, never from the base itself:
        # a worktree that diverged earlier would otherwise look like it reverts the
        # base's own work. With the default base, already an ancestor, this is a no-op.
        reference = _fork_point(root, base, heads[path]) or heads[path]
        paths, renames, dirty = worktree_diff(path, reference)
        symbols: set[str] = set()
        signatures = []
        calls_to_resolve = []
        imports_to_resolve = []
        typescript_changes = []
        go_changes = []
        deleted_modules: set[str] = set()
        for changed in paths:
            current_path = path / changed
            present = current_path.is_file()
            after = read_source(current_path) if present else None
            if present and after is None:
                continue  # unreadable bytes: no signal from this file, and not a deletion
            before = show_file(path, reference, changed) if reference else None
            if after is None and changed.endswith((".py", *NODE_SUFFIXES, *GO_SUFFIXES)) and not _package_survives(path, changed):
                deleted_modules.add(_module_name(changed))
            if changed.endswith(".py"):
                module = _module_name(changed)
                changed_symbols, signature_changes, calls, imports = analyze_python_change(module, before, after)
                symbols.update(changed_symbols)
                signatures.extend(signature_changes)
                calls_to_resolve.extend(calls)
                imports_to_resolve.extend(imports)
            elif changed.endswith(NODE_SUFFIXES) and not changed.endswith(".d.ts"):
                typescript_changes.append({"file": changed, "module": _module_name(changed), "before": before, "after": after})
            elif changed.endswith(GO_SUFFIXES):
                go_changes.append({"file": changed, "module": _module_name(changed), "before": before, "after": after})
        for changed_symbols, signature_changes, calls, imports in (
            analyze_typescript_changes(typescript_changes, [path, *node_roots]),
            analyze_go_changes(go_changes, go_module_path(path)),
        ):
            symbols.update(changed_symbols)
            signatures.extend(signature_changes)
            calls_to_resolve.extend(calls)
            imports_to_resolve.extend(imports)
        new_calls = _resolve_reexports(path, calls_to_resolve, node_roots)
        new_imports = _resolve_reexports(path, imports_to_resolve, node_roots)
        branch = record.get("branch", "").removeprefix("refs/heads/") or None
        snapshots.append(WorktreeSnapshot(
            path, branch, heads[path], paths, symbols, signatures, new_calls,
            new_imports, _removed_targets(signatures, deleted_modules, _package_renames(path, renames)),
            dirty,
        ))
    return snapshots


def _package_survives(worktree: Path, changed: str) -> bool:
    """Whether the module a moved-or-deleted file belonged to still exists.

    A Go module is a directory, so a package outlives any one of its files; a Python
    or JavaScript module is the file itself and cannot. Without this a package that
    merely lost one file would be reported as removed, and every import of the names
    it still defines would raise a false BREAK.
    """
    if not changed.endswith(GO_SUFFIXES):
        return False
    directory = worktree / changed.rpartition("/")[0]
    return directory.is_dir() and any(directory.glob("*.go"))


def _package_renames(worktree: Path, renames: dict[str, str]) -> dict[str, str]:
    """Renames that moved a whole module, dropping files whose module stayed put."""
    return {old: new for old, new in renames.items() if not _package_survives(worktree, old)}


def _fork_point(root: Path, base: str | None, worktree_head: str | None) -> str | None:
    """Where a worktree diverged from the base, or the base when it is already an ancestor."""
    if not base or not worktree_head:
        return base
    return merge_base(root, [base, worktree_head]) or base


def _removed_targets(signatures, deleted_modules: set[str], renames: dict[str, str]) -> dict[str, str | None]:
    """Module-qualified names this worktree no longer defines, mapped to where they moved.

    A module covers its own functions by prefix, so only surviving modules
    contribute individually deleted top-level names. `None` means simply gone.

    A repository-root Go file has no directory and so names no module; it is dropped
    rather than recorded as the empty name, which would prefix-match nothing useful.
    """
    removed: dict[str, str | None] = dict.fromkeys(deleted_modules)
    removed.update({
        _module_name(old): _module_name(new)
        for old, new in renames.items()
        if old.endswith((".py", *NODE_SUFFIXES, *GO_SUFFIXES))
    })
    removed.pop("", None)
    removed.update({
        f"{change.module}.{change.qualname}": None
        for change in signatures
        if change.kind == "deleted" and "." not in change.qualname and change.module not in removed
    })
    return removed


def _module_name(path: str) -> str:
    # A Go import names the package directory, never the file, so Go modules are directories.
    stem = path.rpartition("/")[0] if path.endswith(GO_SUFFIXES) else path.rsplit(".", 1)[0]
    parts = stem.split("/")
    if parts[-1] in {"__init__", "index"}:
        parts.pop()
    return ".".join(parts) if path.endswith(".py") else "/".join(parts)


def _module_files(worktree: Path, module: str) -> list[Path]:
    """Source files that a module name from `_module_name` can come from."""
    if not module or module.startswith("/") or ".." in module.split("/"):
        return []
    stem = module.replace(".", "/")
    candidates = [f"{stem}.py", f"{stem}/__init__.py"]
    candidates += [f"{module}{suffix}" for suffix in (*NODE_SUFFIXES, *(f"/index{suffix}" for suffix in NODE_SUFFIXES))]
    return [path for path in (worktree / candidate for candidate in candidates) if path.is_file()]


def _module_aliases(worktree: Path, modules: set[str], node_roots: Sequence[Path] = ()) -> dict[str, str]:
    aliases: dict[str, str] = {}
    typescript: list[dict[str, str]] = []
    for module in sorted(modules):
        for path in _module_files(worktree, module):
            content = read_source(path)
            if content is None:
                continue  # an alias file we cannot read simply resolves nothing
            if path.suffix == ".py":
                aliases.update(python_reexports(module, content))
            else:
                typescript.append({"file": path.relative_to(worktree).as_posix(), "module": module, "content": content})
    aliases.update(typescript_reexports(typescript, [worktree, *node_roots]))
    return aliases


def _resolve_reexports(worktree: Path, sites, node_roots: Sequence[Path] = ()):
    """Point each call or import at the module that defines its target, following barrel re-exports.

    Only the modules a target names are read, one round per hop in the chain,
    so a scan never walks the whole worktree for aliases.
    """
    aliases: dict[str, str] = {}
    loaded: set[str] = set()
    pending = {site.target for site in sites if site.target}
    while True:
        modules = {target.rpartition(".")[0] for target in pending} - loaded
        if not modules:
            break
        loaded |= modules
        aliases.update(_module_aliases(worktree, modules, node_roots))
        pending = {aliases[target] for target in pending if target in aliases}
    resolved = []
    for site in sites:
        target = site.target
        visited: set[str] = set()
        while target in aliases and target not in visited:
            visited.add(target)
            target = aliases[target]
        resolved.append(replace(site, target=target))
    return resolved


def findings(repo: Path, snapshots: list[WorktreeSnapshot] | None = None) -> list[Finding]:
    root = repository_root(repo)
    snapshots = snapshots if snapshots is not None else scan(root)
    results: list[Finding] = []
    pairs = list(combinations(snapshots, 2))
    with dirty_snapshots(root) as merges:
        conflicts = merges.conflict_map([(left.path, right.path) for left, right in pairs])
        for left, right in pairs:
            if conflicts[left.path, right.path]:
                results.append(Finding(
                    "textual_conflict", "CONFLICT", left.label, right.label,
                    "Git predicts a textual merge conflict, including uncommitted work.",
                    ["Resolve or stack one branch on the other before merging."],
                    [f"{left.label} HEAD: {left.head}", f"{right.label} HEAD: {right.head}"],
                ))
            shared = sorted(left.changed_symbols & right.changed_symbols)
            if shared:
                results.append(Finding(
                    "symbol_overlap", "WARN", left.label, right.label,
                    f"Both worktrees changed {', '.join(shared)}.",
                    ["Assign one owner for the symbol or merge one change before continuing the other."],
                    shared,
                ))
            results.extend(_signature_risks(left, right))
            results.extend(_signature_risks(right, left))
            results.extend(_import_risks(left, right))
            results.extend(_import_risks(right, left))
    return results


def _import_risks(removed_in: WorktreeSnapshot, importer: WorktreeSnapshot) -> list[Finding]:
    """One worktree removed a target the other newly imports, so the merge cannot load.

    Imports the other worktree also calls are left to the signature rule, which
    reports the same removal with the call site as stronger evidence.
    """
    results: list[Finding] = []
    called = {site.target for site in importer.new_calls} | {site.callee for site in importer.new_calls}
    for site in importer.new_imports:
        target = site.target
        if not target or target in called or site.symbol in called:
            continue
        removed = next((name for name in sorted(removed_in.removed_targets) if target == name or target.startswith(f"{name}.")), None)
        if removed is None:
            continue
        moved_to = removed_in.removed_targets[removed]
        results.append(Finding(
            "broken_import", "BREAK", removed_in.label, importer.label,
            f"{removed_in.label} {f'moved {removed} to {moved_to}' if moved_to else f'removed {removed}'}"
            f" while {importer.label} introduced an import of {target}.",
            [
                "No merge order fixes this: after either merge the import names something no worktree defines.",
                f"Point {importer.label}'s import at {moved_to} before merging." if moved_to
                else f"Restore {removed}, or point {importer.label}'s import at its new location, before merging.",
            ],
            [
                f"{removed_in.label}: {f'renamed {removed} to {moved_to}' if moved_to else f'removed {removed}'}",
                f"{importer.label}: {site.module}:{site.line} imports {site.symbol}",
            ],
        ))
    return results


def _signature_risks(changed: WorktreeSnapshot, caller: WorktreeSnapshot) -> list[Finding]:
    results: list[Finding] = []
    for change in changed.signature_changes:
        symbol = f"{change.module}.{change.qualname}"
        calls = [site for site in caller.new_calls if site.target == symbol or (site.target is None and site.callee == change.name)]
        if not calls:
            continue
        evidence = [
            f"{changed.label}: {change.module}.{change.qualname} ({change.before_signature or 'removed'} -> {change.after_signature or 'deleted'})",
            *[f"{caller.label}: {site.module}:{site.line} calls {site.callee}(...)" for site in calls],
        ]
        compatible = change.backward_compatible
        results.append(Finding(
            "signature_caller_risk", "WARN" if compatible else "SERIALIZE", changed.label, caller.label,
            f"{changed.label} {'expanded' if compatible else 'changed'} {change.name}'s signature while {caller.label} introduced {len(calls)} call site(s).",
            (
                [
                    "The added parameters are optional, so the observed old call shape remains valid.",
                    "Keep the default behavior covered by a focused test before merging independently.",
                ]
                if compatible
                else [
                    "Keep the old call shape compatible (for example, make new parameters optional) until callers migrate.",
                    f"Otherwise merge {changed.label} and update {caller.label}'s call sites as one coordinated change.",
                ]
            ),
            evidence,
        ))
    return results
