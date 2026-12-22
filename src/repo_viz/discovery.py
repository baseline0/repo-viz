"""Hierarchy construction and git-backed source discovery.

## Specification Map

- ``module_dotted`` — repo-relative path to importable dotted module name.
- ``checkout_of`` — checkout name owning a workspace-relative path, or the empty
  string for a plain repository; a top-level directory that is not a checkout is
  never mistaken for one.
- ``module_identity`` — checkout-relative dotted module name and containing package
  parts for a path. Module identity is per checkout (``alpha/pkg/core.py`` is
  ``pkg.core``) while node ids stay workspace-relative.
- ``module_index`` — checkout to dotted module name to file node id. The index is
  per checkout, so the same package name in two checkouts stays two entries and an
  import can never cross-bind between them.
- ``build_hierarchy`` — root, directory membranes and file cells from tracked paths;
  rejects paths that are not repository-relative instead of building an empty node.
- ``list_python_files`` — tracked ``*.py`` files, ignoring whatever git ignores.
  A workspace root that is not itself a repository contributes the files of its
  repository checkouts (symlinks followed), skipping non-repository entries and
  checkouts with no Python files; with nothing to contribute it raises
  ``NotARepositoryError`` naming the root.
- ``repository_checkouts`` — immediate child directories that are repository checkouts.
- ``checkout_names`` — the checkout names of a workspace root, empty for a single
  repository, so callers can scope module identity without re-deciding the layout.
- ``NotARepositoryError`` — clear diagnostic for a target that is neither a
  repository nor a workspace of repository checkouts.
"""

from __future__ import annotations

import subprocess
from collections.abc import Collection, Iterable
from pathlib import Path

from repo_viz.model import ROOT_ID, Node, NodeKind


class NotARepositoryError(RuntimeError):
    """The target is neither a git repository nor a workspace of repository checkouts."""


def module_dotted(rel_path: str) -> str:
    """Return the dotted module name for a repo-relative ``.py`` path."""
    parts = rel_path.replace("\\", "/").removesuffix(".py").split("/")
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _relative_parts(path: str) -> tuple[str, ...]:
    """Split a repository-relative path, rejecting forms that cannot name a node."""
    parts = tuple(path.split("/"))
    if not path or path.startswith("/") or any(part in {"", ".", ".."} for part in parts):
        raise ValueError(f"hierarchy paths must be repository-relative: {path!r}")
    return parts


def build_hierarchy(rel_paths: Iterable[str], repo_label: str = "repo") -> tuple[Node, ...]:
    """Build the root, every directory membrane, and every file cell exactly once."""
    paths = sorted(rel_paths)
    nodes: dict[str, Node] = {
        ROOT_ID: Node(id=ROOT_ID, label=repo_label, kind=NodeKind.MEMBRANE, lod_rank=0),
        "external": Node(
            id="external",
            label="external systems",
            kind=NodeKind.MEMBRANE,
            parent=ROOT_ID,
            lod_rank=1,
            tags=frozenset({"external"}),
        ),
    }
    packages = {("/".join(path.split("/")[:-1])) for path in paths if path.endswith("__init__.py")}
    for path in paths:
        parts = _relative_parts(path)
        for depth in range(1, len(parts)):
            membrane_id = "/".join(parts[:depth])
            parent = "/".join(parts[: depth - 1]) if depth > 1 else ROOT_ID
            if membrane_id not in nodes:
                tags = frozenset({"package"}) if membrane_id in packages else frozenset()
                nodes[membrane_id] = Node(
                    id=membrane_id,
                    label=parts[depth - 1],
                    kind=NodeKind.MEMBRANE,
                    parent=parent,
                    lod_rank=min(depth, 4),
                    tags=tags,
                )
        file_id = path
        parent = "/".join(parts[:-1]) or ROOT_ID
        nodes[file_id] = Node(
            id=file_id,
            label=parts[-1],
            kind=NodeKind.FILE,
            parent=parent,
            lod_rank=min(len(parts), 4),
            path=path,
        )
    return tuple(nodes[node_id] for node_id in sorted(nodes))


def checkout_of(rel_path: str, checkouts: Collection[str] = ()) -> str:
    """Return the checkout owning a workspace-relative path, or '' for a plain repository."""
    head, separator, _ = rel_path.replace("\\", "/").partition("/")
    return head if separator and head in checkouts else ""


