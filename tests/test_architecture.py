"""Architecture guard for the app package; see docs/ARCHITECTURE-PLAN.md.

Import cycles that already exist are listed in KNOWN_CYCLES. They may only shrink:
a new cycle fails, and so does a listed cycle that changed, so the list stays exact.
Imports inside functions count too, since they only hide a cycle from Python.
"""

import ast
import importlib
import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
# Every Python source that imports from app; scripts are never run by the tests.
SOURCES = [*APP.rglob("*.py"), *(ROOT / "tests").rglob("*.py"), *(ROOT / "scripts").rglob("*.py")]
SOURCES.append(ROOT / "desktop_entry.py")
# Written by the Windows build only; release.py reports no release without it.
OPTIONAL_MODULES = {"app._release"}

KNOWN_CYCLES: set[frozenset[str]] = {
    # The live view describes task errors by their classes; tasks report to the live view.
    # Moving the error classes would change their module in diagnostic output (see the
    # trusted modules in diagnostic_errors), so this waits for the structured_tasks split.
    frozenset(
        {
            "app.application.analysis.tasks.live_activity",
            "app.application.analysis.tasks.structured_tasks",
        }
    ),
}


def module_name(path: Path) -> str:
    parts = path.relative_to(APP.parent).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def import_graph() -> dict[str, set[str]]:
    files = {module_name(path): path for path in APP.rglob("*.py")}
    graph = {}
    for name, path in files.items():
        package = name if path.name == "__init__.py" else name.rpartition(".")[0]
        targets = set()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                targets |= {alias.name for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    base = ".".join(package.split(".")[: len(package.split(".")) - node.level + 1])
                    base = f"{base}.{node.module}" if node.module else base
                else:
                    base = node.module or ""
                targets.add(base)
                targets |= {f"{base}.{alias.name}" for alias in node.names}
        graph[name] = {target for target in targets if target in files and target != name}
    return graph


def cycles(graph: dict[str, set[str]]) -> set[frozenset[str]]:
    """Strongly connected components with more than one module."""
    reach = {}
    for start in graph:
        seen, stack = set(), [start]
        while stack:
            for target in graph[stack.pop()]:
                if target not in seen:
                    seen.add(target)
                    stack.append(target)
        reach[start] = seen
    components = {
        frozenset({start} | {other for other in reach[start] if start in reach[other]})
        for start in graph
    }
    return {component for component in components if len(component) > 1}


def describe(found) -> str:
    return "\n".join(sorted(", ".join(sorted(component)) for component in found))


def test_no_new_import_cycles():
    new = {
        component
        for component in cycles(import_graph())
        if not any(component <= known for known in KNOWN_CYCLES)
    }
    assert not new, f"New import cycles in app:\n{describe(new)}"


def app_imports(path: Path):
    """(line, module, names) of every import from app in one file, also inside functions."""
    package = module_name(path).rpartition(".")[0] if path.is_relative_to(APP) else ""
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name, []
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                parts = package.split(".")
                base = ".".join(parts[: len(parts) - node.level + 1])
                module = f"{base}.{node.module}" if node.module else base
            else:
                module = node.module or ""
            yield node.lineno, module, [alias.name for alias in node.names]


def test_every_app_import_resolves():
    """Function-level imports run only on their code path; a moved name must not hide there."""
    broken = []
    for path in SOURCES:
        for line, module, names in app_imports(path):
            if module in OPTIONAL_MODULES or (module != "app" and not module.startswith("app.")):
                continue
            where = f"{path.relative_to(ROOT)}:{line}"
            try:
                imported = importlib.import_module(module)
            except ImportError as error:
                broken.append(f"{where} {module}: {error}")
                continue
            broken.extend(
                f"{where} {module}.{name}"
                for name in names
                if name != "*"
                and not hasattr(imported, name)
                and importlib.util.find_spec(f"{module}.{name}") is None
            )
    assert not broken, "Imports that no longer resolve:\n" + "\n".join(broken)


def test_known_cycles_are_exact():
    stale = KNOWN_CYCLES - cycles(import_graph())
    assert not stale, (
        "These listed cycles shrank or disappeared; update KNOWN_CYCLES to the current "
        f"cycles so they cannot grow back:\n{describe(stale)}"
    )
