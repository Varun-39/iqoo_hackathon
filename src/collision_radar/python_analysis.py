from __future__ import annotations

import ast
from collections import Counter
from dataclasses import dataclass

from .models import CallSite, FunctionChange, ImportSite


@dataclass(frozen=True)
class _Function:
    qualname: str
    signature: str
    body: str
    arguments: ast.arguments


def analyze_python_change(module: str, before: str | None, after: str | None) -> tuple[set[str], list[FunctionChange], list[CallSite], list[ImportSite]]:
    """Return changed functions, changed signatures, and newly introduced calls and imports.

    Parsing failures deliberately produce no semantic signal; Radar must warn less,
    rather than claim certainty for incomplete code while an agent is typing.
    """
    old_parsed, new_parsed = _parse(before, module), _parse(after, module)
    if old_parsed is None or new_parsed is None:
        return set(), [], [], []  # an unparsable side is unknown, not empty
    old_functions, old_calls, old_imports = old_parsed
    new_functions, new_calls, new_imports = new_parsed
    symbols: set[str] = set()
    signatures: list[FunctionChange] = []

    for name in old_functions.keys() | new_functions.keys():
        old, new = old_functions.get(name), new_functions.get(name)
        if old is None:
            symbols.add(f"{module}:{name}")
            continue
        if new is None:
            symbols.add(f"{module}:{name}")
            signatures.append(FunctionChange(module, name, "deleted", old.signature, None))
            continue
        if old.body != new.body:
            symbols.add(f"{module}:{name}")
        if old.signature != new.signature:
            signatures.append(FunctionChange(
                module,
                name,
                "signature_changed",
                old.signature,
                new.signature,
                _is_backward_compatible(old.arguments, new.arguments),
            ))

    calls = [
        CallSite(module, call.callee, call.line, call.target)
        for call in _introduced(old_calls, new_calls, lambda call: (call.callee, call.signature))
    ]
    imports = _introduced(old_imports, new_imports, lambda site: (site.symbol, site.target))
    return symbols, signatures, calls, imports


def _introduced(before: list, after: list, key) -> list:
    """Items in `after` that `before` does not already account for, counting duplicates."""
    counts = Counter(key(item) for item in before)
    introduced = []
    for item in after:
        if counts[key(item)]:
            counts[key(item)] -= 1
        else:
            introduced.append(item)
    return introduced


@dataclass(frozen=True)
class _Call:
    callee: str
    line: int
    signature: str
    target: str | None


def _parse(source: str | None, module: str) -> tuple[dict[str, _Function], list[_Call], list[ImportSite]] | None:
    """Parsed contents, or None when the source exists but cannot be parsed.

    An absent or empty file really is empty; a half-written one is unknown, and
    treating the two alike would report every function in it as deleted.
    """
    if not source:
        return {}, [], []
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None

    functions: dict[str, _Function] = {}
    calls: list[_Call] = []
    import_sites = _import_sites(tree, module)
    imports = {site.symbol: site.target for site in import_sites}

    def visit(node: ast.AST, scope: tuple[str, ...] = (), bindings: dict[str, str] | None = None) -> None:
        bindings = {} if bindings is None else bindings
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            qualname = ".".join((*scope, node.name))
            functions[qualname] = _Function(
                qualname,
                _signature(node.args),
                ast.dump(node, include_attributes=False),
                node.args,
            )
            function_bindings = dict(bindings)
            for child in node.body:
                visit(child, (*scope, node.name), function_bindings)
            return
        if isinstance(node, ast.ClassDef):
            class_bindings = dict(bindings)
            for child in node.body:
                visit(child, (*scope, node.name), class_bindings)
            return
        _update_constructor_binding(node, imports, bindings)
        if isinstance(node, ast.Call):
            callee, target = _call_target(node.func, imports, bindings)
            if callee:
                calls.append(_Call(callee, node.lineno, ast.dump(node, include_attributes=False), target))
        for child in ast.iter_child_nodes(node):
            visit(child, scope, bindings)

    visit(tree)
    return functions, calls, import_sites


def _signature(args: ast.arguments) -> str:
    positional = [*args.posonlyargs, *args.args]
    defaults = len(args.defaults)
    pieces = [
        f"{arg.arg}{'?' if index >= len(positional) - defaults else ''}"
        for index, arg in enumerate(positional)
    ]
    if args.vararg:
        pieces.append(f"*{args.vararg.arg}")
    pieces.extend(f"{arg.arg}{'?' if default else ''}" for arg, default in zip(args.kwonlyargs, args.kw_defaults))
    if args.kwarg:
        pieces.append(f"**{args.kwarg.arg}")
    return ", ".join(pieces)


