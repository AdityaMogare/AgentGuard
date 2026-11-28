"""Structured remediation edits → apply/parse gate → unified diff."""
from __future__ import annotations

import ast
import difflib
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


def apply_edits(
    edits: List[Dict[str, Any]],
    *,
    dry_run: bool = True,
    root: Optional[Path] = None,
) -> Dict[str, Any]:
    """
    Apply structured edits. Each edit is one of:
      - replace_regex: pattern + replacement (+ optional fallback_insert)
      - insert_if_missing: marker + text
      - replace_span: old_str + new_str (exact)
      - add_helper: marker + text, inserted after the module's last top-level import
      - decorate_function: function (name or Class.method) + decorator line,
        inserted directly above ``def`` (innermost decorator)

    Files are re-parsed with ast.parse after edits; only then is a unified
    diff emitted. dry_run=True never writes to disk.
    """
    root = Path(root).resolve() if root else Path.cwd().resolve()
    if not edits:
        return {
            "ok": True,
            "skipped": True,
            "unified_diff": "",
            "files": [],
            "detail": "No edits proposed.",
        }

    file_before: Dict[Path, str] = {}
    file_after: Dict[Path, str] = {}
    applied: List[Dict[str, Any]] = []
    errors: List[str] = []

    for edit in edits:
        rel = edit.get("path")
        if not rel:
            errors.append("edit missing path")
            continue
        path = (root / rel).resolve()
        if not _is_relative_to(path, root):
            errors.append(f"path escapes root: {rel}")
            continue
        if path not in file_before:
            if not path.exists():
                # Create stub only for insert actions when file missing
                if edit.get("action") == "insert_if_missing":
                    file_before[path] = ""
                else:
                    errors.append(f"file not found: {rel}")
                    continue
            else:
                file_before[path] = path.read_text(encoding="utf-8")
            file_after[path] = file_before[path]

        try:
            file_after[path], note = _apply_one(file_after[path], edit)
            applied.append({"path": rel, "note": note, "rationale": edit.get("rationale")})
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{rel}: {exc}")

    if errors and not applied:
        return {"ok": False, "error": "; ".join(errors), "unified_diff": "", "files": []}

    # Parse gate
    parse_errors: List[str] = []
    for path, text in file_after.items():
        if path.suffix == ".py" or text.lstrip().startswith(("import ", "from ", "def ", "class ")):
            try:
                ast.parse(text)
            except SyntaxError as exc:
                parse_errors.append(f"{path.name}: {exc}")

    if parse_errors:
        return {
            "ok": False,
            "error": "parse gate failed: " + "; ".join(parse_errors),
            "unified_diff": "",
            "files": [_relpath(p, root) for p in file_after],
            "applied": applied,
        }

    diffs: List[str] = []
    files_meta = []
    for path in file_after:
        before = file_before.get(path, "")
        after = file_after[path]
        if before == after:
            continue
        rel = _relpath(path, root)
        diff = difflib.unified_diff(
            before.splitlines(keepends=True),
            after.splitlines(keepends=True),
            fromfile=f"a/{rel}",
            tofile=f"b/{rel}",
        )
        diffs.append("".join(diff))
        files_meta.append(rel)
        if not dry_run:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(after, encoding="utf-8")

    return {
        "ok": True,
        "dry_run": dry_run,
        "unified_diff": "".join(diffs),
        "files": files_meta,
        "applied": applied,
        "warnings": errors,
    }


def _apply_one(text: str, edit: Dict[str, Any]) -> Tuple[str, str]:
    action = edit.get("action") or "replace_span"
    if action == "replace_regex":
        pattern = edit["pattern"]
        replacement = edit["replacement"]
        new_text, n = re.subn(pattern, replacement, text, count=1)
        if n:
            return new_text, f"replace_regex matched {n}"
        fallback = edit.get("fallback_text")
        after = edit.get("fallback_insert_after")
        if fallback and after and after in text:
            idx = text.find(after)
            # insert after the line containing after
            line_end = text.find("\n", idx)
            if line_end == -1:
                line_end = len(text)
            new_text = text[: line_end + 1] + fallback + text[line_end + 1 :]
            return new_text, "replace_regex fallback insert"
        if fallback:
            return text + fallback, "replace_regex append fallback"
        raise ValueError("replace_regex: no match and no fallback")

    if action == "insert_if_missing":
        marker = edit.get("marker") or ""
        chunk = edit.get("text") or ""
        if marker and marker in text:
            return text, "insert_if_missing: already present"
        return text + chunk, "insert_if_missing: appended"

    if action == "add_helper":
        marker = edit.get("marker") or ""
        if marker and marker in text:
            return text, "add_helper: already present"
        lines = text.splitlines(keepends=True)
        tree = ast.parse(text)
        imports = [n for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))]
        at = max((n.end_lineno for n in imports), default=0)
        # Keep module-level try/except import blocks together: insert after them too.
        for n in tree.body:
            if isinstance(n, ast.Try) and any(isinstance(b, (ast.Import, ast.ImportFrom)) for b in n.body):
                at = max(at, n.end_lineno)
        chunk = edit.get("text") or ""
        if not chunk.endswith("\n"):
            chunk += "\n"
        return "".join(lines[:at]) + chunk + "".join(lines[at:]), f"add_helper: after line {at}"

    if action == "decorate_function":
        name = edit["function"]
        decorator = edit["decorator"].strip()
        tree = ast.parse(text)
        node = _find_function(tree, name)
        if node is None:
            raise ValueError(f"decorate_function: function {name!r} not found")
        lines = text.splitlines(keepends=True)
        existing = [ast.get_source_segment(text, d) or "" for d in node.decorator_list]
        if any(decorator.lstrip("@").split("(")[0] == e.split("(")[0] for e in existing):
            return text, "decorate_function: already decorated"
        def_line = lines[node.lineno - 1]
        indent = def_line[: len(def_line) - len(def_line.lstrip())]
        lines.insert(node.lineno - 1, f"{indent}{decorator}\n")
        return "".join(lines), f"decorate_function: {name}"

    if action == "replace_span":
        old = edit["old_str"]
        new = edit["new_str"]
        if old not in text:
            raise ValueError("replace_span: old_str not found")
        return text.replace(old, new, 1), "replace_span"

    raise ValueError(f"unknown edit action: {action}")


def _find_function(tree: ast.Module, name: str):
    """Locate a module-level function or ``Class.method`` by name."""
    parts = name.split(".")
    body = tree.body
    for i, part in enumerate(parts):
        last = i == len(parts) - 1
        match = None
        for n in body:
            if last and isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == part:
                match = n
            elif not last and isinstance(n, ast.ClassDef) and n.name == part:
                match = n
        if match is None:
            return None
        if last:
            return match
        body = match.body
    return None


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _relpath(path: Path, root: Path) -> str:
    try:
        return str(path.relative_to(root))
    except ValueError:
        return str(path)
