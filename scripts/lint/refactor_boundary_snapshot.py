"""Report refactor boundary risk counts.

This is a baseline-mode guardrail for large refactors. It does not fail by
default because the current tree has known legacy coupling. Use --strict only
after a specific baseline policy is in place.

Use --strict-touched during Phase 0 refactors. It still reports the full
baseline, but only fails on new strict findings relative to HEAD (working
tree) or the merge base (branch diff). Explicit --touched-file paths alone
are checked without a baseline. Moves count as additions at the new path
because the destination domain determines which imports are internal.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path


BACKEND_DIR = Path(__file__).resolve().parents[2]
APPS_DOMAINS_DIR = BACKEND_DIR / "apps" / "domains"
ACADEMY_DOMAIN_DIR = BACKEND_DIR / "academy" / "domain"
ACADEMY_ADAPTERS_DIR = BACKEND_DIR / "academy" / "adapters"
SCAN_ROOTS = (APPS_DOMAINS_DIR, ACADEMY_DOMAIN_DIR, ACADEMY_ADAPTERS_DIR)
BASELINE_SUMMARY = {
    "cross_domain_import": 97,
    "cross_domain_internal_import": 195,
    "domain_infra_import": 0,
}

SKIP_PARTS = {"__pycache__", ".git", ".venv", "venv", "migrations"}
INFRA_IMPORTS = {
    "boto3",
    "botocore",
    "requests",
    "redis",
    "fitz",
    "cv2",
    "ffmpeg",
    "libs.r2_client",
    "libs.redis",
}
DOMAIN_INTERNAL_SEGMENTS = {"models", "services", "views", "api", "serializers"}
PUBLIC_CONTRACT_SEGMENTS = {"contracts"}
STRICT_FINDING_KINDS = {
    "adapter_application_import",
    "cross_domain_internal_import",
    "decode_error",
    "domain_infra_import",
    "kernel_domain_django_import",
    "syntax_error",
}
ADAPTER_APPLICATION_IMPORT_ALLOWLIST = {
    "academy.application.ports",
    "academy.application.video",
}


@dataclass(frozen=True)
class Finding:
    kind: str
    path: str
    line: int
    detail: str


def iter_py_files(root: Path) -> list[Path]:
    if not root.exists():
        return []
    files: list[Path] = []
    for path in root.rglob("*.py"):
        if any(part in SKIP_PARTS for part in path.parts):
            continue
        files.append(path)
    return files


def module_names(node: ast.AST) -> list[tuple[str, int]]:
    names: list[tuple[str, int]] = []
    for child in ast.walk(node):
        if isinstance(child, ast.Import):
            for alias in child.names:
                names.append((alias.name, child.lineno))
        elif isinstance(child, ast.ImportFrom) and child.module:
            names.append((child.module, child.lineno))
    return names


def rel(path: Path) -> str:
    return path.relative_to(BACKEND_DIR).as_posix()


def is_scanned_python_file(path: Path) -> bool:
    if path.suffix != ".py":
        return False
    if any(part in SKIP_PARTS for part in path.parts):
        return False
    try:
        path.relative_to(BACKEND_DIR)
    except ValueError:
        return False
    return any(path.is_relative_to(root) for root in SCAN_ROOTS)


def normalize_repo_path(path_text: str) -> Path | None:
    path = Path(path_text)
    if not path.is_absolute():
        path = BACKEND_DIR / path
    # Keep the scanned path as the identity even if it links to another domain.
    path = Path(os.path.abspath(path))
    try:
        path.relative_to(BACKEND_DIR)
        path.resolve(strict=False).relative_to(BACKEND_DIR)
    except ValueError:
        return None
    return path


def git_output(*args: str) -> bytes:
    result = subprocess.run(
        ["git", "-C", str(BACKEND_DIR), *args],
        check=False,
        capture_output=True,
    )
    if result.returncode != 0:
        message = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(message.decode(errors="replace") or "git command failed")
    return result.stdout


def git_paths(*args: str) -> set[str]:
    # NUL output keeps Git from quoting non-ASCII names or splitting embedded newlines.
    return {os.fsdecode(name) for name in git_output(*args, "-z", "--").split(b"\0") if name}


def collect_touched_files(
    *,
    base_ref: str | None,
    explicit_files: list[str],
    include_working_tree: bool,
) -> set[str]:
    changed: set[str] = set(explicit_files)
    diff = ("diff", "--name-only", "--no-renames", "--diff-filter=AMT")

    if base_ref:
        changed.update(git_paths(*diff, base_ref, "HEAD"))

    if include_working_tree:
        changed.update(git_paths(*diff))
        changed.update(git_paths(*diff, "--cached"))
        changed.update(git_paths("ls-files", "--others", "--exclude-standard"))

    touched: set[str] = set()
    for item in changed:
        path = normalize_repo_path(item)
        if path and is_scanned_python_file(path):
            touched.add(rel(path))
    return touched


def findings_for_paths(findings: list[Finding], paths: set[str]) -> list[Finding]:
    return [finding for finding in findings if finding.path in paths]


def strict_findings_for_paths(findings: list[Finding], paths: set[str]) -> list[Finding]:
    return [
        finding
        for finding in findings_for_paths(findings, paths)
        if finding.kind in STRICT_FINDING_KINDS
    ]


def domain_name(path: Path) -> str | None:
    try:
        relative = path.relative_to(APPS_DOMAINS_DIR)
    except ValueError:
        return None
    if not relative.parts:
        return None
    return relative.parts[0]


def scan_source(path: Path, source: str) -> list[Finding]:
    try:
        tree = ast.parse(source, filename=str(path))
    except SyntaxError as exc:
        return [Finding("syntax_error", rel(path), exc.lineno or 0, exc.msg)]

    findings: list[Finding] = []
    source_domain = domain_name(path)
    imports = module_names(tree)

    for module, line in imports:
        if source_domain and module.startswith("apps.domains."):
            parts = module.split(".")
            target_domain = parts[2] if len(parts) > 2 else ""
            target_segment = parts[3] if len(parts) > 3 else ""
            if target_domain and target_domain != source_domain:
                if target_segment in PUBLIC_CONTRACT_SEGMENTS:
                    continue
                kind = "cross_domain_import"
                if target_segment in DOMAIN_INTERNAL_SEGMENTS:
                    kind = "cross_domain_internal_import"
                findings.append(Finding(kind, rel(path), line, module))

        if source_domain:
            for infra in INFRA_IMPORTS:
                if module == infra or module.startswith(infra + "."):
                    findings.append(Finding("domain_infra_import", rel(path), line, module))
                    break

        if path.is_relative_to(ACADEMY_DOMAIN_DIR):
            if module == "django" or module.startswith("django."):
                findings.append(Finding("kernel_domain_django_import", rel(path), line, module))

        if path.is_relative_to(ACADEMY_ADAPTERS_DIR):
            if module == "academy.application" or module.startswith("academy.application."):
                allowed = any(
                    module == allowed_module or module.startswith(allowed_module + ".")
                    for allowed_module in ADAPTER_APPLICATION_IMPORT_ALLOWLIST
                )
                if not allowed:
                    findings.append(Finding("adapter_application_import", rel(path), line, module))

    return findings


def scan_file(path: Path) -> list[Finding]:
    try:
        source = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        return [Finding("decode_error", rel(path), 0, str(exc))]
    return scan_source(path, source)


def summarize(findings: list[Finding]) -> dict[str, int]:
    summary: dict[str, int] = {}
    for finding in findings:
        summary[finding.kind] = summary.get(finding.kind, 0) + 1
    return dict(sorted(summary.items()))


def is_test_path(path: str) -> bool:
    parts = Path(path).parts
    return (
        "tests" in parts
        or any(part.startswith("test_") for part in parts)
        or Path(path).name == "tests.py"
    )


def split_runtime_test_findings(findings: list[Finding]) -> tuple[list[Finding], list[Finding]]:
    runtime_findings: list[Finding] = []
    test_findings: list[Finding] = []
    for finding in findings:
        if is_test_path(finding.path):
            test_findings.append(finding)
        else:
            runtime_findings.append(finding)
    return runtime_findings, test_findings


def finding_identity(finding: Finding) -> tuple[str, str, str]:
    """Stable identity for baseline comparison. Line numbers may shift during safe edits."""
    return (finding.kind, finding.path, finding.detail)


def exclude_base_findings(
    current_findings: list[Finding],
    base_findings: list[Finding],
) -> list[Finding]:
    """Return only boundary identities introduced after the comparison ref."""
    base_identities = {finding_identity(item) for item in base_findings}
    return [
        item
        for item in current_findings
        if finding_identity(item) not in base_identities
    ]


def read_git_file(ref: str, repo_path: str) -> str | None:
    result = subprocess.run(
        ["git", "-C", str(BACKEND_DIR), "show", f"{ref}:{repo_path}"],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        return None
    return result.stdout


def collect_base_findings(base_ref: str, paths: set[str]) -> list[Finding]:
    base_findings: list[Finding] = []
    for repo_path in paths:
        path = normalize_repo_path(repo_path)
        if not path:
            continue
        source = read_git_file(base_ref, repo_path)
        if source is None:
            continue
        base_findings.extend(scan_source(path, source))
    return base_findings


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", action="store_true", help="Print machine-readable JSON")
    parser.add_argument("--strict", action="store_true", help="Exit 1 when any finding exists")
    parser.add_argument(
        "--strict-touched",
        action="store_true",
        help="Exit 1 for new strict findings in changed Python files",
    )
    parser.add_argument(
        "--base-ref",
        help="Git base ref for touched-file mode; compares BASE...HEAD",
    )
    parser.add_argument(
        "--include-working-tree",
        action="store_true",
        help="Include unstaged, staged, and untracked files in touched-file mode",
    )
    parser.add_argument(
        "--touched-file",
        action="append",
        default=[],
        help="Explicit touched file path for strict-touched mode; repeatable",
    )
    parser.add_argument(
        "--enforce-baseline",
        action="store_true",
        help="Exit 1 when any finding count exceeds BASELINE_SUMMARY",
    )
    args = parser.parse_args()

    files = [path for root in SCAN_ROOTS for path in iter_py_files(root)]
    findings: list[Finding] = []
    for path in files:
        findings.extend(scan_file(path))

    summary = summarize(findings)
    runtime_findings, test_findings = split_runtime_test_findings(findings)
    runtime_summary = summarize(runtime_findings)
    test_summary = summarize(test_findings)
    touched_files: set[str] = set()
    strict_findings: list[Finding] = []
    strict_touched = args.strict_touched
    if strict_touched:
        include_working_tree = args.include_working_tree or not args.base_ref and not args.touched_file
        try:
            # Match BASE...HEAD for both the path list and its historical contents.
            base = None
            if args.base_ref:
                base = git_output("merge-base", args.base_ref, "HEAD").decode().strip()
            touched_files = collect_touched_files(
                base_ref=base,
                explicit_files=args.touched_file,
                include_working_tree=include_working_tree,
            )
        except RuntimeError as exc:
            print(f"error: could not resolve touched files: {exc}", file=sys.stderr)
            return 2
        strict_findings = strict_findings_for_paths(findings, touched_files)
        comparison_ref = base or ("HEAD" if include_working_tree else None)
        if comparison_ref and strict_findings:
            base_findings = collect_base_findings(comparison_ref, {item.path for item in strict_findings})
            strict_findings = exclude_base_findings(
                strict_findings,
                base_findings,
            )

    payload = {
        "backend": str(BACKEND_DIR),
        "files_scanned": len(files),
        "summary": summary,
        "runtime_summary": runtime_summary,
        "test_summary": test_summary,
        "runtime_findings_count": len(runtime_findings),
        "test_findings_count": len(test_findings),
        "findings": [asdict(item) for item in findings],
        "strict_touched": strict_touched,
        "touched_files": sorted(touched_files),
        "strict_summary": summarize(strict_findings),
        "strict_findings": [asdict(item) for item in strict_findings],
    }

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print("Refactor boundary snapshot")
        print(f"backend: {BACKEND_DIR}")
        print(f"files_scanned: {len(files)}")
        if not summary:
            print("summary: no findings")
        else:
            print("summary:")
            for kind, count in summary.items():
                print(f"  {kind}: {count}")
        print(f"runtime findings: {len(runtime_findings)}")
        if runtime_summary:
            print("runtime summary:")
            for kind, count in runtime_summary.items():
                print(f"  {kind}: {count}")
        print(f"test findings: {len(test_findings)}")
        if test_summary:
            print("test summary:")
            for kind, count in test_summary.items():
                print(f"  {kind}: {count}")
        if findings:
            print("sample findings:")
            for finding in findings[:30]:
                print(f"  {finding.kind} {finding.path}:{finding.line} {finding.detail}")
        if strict_touched:
            print(f"strict touched files: {len(touched_files)}")
            if touched_files:
                for path in sorted(touched_files):
                    print(f"  {path}")
            if strict_findings:
                print("strict touched findings:")
                for finding in strict_findings:
                    print(f"  {finding.kind} {finding.path}:{finding.line} {finding.detail}")

    if args.strict and findings:
        return 1
    if strict_touched and strict_findings:
        return 1
    if args.enforce_baseline:
        regressions = {
            kind: (summary.get(kind, 0), baseline)
            for kind, baseline in BASELINE_SUMMARY.items()
            if summary.get(kind, 0) > baseline
        }
        if regressions:
            for kind, (actual, baseline) in regressions.items():
                print(
                    f"baseline regression: {kind} actual={actual} baseline={baseline}",
                    file=sys.stderr,
                )
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
