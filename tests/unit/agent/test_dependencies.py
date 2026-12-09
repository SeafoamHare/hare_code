"""hare_code.agent depends on nothing else in hare_code; core will depend on it, never the reverse."""

import ast
from pathlib import Path

import hare_code.agent

AGENT_DIR = Path(hare_code.agent.__file__).parent


def _imported_modules(path: Path) -> set[str]:
    modules: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            modules.add(node.module)
    return modules


def test_agent_imports_only_itself_from_hare_code() -> None:
    files = sorted(AGENT_DIR.rglob("*.py"))
    assert files, f"no modules found in {AGENT_DIR}"
    offenders = {
        f"{path.relative_to(AGENT_DIR)}: {module}"
        for path in files
        for module in _imported_modules(path)
        if module.startswith("hare_code") and not module.startswith("hare_code.agent")
    }
    assert not offenders, (
        f"hare_code.agent must not import the rest of hare_code: {sorted(offenders)}"
    )
