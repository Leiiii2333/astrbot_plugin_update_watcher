"""Deterministic repository guardrails for recurring agent mistakes.

Each rule fails with an error message naming the exact file, API, or pattern to use instead.
Supports optional ``--target <file>`` to test a single file (used for negative proof checks).
"""

from __future__ import annotations

import argparse
import ast
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {".git", ".scratch", "__pycache__", ".pytest_cache", ".ruff_cache", "web_src", "views", "node_modules"}

RE_CARDKIT = re.compile(r"\bcardkit\.v1\.card\b")
RE_DETACHED = re.compile(r"\bDETACHED_PROCESS\b")
RE_PS_NULL_REDIR = re.compile(r"(?:^|[^|])\d*>\s*\$null\b", re.IGNORECASE)
RE_HARDCODED_MAIN_VERSION = re.compile(r"""(?:"version"\s*:\s*"v?\d+\.\d+\.\d+"|状态检查\s*·\s*v\d+\.\d+\.\d+)""")


def _iter_repo_files(root: Path) -> list[Path]:
    files: list[Path] = []
    for path in root.rglob("*"):
        if any(part in SKIP_DIRS or part.startswith("tmp") for part in path.relative_to(root).parts):
            continue
        if path.is_file():
            files.append(path)
    return files


def check_file(path: Path, *, repo_root: Path = REPO_ROOT) -> list[str]:
    """Return list of guardrail violation strings for a single file."""
    errors: list[str] = []
    resolved = path.resolve()
    if resolved == Path(__file__).resolve():
        return errors

    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return errors

    rel = str(path.relative_to(repo_root)) if resolved.is_relative_to(repo_root.resolve()) else str(path)

    if path.suffix == ".py":
        for lineno, line in enumerate(text.splitlines(), 1):
            if "guardrail: allow" in line:
                continue
            if RE_CARDKIT.search(line):
                errors.append(
                    f"{rel}:{lineno}: Do not use Feishu CardKit API (requires extra cardkit:card:write scope, error 99991672). "
                    "Use im.v1.message.acreate(msg_type='interactive', content=json.dumps(card)) "
                    "(see main.py:_send_lark_card)."
                )
            if path.name == "main.py" and RE_HARDCODED_MAIN_VERSION.search(line):
                errors.append(
                    f"{rel}:{lineno}: Do not hardcode plugin version strings in main.py. "
                    "Use PLUGIN_VERSION (loaded from metadata.yaml) as the single source of truth."
                )
            if RE_DETACHED.search(line):
                errors.append(
                    f"{rel}:{lineno}: Do not use subprocess.DETACHED_PROCESS on Windows (pops a visible console "
                    "window over fullscreen apps). Use subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW."
                )

        if path.name == "main.py":
            try:
                tree = ast.parse(text, filename=rel)
            except SyntaxError:
                tree = None
            if tree is not None:
                for node in ast.walk(tree):
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        if node.name == "_discover_rule_manual":
                            continue
                        for child in ast.walk(node):
                            if isinstance(child, ast.Name) and child.id == "discover_manual_details":
                                errors.append(
                                    f"{rel}:{child.lineno}: Do not reference discover_manual_details inside "
                                    f"main.py:{node.name}. Call `await self._discover_rule_manual(spec)` instead."
                                )
                                break

    elif path.suffix == ".ps1":
        for lineno, line in enumerate(text.splitlines(), 1):
            if "guardrail: allow" in line or line.lstrip().startswith("#"):
                continue
            if RE_PS_NULL_REDIR.search(line):
                errors.append(
                    f"{rel}:{lineno}: Do not use '> $null' in PowerShell (can create a literal '$null' file). "
                    "Use '| Out-Null' or '$null = ...' instead."
                )

    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run plugin guardrail lint checks.")
    parser.add_argument("--target", action="append", default=[], help="Check specific file(s) instead of full repo.")
    args = parser.parse_args(argv)

    targets = [Path(t) for t in args.target] if args.target else _iter_repo_files(REPO_ROOT)
    all_errors: list[str] = []
    for target in targets:
        all_errors.extend(check_file(target))

    if all_errors:
        for err in all_errors:
            print(f"[GUARDRAIL] {err}", file=sys.stderr)
        return 1
    print(f"lint_guardrails: OK ({len(targets)} files checked)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
