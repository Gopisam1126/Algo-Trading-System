"""The tests are checked too: no test that cannot fail (E22-S11, 17 Dec 2026).

An audit of all 4,820 tests found no shadowed names, no mock pseudo-asserts and
no uncollected tests - and found what a test can do instead of failing: loop over
a collection that came back empty, return early from a property no example
reached, catch its own failed assert, accept any exception, carry an asyncio mark
that does nothing. Each was fixed where it stood. Ruff now refuses the shapes it
has rules for in every test module (``pyproject.toml``: PT011, PT012, PT015, PT016,
PT017, PLR0124). This file checks the shapes ruff has no rule for:

* an asyncio mark on a synchronous test - a no-op that reads as though the test
  ran on the event loop (two in test_gateway.py did);
* a mock "assertion" that is not one: ``mock.called_once_with(...)`` is an
  auto-created attribute returning a new, truthy Mock, so it asserts nothing;
* a ``Test*`` class pytest will not collect because it defines ``__init__``, and
  a ``test_*`` function nested inside another function - neither ever runs;
* a ``return`` inside a Hypothesis test: an example that leaves early is counted
  as a pass, so a property no example reaches passes forever. ``assume()`` or
  ``reject()`` make Hypothesis fail instead (``Unsatisfiable``).

Each check fires on a planted example below, so a check that found nothing
because it could see nothing would fail here.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parents[1]

#: Attribute names a typo or a guess turns a mock assertion into.
MOCK_LOOKALIKES = frozenset(
    {
        "called_once",
        "called_once_with",
        "called_with",
        "has_calls",
        "not_called",
        "any_call",
        "awaited_once",
        "awaited_once_with",
        "awaited_with",
    }
)
MOCK_MISSPELLINGS = (
    "assret_",
    "asert_",
    "aseert_",
    "assrt_",
    "assert_called_once_with_",
)


def _is_asyncio_mark(node: ast.expr, aliases: set[str]) -> bool:
    text = ast.unparse(node)
    return text in aliases or text.split("(")[0] == "pytest.mark.asyncio"


def _asyncio_aliases(tree: ast.Module) -> set[str]:
    """``_ASYNC = pytest.mark.asyncio`` makes ``@_ASYNC`` the same mark."""
    aliases = {"pytest.mark.asyncio"}
    for node in tree.body:
        if isinstance(node, ast.Assign) and _is_asyncio_mark(node.value, aliases):
            aliases |= {ast.unparse(t) for t in node.targets}
    return aliases


def _module_marks_asyncio(tree: ast.Module, aliases: set[str]) -> bool:
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "pytestmark" for t in node.targets
        ):
            values = (
                node.value.elts if isinstance(node.value, ast.List | ast.Tuple) else [node.value]
            )
            if any(_is_asyncio_mark(v, aliases) for v in values):
                return True
    return False


def asyncio_marks_on_sync_tests(source: str) -> list[str]:
    tree = ast.parse(source)
    aliases = _asyncio_aliases(tree)
    whole_module = _module_marks_asyncio(tree, aliases)
    found: list[str] = []

    def visit(body: list[ast.stmt], inherited: bool) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                marked = inherited or any(_is_asyncio_mark(d, aliases) for d in node.decorator_list)
                visit(node.body, marked)
            elif isinstance(node, ast.FunctionDef) and node.name.startswith("test"):
                if inherited or any(_is_asyncio_mark(d, aliases) for d in node.decorator_list):
                    found.append(f"{node.name} (line {node.lineno})")

    visit(tree.body, whole_module)
    return found


def mock_pseudo_asserts(source: str) -> list[str]:
    return [
        f"{node.func.attr} (line {node.lineno})"
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and (node.func.attr in MOCK_LOOKALIKES or node.func.attr.startswith(MOCK_MISSPELLINGS))
    ]


def uncollected_tests(source: str) -> list[str]:
    found: list[str] = []
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name.startswith("Test"):
            if any(isinstance(n, ast.FunctionDef) and n.name == "__init__" for n in node.body):
                found.append(f"class {node.name} defines __init__ (line {node.lineno})")
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            for inner in ast.walk(node):
                if (
                    inner is not node
                    and isinstance(inner, ast.FunctionDef | ast.AsyncFunctionDef)
                    and inner.name.startswith("test_")
                ):
                    found.append(f"{inner.name} is nested in {node.name} (line {inner.lineno})")
    return found


def early_returns_in_property_tests(source: str) -> list[str]:
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        if not any(ast.unparse(d).split("(")[0].endswith("given") for d in node.decorator_list):
            continue
        stack: list[ast.AST] = list(node.body)
        while stack:
            current = stack.pop()
            if isinstance(
                current,
                ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda | ast.ClassDef,
            ):
                continue
            if isinstance(current, ast.Return):
                found.append(f"{node.name} returns at line {current.lineno}")
            stack.extend(ast.iter_child_nodes(current))
    return found


CHECKS = {
    "asyncio mark on a sync test": asyncio_marks_on_sync_tests,
    "mock pseudo-assert": mock_pseudo_asserts,
    "test that is never collected": uncollected_tests,
    "early return in a Hypothesis test": early_returns_in_property_tests,
}
MODULES = sorted(p for p in TESTS.rglob("test_*.py") if "__pycache__" not in p.parts)


def test_the_suite_has_modules_to_check() -> None:
    assert len(MODULES) > 100, f"found only {len(MODULES)} test modules under {TESTS}"


@pytest.mark.parametrize("check", sorted(CHECKS))
def test_no_test_module_has_it(check: str) -> None:
    offenders = [
        f"{path.relative_to(TESTS)}: {hit}"
        for path in MODULES
        for hit in CHECKS[check](path.read_text(encoding="utf-8"))
    ]
    assert not offenders, f"{check}:\n  " + "\n  ".join(offenders)


# --------------------------------------------------------------- planted examples

PLANTED = {
    "asyncio mark on a sync test": (
        "import pytest\n_A = pytest.mark.asyncio\n"
        "@pytest.mark.asyncio\ndef test_a(): pass\n"
        "@_A\nclass TestB:\n    def test_b(self): pass\n    async def test_c(self): pass\n",
        ["test_a", "test_b"],
    ),
    "mock pseudo-assert": (
        "def test_x(m):\n    m.called_once_with(1)\n    m.assret_called()\n"
        "    m.assert_called_once_with(1)\n",
        ["called_once_with", "assret_called"],
    ),
    "test that is never collected": (
        "class TestX:\n    def __init__(self): pass\ndef helper():\n    def test_inner(): pass\n",
        ["class TestX", "test_inner"],
    ),
    "early return in a Hypothesis test": (
        "from hypothesis import given\n@given(1)\ndef test_p(x):\n    if x:\n        return\n"
        "    def inner():\n        return 1\n",
        ["test_p returns at line 5"],
    ),
}


@pytest.mark.parametrize("check", sorted(CHECKS))
def test_each_check_fires_on_a_planted_example(check: str) -> None:
    source, expected = PLANTED[check]
    hits = CHECKS[check](source)
    assert len(hits) == len(expected), hits
    for hit, want in zip(hits, expected, strict=True):
        assert want in hit


@pytest.mark.parametrize("check", sorted(CHECKS))
def test_the_control_each_check_passes_a_clean_module(check: str) -> None:
    clean = (
        "import pytest\nfrom hypothesis import assume, given\n"
        "async def test_async(): pass\n"
        "def test_sync(m):\n    m.assert_called_once_with(1)\n    assert m.called\n"
        "class TestY:\n    def test_y(self): pass\n"
        "@given(1)\ndef test_p(x):\n    assume(x)\n    assert x\n"
    )
    assert CHECKS[check](clean) == []