def module_identity(rel_path: str, checkouts: Collection[str] = ()) -> tuple[str, tuple[str, ...]]:
    """Return a path's checkout-relative dotted module name and containing package parts.

    ``rel_path`` is repository- or workspace-relative. When its first segment names
    a checkout, that segment is dropped: ``alpha/pkg/core.py`` is module ``pkg.core``
    of package ``pkg`` inside ``alpha``. Node ids are unaffected and stay
    workspace-relative.
    """
    path = rel_path.replace("\\", "/")
    checkout = checkout_of(path, checkouts)
    relative = path[len(checkout) + 1 :] if checkout else path
    return module_dotted(relative), tuple(relative.split("/")[:-1])


def module_index(nodes: Iterable[Node], checkouts: Collection[str] = ()) -> dict[str, dict[str, str]]:
    """Map checkout to dotted module name to file node id for import resolution.

    The index is per checkout so an import written inside one checkout can never
    bind to a same-named package in another. A plain repository has a single entry
    under the empty checkout name.
    """
    index: dict[str, dict[str, str]] = {}
    for node in nodes:
        if node.kind is not NodeKind.FILE or node.path is None:
            continue
        path = str(node.path)
        module, _ = module_identity(path, checkouts)
        index.setdefault(checkout_of(path, checkouts), {}).setdefault(module, node.id)
    return index


def _git_python_files(repo_root: Path) -> tuple[str, ...] | None:
    """Tracked Python files relative to ``repo_root``, or None when git cannot answer."""
    try:
        result = subprocess.run(
            ["git", "ls-files", "-z", "--", "*.py"],
            cwd=repo_root,
            capture_output=True,
            check=False,
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    return tuple(item for item in result.stdout.decode("utf-8").split("\0") if item)


def _filesystem_python_files(repo_root: Path) -> tuple[str, ...]:
    """Repository-relative Python files on disk, for a checkout git cannot enumerate."""
    return tuple(
        path.relative_to(repo_root).as_posix()
        for path in sorted(repo_root.rglob("*.py"))
        if path.is_file() and ".git" not in path.parts and ".venv" not in path.parts
    )


def repository_checkouts(root: Path) -> tuple[Path, ...]:
    """Immediate child directories that are repository checkouts; symlinks are followed."""
    return tuple(entry for entry in sorted(root.iterdir()) if entry.is_dir() and (entry / ".git").exists())


def checkout_names(repo_root: Path) -> tuple[str, ...]:
    """Return a workspace root's checkout names, or () when the root is one repository.

    Mirrors :func:`list_python_files`: a root git can enumerate is a single
    repository, while a root that is not itself a repository is a workspace of
    checkouts.
    """
    if not repo_root.is_dir() or _git_python_files(repo_root) is not None:
        return ()
    return tuple(checkout.name for checkout in repository_checkouts(repo_root))


def list_python_files(repo_root: Path) -> tuple[str, ...]:
    """List tracked Python files, or the files of a workspace root's repository checkouts.

    A directory that is not itself a repository is treated as a workspace root:
    each immediate child that is a repository checkout (a directory or symlink
    with a ``.git`` entry) contributes its tracked Python files under its own
    name. Non-repository entries and checkouts with no Python files are skipped.
    When the root is neither a repository nor a workspace of checkouts, the
    diagnostic names the root instead of failing later on an empty node id.
    """
    if not repo_root.is_dir():
        raise NotARepositoryError(f"{repo_root} is not a directory")
    tracked = _git_python_files(repo_root)
    if tracked is not None:
        return tracked
    paths: list[str] = []
    for checkout in repository_checkouts(repo_root):
        files = _git_python_files(checkout)
        if files is None:
            files = _filesystem_python_files(checkout)
        paths.extend(f"{checkout.name}/{item}" for item in files)
    if not paths:
        raise NotARepositoryError(
            f"{repo_root} is not a git repository and holds no repository checkout with Python files"
        )
    return tuple(paths)


def git_output(repo_root: Path, *args: str) -> str:
    """Run a read-only git command and return stdout, or an empty string on failure."""
    result = subprocess.run(["git", *args], cwd=repo_root, capture_output=True, check=False)
    return result.stdout.decode("utf-8", errors="replace") if result.returncode == 0 else ""