def _is_backward_compatible(old: ast.arguments, new: ast.arguments) -> bool:
    """Recognize only call-shape changes that preserve all old Python calls.

    This intentionally ignores annotations and implementation behavior. It is a
    narrow syntactic classification, not a claim that the function is semantically
    compatible.
    """
    if len(old.posonlyargs) != len(new.posonlyargs) or any(before.arg != after.arg for before, after in zip(old.posonlyargs, new.posonlyargs)):
        return False
    if len(new.args) < len(old.args) or any(before.arg != after.arg for before, after in zip(old.args, new.args)):
        return False
    old_positional = [*old.posonlyargs, *old.args]
    new_positional = [*new.posonlyargs, *new.args]
    old_optional = _optional_names(old_positional, old.defaults)
    new_optional = _optional_names(new_positional, new.defaults)
    if any(arg.arg in old_optional and arg.arg not in new_optional for arg in old_positional):
        return False
    if any(arg.arg not in new_optional for arg in new.args[len(old.args):]):
        return False
    if bool(old.vararg) and not new.vararg:
        return False
    old_kwonly = {arg.arg: default is not None for arg, default in zip(old.kwonlyargs, old.kw_defaults)}
    new_kwonly = {arg.arg: default is not None for arg, default in zip(new.kwonlyargs, new.kw_defaults)}
    if any(name not in new_kwonly or (optional and not new_kwonly[name]) for name, optional in old_kwonly.items()):
        return False
    if any(not optional for name, optional in new_kwonly.items() if name not in old_kwonly):
        return False
    return not bool(old.kwarg) or bool(new.kwarg)


def _optional_names(args: list[ast.arg], defaults: list[ast.expr]) -> set[str]:
    return {arg.arg for arg in args[len(args) - len(defaults):]}


def _import_sites(tree: ast.Module, module: str) -> list[ImportSite]:
    """Every imported binding with the module-qualified name it points at."""
    sites: list[ImportSite] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                sites.append(ImportSite(module, local, node.lineno, alias.name if alias.asname else local))
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported_module = _imported_module(module, node)
            for alias in node.names:
                sites.append(ImportSite(module, alias.asname or alias.name, node.lineno, f"{imported_module}.{alias.name}"))
    return sites


def python_reexports(module: str, source: str) -> dict[str, str]:
    """Return direct top-level `from x import y as z` aliases for a module."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return {}
    return {
        f"{module}.{alias.asname or alias.name}": f"{_imported_module(module, node)}.{alias.name}"
        for node in tree.body
        if isinstance(node, ast.ImportFrom) and node.module
        for alias in node.names
    }


def _imported_module(module: str, node: ast.ImportFrom) -> str:
    if not node.module:
        return ""
    if not node.level:
        return node.module
    package = module.split(".")[:-1]
    base = package[: len(package) - node.level + 1]
    return ".".join([*base, node.module])


def _update_constructor_binding(node: ast.AST, imports: dict[str, str], bindings: dict[str, str]) -> None:
    if not isinstance(node, (ast.Assign, ast.AnnAssign)):
        return
    value = node.value
    target = node.targets[0] if isinstance(node, ast.Assign) and len(node.targets) == 1 else node.target if isinstance(node, ast.AnnAssign) else None
    if not isinstance(target, ast.Name):
        return
    if isinstance(value, ast.Call) and isinstance(value.func, ast.Name):
        imported = imports.get(value.func.id)
        if imported and value.func.id[:1].isupper():
            bindings[target.id] = imported
            return
    bindings.pop(target.id, None)
    return bindings


def _call_target(node: ast.AST, imports: dict[str, str], bindings: dict[str, str]) -> tuple[str | None, str | None]:
    dotted = _dotted_name(node)
    if not dotted:
        return None, None
    root, *tail = dotted.split(".")
    callee = dotted.rsplit(".", 1)[-1]
    if root in bindings:
        return callee, ".".join([bindings[root], *tail])
    imported = imports.get(root)
    if not imported:
        return callee, None
    return callee, ".".join([imported, *tail]) if tail else imported


def _dotted_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _dotted_name(node.value)
        return f"{parent}.{node.attr}" if parent else None
    return None
