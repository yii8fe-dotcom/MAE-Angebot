"""Architecture guard for the app package; see docs/ARCHITECTURE-PLAN.md.

Import cycles and layer violations that already exist are listed in KNOWN_CYCLES and
KNOWN_LAYER_VIOLATIONS. They may only shrink: a new entry fails, and so does a listed
one that no longer exists, so the lists stay exact. Imports inside functions count
too, since they only hide a dependency from Python.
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


# Which layers each layer may import (plan section 3.1). Inbound adapters, support tools
# and app.main are entry points: they may import every layer but nothing imports them.
LAYERS = {
    "app.infrastructure": {"app.infrastructure"},
    "app.domain": {"app.domain", "app.infrastructure"},
    "app.application": {"app.application", "app.domain", "app.infrastructure"},
    "app.adapters.outbound": {"app.adapters.outbound", "app.domain", "app.infrastructure"},
    "app.adapters.inbound": None,
    "app.support": None,
    "app.main": None,
}

KNOWN_LAYER_VIOLATIONS: set[tuple[str, str]] = {
    # Use cases call the Copilot SDK adapter directly; the ModelProvider port removes these.
    (
        "app.application.analysis.tasks.comparison_sessions",
        "app.adapters.outbound.copilot.copilot_adapter",
    ),
    (
        "app.application.analysis.tasks.live_activity",
        "app.adapters.outbound.copilot.copilot_adapter",
    ),
    (
        "app.application.analysis.tasks.live_activity",
        "app.adapters.outbound.copilot.model_transport",
    ),
    (
        "app.application.analysis.tasks.structured_tasks",
        "app.adapters.outbound.copilot.copilot_adapter",
    ),
    (
        "app.application.analysis.tasks.structured_tasks",
        "app.adapters.outbound.copilot.copilot_models",
    ),
    ("app.application.chat.chat", "app.adapters.outbound.copilot.copilot_adapter"),
    ("app.application.chat.chat", "app.adapters.outbound.copilot.copilot_models"),
    ("app.application.ingestion.preprocessing", "app.adapters.outbound.copilot.copilot_models"),
    ("app.application.ingestion.vision_reader", "app.adapters.outbound.copilot.copilot_adapter"),
    ("app.application.ingestion.vision_reader", "app.adapters.outbound.copilot.copilot_models"),
    ("app.application.workflow.engine", "app.adapters.outbound.copilot.copilot_adapter"),
    ("app.application.workflow.engine", "app.adapters.outbound.copilot.copilot_models"),
    # Use cases read documents and storage directly; DocumentReader and the repository port.
    (
        "app.application.analysis.pipeline.document_structure",
        "app.adapters.outbound.documents.word_reader",
    ),
    (
        "app.application.analysis.pipeline.offer_parts",
        "app.adapters.outbound.documents.word_reader",
    ),
    (
        "app.application.ingestion.preprocessing",
        "app.adapters.outbound.documents.extractor_adapter",
    ),
    ("app.application.ingestion.vision_reader", "app.adapters.outbound.documents.pdf_assets"),
    ("app.application.ingestion.vision_reader", "app.adapters.outbound.documents.word_reader"),
    ("app.application.ingestion.vision_reader", "app.adapters.outbound.persistence.store"),
    ("app.application.workflow.engine", "app.adapters.outbound.documents.documents"),
    ("app.application.workflow.engine", "app.adapters.outbound.documents.word_reader"),
    # Misplaced: an adapter that needs a use case or an entry point's view.
    (
        "app.adapters.outbound.copilot.connection_test",
        "app.application.analysis.tasks.structured_tasks",
    ),
    ("app.adapters.outbound.reporting.matrix_export", "app.adapters.inbound.api.project_view"),
    ("app.adapters.outbound.reporting.report_contract", "app.application.analysis.retrieval"),
}


def is_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except ModuleNotFoundError:  # a parent is a module, not a package
        return False


def layer_of(module: str) -> str | None:
    return next((n for n in LAYERS if module == n or module.startswith(n + ".")), None)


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
                if name != "*" and not hasattr(imported, name) and not is_module(f"{module}.{name}")
            )
    assert not broken, "Imports that no longer resolve:\n" + "\n".join(broken)


def layer_violations() -> set[tuple[str, str]]:
    found = set()
    for source, targets in import_graph().items():
        allowed = LAYERS.get(layer_of(source))
        if allowed is None:
            continue
        found |= {(source, target) for target in targets if layer_of(target) not in allowed}
    return found


def test_no_new_layer_violations():
    new = layer_violations() - KNOWN_LAYER_VIOLATIONS
    assert not new, "New imports against the layer rules:\n" + "\n".join(
        f"{source} -> {target}" for source, target in sorted(new)
    )


def test_known_layer_violations_are_exact():
    stale = KNOWN_LAYER_VIOLATIONS - layer_violations()
    assert not stale, "These listed violations are gone; remove them from the list:\n" + "\n".join(
        f"{source} -> {target}" for source, target in sorted(stale)
    )


def test_module_names_in_strings_exist():
    """Names like the trusted modules in diagnostic_errors must follow every move."""
    missing = []
    for path in APP.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
                continue
            parts = node.value.split(".")
            if parts[0] != "app" or len(parts) < 2 or not all(p.isidentifier() for p in parts):
                continue
            if node.value in OPTIONAL_MODULES:
                continue
            for cut in range(len(parts), 1, -1):
                module = ".".join(parts[:cut])
                if is_module(module):
                    target = importlib.import_module(module)
                    resolved = all(
                        (target := getattr(target, attribute, None)) is not None
                        for attribute in parts[cut:]
                    )
                    break
            else:
                resolved = False
            if not resolved:
                missing.append(f"{path.relative_to(ROOT)}:{node.lineno} {node.value}")
    assert not missing, "Strings name app modules that do not exist:\n" + "\n".join(missing)


def test_known_cycles_are_exact():
    stale = KNOWN_CYCLES - cycles(import_graph())
    assert not stale, (
        "These listed cycles shrank or disappeared; update KNOWN_CYCLES to the current "
        f"cycles so they cannot grow back:\n{describe(stale)}"
    )
