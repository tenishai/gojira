"""Every real client reads only attributes it sets.

The CLI-backed clients (gcloud, kubectl, gh, the GitHub App) are faked in
almost every test, so a method that reads `self._runner` where the constructor
set `self._run` passes the suite and fails under an operator's finger. v1.6.1
shipped exactly that in `GcloudClient.copy_image`. This walks each client's
source: any `self.<name>` a method reads must be assigned somewhere in the
class (or a base class in the same module), be a method, or a class attribute.
"""

import ast
from pathlib import Path

import pytest

import gojira

CLIENT_FILES = ["gcp.py", "k8s.py", "github.py", "shell.py"]


def _classes(tree: ast.Module) -> dict[str, ast.ClassDef]:
    return {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}


def _defined(cls: ast.ClassDef, classes: dict[str, ast.ClassDef]) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(cls):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node in cls.body:
            names.add(node.name)
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Store):
            if isinstance(node.value, ast.Name) and node.value.id == "self":
                names.add(node.attr)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node in cls.body:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            names.update(t.id for t in targets if isinstance(t, ast.Name))
    for base in cls.bases:
        if isinstance(base, ast.Name) and base.id in classes:
            names |= _defined(classes[base.id], classes)
    return names


def _reads(cls: ast.ClassDef) -> list[tuple[str, str]]:
    out = []
    for fn in cls.body:
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for node in ast.walk(fn):
            if (isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load)
                    and isinstance(node.value, ast.Name) and node.value.id == "self"):
                out.append((fn.name, node.attr))
    return out


def _cases():
    root = Path(gojira.__file__).parent
    for name in CLIENT_FILES:
        tree = ast.parse((root / name).read_text())
        classes = _classes(tree)
        for cls in classes.values():
            yield pytest.param(name, cls, classes, id=f"{name}::{cls.name}")


@pytest.mark.parametrize("name,cls,classes", list(_cases()))
def test_client_reads_only_attributes_it_sets(name, cls, classes):
    defined = _defined(cls, classes)
    unknown = sorted({f"{method} reads self.{attr}" for method, attr in _reads(cls) if attr not in defined})
    assert not unknown, f"{name} {cls.name}: {unknown}"
