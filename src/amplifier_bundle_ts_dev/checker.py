"""Core TypeScript/JavaScript checking logic.

This module contains all the checking logic, shared by:
- Tool module (ts_check tool for agents)
- Hook module (automatic checks on file events)
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from .config import find_project_root
from .config import has_eslint_config
from .config import has_typescript_config
from .config import load_config
from .models import CheckConfig
from .models import CheckResult
from .models import Issue
from .models import Severity
from .structure import analyze_file
from .structure import is_excluded


class TypeScriptChecker:
    """Main checker that orchestrates ESLint, Prettier, tsc, and stub detection."""

    # File extensions to check
    TS_EXTENSIONS = {".ts", ".tsx", ".mts", ".cts"}
    JS_EXTENSIONS = {".js", ".jsx", ".mjs", ".cjs"}
    ALL_EXTENSIONS = TS_EXTENSIONS | JS_EXTENSIONS

    def __init__(
        self,
        config: CheckConfig | None = None,
        *,
        working_dir: Path | None = None,
        workspace_root: Path | None = None,
    ):
        """Keep operand cwd, host authorization boundary, and package root distinct."""
        self.working_dir = (working_dir or Path.cwd()).resolve()
        self.workspace_root = (workspace_root or self.working_dir).resolve()
        if not self.working_dir.is_relative_to(self.workspace_root):
            raise ValueError("Working directory is outside the workspace")
        project_root = find_project_root(self.working_dir)
        self.project_root = (
            project_root if project_root and project_root.is_relative_to(self.workspace_root) else self.working_dir
        )
        self.config = config or load_config(self.project_root)

    def check_files(self, paths: list[str | Path], fix: bool = False) -> CheckResult:
        """Run all enabled checks on the given paths.

        Args:
            paths: Files or directories to check
            fix: If True, auto-fix issues where possible

        Returns:
            CheckResult with all issues found
        """
        if not paths:
            paths = [self.working_dir]

        try:
            path_strs = validate_paths(paths, self.workspace_root, self.working_dir)
        except ValueError as exc:
            return CheckResult(
                issues=[
                    Issue(
                        file="",
                        line=0,
                        column=0,
                        code="INVALID-PATH",
                        message=str(exc),
                        severity=Severity.ERROR,
                        source="ts-check",
                    )
                ]
            )
        results = CheckResult(files_checked=self._count_ts_js_files(path_strs))

        if self.config.enable_eslint:
            eslint_result = self._run_eslint(path_strs, fix=fix)
            results = results.merge(eslint_result)

        if self.config.enable_prettier:
            prettier_result = self._run_prettier(path_strs, fix=fix)
            results = results.merge(prettier_result)

        if self.config.enable_tsc:
            tsc_result = self._run_tsc(path_strs)
            results = results.merge(tsc_result)

        if self.config.enable_stub_check:
            stub_result = self._run_stub_check(path_strs)
            results = results.merge(stub_result)

        if self.config.enable_structure_check or self.config.enable_complexity_check:
            eslint_complexity = {
                (self.working_dir / i.file).resolve()
                for i in results.issues
                if i.source == "eslint" and i.code == "complexity" and i.file
            }
            results = results.merge(self._run_structure(path_strs, eslint_complexity))

        return results

    def _run_structure(self, paths: list[str], eslint_complexity: set[Path]) -> CheckResult:
        """Scan selected files without subprocesses, pruning generated directories."""
        issues = []
        seen: set[Path] = set()
        candidates = []
        for value in paths:
            path = Path(value)
            if path.is_dir():
                for directory, dirs, files in os.walk(path):
                    dirs[:] = [
                        d
                        for d in dirs
                        if not is_excluded(Path(directory) / d / "_", self.config.structure_exclude_patterns)
                    ]
                    candidates.extend(Path(directory) / f for f in files if Path(f).suffix in self.ALL_EXTENSIONS)
            else:
                candidates.append(path)
        for path in candidates:
            if is_excluded(path, self.config.structure_exclude_patterns):
                continue
            try:
                canonical = Path(validate_paths([path], self.workspace_root, self.working_dir)[0])
            except ValueError as exc:
                issues.append(Issue(str(path), 0, 0, "INVALID-PATH", str(exc), Severity.ERROR, "structure"))
                continue
            if canonical in seen:
                continue
            seen.add(canonical)
            issues.extend(analyze_file(canonical, self.config, skip_complexity=canonical in eslint_complexity))
        checks = []
        if self.config.enable_structure_check:
            checks.append("structure")
        if self.config.enable_complexity_check:
            checks.append("complexity")
        return CheckResult(issues=issues, checks_run=checks)

    def check_content(self, content: str, filename: str = "stdin.ts") -> CheckResult:
        """Check TypeScript/JavaScript content string.

        Args:
            content: Source code as string
            filename: Virtual filename for error reporting

        Returns:
            CheckResult with issues found
        """
        # Determine extension from filename
        ext = Path(filename).suffix or ".ts"

        temp_dir = self.working_dir
        with tempfile.NamedTemporaryFile(mode="w", suffix=ext, dir=temp_dir, delete=False) as f:
            f.write(content)
            temp_path = f.name

        try:
            result = self.check_files([temp_path])
            # Rewrite paths to use the original filename
            for issue in result.issues:
                if issue.file == temp_path:
                    issue.file = filename
            return result
        finally:
            Path(temp_path).unlink(missing_ok=True)

    def _count_ts_js_files(self, paths: list[str]) -> int:
        """Count TypeScript/JavaScript files in the given paths."""
        count = 0
        for path_str in paths:
            path = Path(path_str)
            if path.is_file() and path.suffix in self.ALL_EXTENSIONS:
                count += 1
            elif path.is_dir():
                for ext in self.ALL_EXTENSIONS:
                    count += len(list(path.rglob(f"*{ext}")))
        return count

    def _find_executable(self, name: str) -> str | None:
        """Find an executable only after the caller explicitly trusts external tools."""
        if self.config.allow_external_tools is not True:
            return None

        if self.project_root:
            # npm's .bin links normally point to sibling packages, not into .bin.
            install_dir = self.project_root / "node_modules"
            local_bin = (install_dir / ".bin" / name).resolve()
            if (
                local_bin.is_relative_to(install_dir)
                and local_bin.is_relative_to(self.workspace_root)
                and local_bin.is_file()
            ):
                return str(local_bin)

        return shutil.which(name)

    def _tool_unavailable(self, name: str) -> CheckResult:
        if self.config.allow_external_tools is not True:
            return CheckResult(
                issues=[
                    Issue(
                        file="",
                        line=0,
                        column=0,
                        code="TOOL-EXECUTION-DISABLED",
                        message=(
                            f"{name} was not run because external tools are disabled. "
                            "Set allow_external_tools in trusted host configuration to opt in."
                        ),
                        severity=Severity.ERROR,
                        source=name,
                    )
                ],
                checks_run=[name],
            )

        return CheckResult(
            issues=[
                Issue(
                    file="",
                    line=0,
                    column=0,
                    code="TOOL-NOT-FOUND",
                    message=f"{name} not found. Install it in the trusted host environment.",
                    severity=Severity.WARNING,
                    source=name,
                )
            ],
            checks_run=[name],
        )

    def _check_failed(self, name: str, message: str, detail: str = "") -> CheckResult:
        """Report a checker failure without flooding tool or hook output."""
        detail = detail.strip()
        if detail:
            message += " " + detail[:1000] + ("..." if len(detail) > 1000 else "")
        return CheckResult(
            issues=[
                Issue(
                    file="",
                    line=0,
                    column=0,
                    code="CHECK-FAILED",
                    message=message,
                    severity=Severity.ERROR,
                    source=name,
                )
            ],
            checks_run=[name],
        )

    def _run_eslint(self, paths: list[str], fix: bool = False) -> CheckResult:
        """Run ESLint check."""
        eslint = self._find_executable("eslint")

        if not eslint:
            return self._tool_unavailable("eslint")

        cmd = [eslint, "--format=json"]
        if fix:
            cmd.append("--fix")

        # Add default config if project doesn't have one
        if not has_eslint_config(self.project_root):
            # Use basic recommended rules
            cmd.extend(["--no-eslintrc", "--env", "browser,node,es2022"])

        cmd.append("--")
        cmd.extend(paths)

        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=120, cwd=self.working_dir)
        except subprocess.TimeoutExpired:
            return CheckResult(
                issues=[
                    Issue(
                        file="",
                        line=0,
                        column=0,
                        code="TIMEOUT",
                        message="ESLint timed out after 120 seconds",
                        severity=Severity.ERROR,
                        source="eslint",
                    )
                ],
                checks_run=["eslint"],
            )
        except FileNotFoundError:
            return CheckResult(
                issues=[
                    Issue(
                        file="",
                        line=0,
                        column=0,
                        code="TOOL-NOT-FOUND",
                        message="eslint not found. Install with: npm install -D eslint",
                        severity=Severity.WARNING,
                        source="eslint",
                    )
                ],
                checks_run=["eslint"],
            )

        if result.returncode not in (0, 1):
            return self._check_failed("eslint", f"ESLint failed (exit {result.returncode}).", result.stderr)

        issues = []
        try:
            eslint_output = json.loads(result.stdout)
            if not isinstance(eslint_output, list):
                raise ValueError("Expected a JSON array")
            for file_result in eslint_output:
                file_path = file_result.get("filePath", "")
                messages = file_result["messages"]
                if not isinstance(messages, list):
                    raise ValueError("Expected a diagnostic array")
                for msg in messages:
                    severity_map = {
                        2: Severity.ERROR,
                        1: Severity.WARNING,
                    }
                    severity = severity_map.get(msg.get("severity", 1), Severity.WARNING)

                    issues.append(
                        Issue(
                            file=file_path,
                            line=msg.get("line", 0),
                            column=msg.get("column", 0),
                            code=msg.get("ruleId") or "eslint",
                            message=msg.get("message", ""),
                            severity=severity,
                            source="eslint",
                            suggestion=msg.get("fix", {}).get("text") if msg.get("fix") else None,
                            end_line=msg.get("endLine"),
                            end_column=msg.get("endColumn"),
                        )
                    )
        except (ValueError, TypeError, AttributeError, KeyError):
            return self._check_failed("eslint", "ESLint did not return a valid JSON report.", result.stderr)

        if result.returncode == 1 and not issues:
            return self._check_failed("eslint", "ESLint failed without reporting a diagnostic.", result.stderr)

        return CheckResult(issues=issues, checks_run=["eslint"])

    def _run_prettier(self, paths: list[str], fix: bool = False) -> CheckResult:
        """Run Prettier format check."""
        prettier = self._find_executable("prettier")

        if not prettier:
            return self._tool_unavailable("prettier")

        cmd = [prettier, "--write"] if fix else [prettier, "--check"]

        cmd.append("--")
        cmd.extend(paths)

        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=120, cwd=self.working_dir)
        except subprocess.TimeoutExpired:
            return CheckResult(
                issues=[
                    Issue(
                        file="",
                        line=0,
                        column=0,
                        code="TIMEOUT",
                        message="Prettier timed out after 120 seconds",
                        severity=Severity.ERROR,
                        source="prettier",
                    )
                ],
                checks_run=["prettier"],
            )
        except FileNotFoundError:
            return CheckResult(
                issues=[
                    Issue(
                        file="",
                        line=0,
                        column=0,
                        code="TOOL-NOT-FOUND",
                        message="prettier not found. Install with: npm install -D prettier",
                        severity=Severity.WARNING,
                        source="prettier",
                    )
                ],
                checks_run=["prettier"],
            )

        if result.returncode not in (0, 1) or (fix and result.returncode != 0):
            return self._check_failed("prettier", f"Prettier failed (exit {result.returncode}).", result.stderr)

        issues = []
        if result.returncode == 1:
            # Prettier v3 writes warnings to stderr; older versions used stdout.
            for line in (result.stdout + "\n" + result.stderr).splitlines():
                line = line.strip()
                if line.startswith("[warn] Code style"):
                    continue
                if line.startswith("[warn]"):
                    file_path = line[6:].strip()
                    issues.append(
                        Issue(
                            file=file_path,
                            line=1,
                            column=1,
                            code="FORMAT",
                            message="File would be reformatted",
                            severity=Severity.WARNING,
                            source="prettier",
                            suggestion="Run with --fix to auto-format",
                        )
                    )
                elif line and not line.startswith("Checking") and Path(line).suffix in self.ALL_EXTENSIONS:
                    # Sometimes prettier just outputs the filename
                    issues.append(
                        Issue(
                            file=line,
                            line=1,
                            column=1,
                            code="FORMAT",
                            message="File would be reformatted",
                            severity=Severity.WARNING,
                            source="prettier",
                            suggestion="Run with --fix to auto-format",
                        )
                    )

            if not issues:
                return self._check_failed(
                    "prettier", "Prettier failed without reporting unformatted files.", result.stderr
                )

        return CheckResult(issues=issues, checks_run=["prettier"])

    def _run_tsc(self, paths: list[str]) -> CheckResult:
        """Run TypeScript type checking."""
        # Only run on TypeScript files or if project has tsconfig
        has_ts_files = any(Path(p).suffix in self.TS_EXTENSIONS for p in paths if Path(p).is_file())

        if not has_ts_files and not has_typescript_config(self.project_root):
            return CheckResult(checks_run=["tsc"])

        tsc = self._find_executable("tsc")

        if not tsc:
            return self._tool_unavailable("tsc")

        # Use --noEmit to just check types without generating output
        cmd = [tsc, "--noEmit", "--pretty", "false"]

        # If project has tsconfig, use it
        if self.project_root and has_typescript_config(self.project_root):
            cmd.extend(["--project", str(self.project_root / "tsconfig.json")])
        else:
            # Basic config for checking
            cmd.extend(["--allowJs", "--checkJs", "--strict"])
            cmd.extend(paths)

        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=120, cwd=self.working_dir)
        except subprocess.TimeoutExpired:
            return CheckResult(
                issues=[
                    Issue(
                        file="",
                        line=0,
                        column=0,
                        code="TIMEOUT",
                        message="TypeScript compiler timed out after 120 seconds",
                        severity=Severity.ERROR,
                        source="tsc",
                    )
                ],
                checks_run=["tsc"],
            )
        except (OSError, UnicodeError) as exc:
            return self._check_failed("tsc", "TypeScript compiler could not run.", str(exc))

        issues = []
        # Configuration/compiler diagnostics may have no source location.
        tsc_pattern = re.compile(r"(?:(.+?)\((\d+),(\d+)\):\s+)?(error|warning)\s+(TS\d+):\s+(.+)")

        for line in (result.stdout + "\n" + result.stderr).splitlines():
            match = tsc_pattern.match(line.strip())
            if match:
                file_path, line_num, col, severity_str, code, message = match.groups()
                severity = Severity.ERROR if severity_str == "error" else Severity.WARNING

                issues.append(
                    Issue(
                        file=file_path or "",
                        line=int(line_num or 0),
                        column=int(col or 0),
                        code=code,
                        message=message,
                        severity=severity,
                        source="tsc",
                    )
                )

        parsed = CheckResult(issues=issues, checks_run=["tsc"])
        if result.returncode != 0 and parsed.success:
            return parsed.merge(
                self._check_failed(
                    "tsc", f"TypeScript compiler failed (exit {result.returncode}).", result.stderr or result.stdout
                )
            )
        return parsed

    def _run_stub_check(self, paths: list[str]) -> CheckResult:
        """Check for TODOs, stubs, and placeholder code."""
        issues = []

        for path_str in paths:
            path = Path(path_str)
            if path.is_file() and path.suffix in self.ALL_EXTENSIONS:
                issues.extend(self._check_file_for_stubs(path))
            elif path.is_dir():
                for ext in self.ALL_EXTENSIONS:
                    for ts_file in path.rglob(f"*{ext}"):
                        if self._should_exclude(ts_file):
                            continue
                        issues.extend(self._check_file_for_stubs(ts_file))

        return CheckResult(issues=issues, checks_run=["stub-check"])

    def _should_exclude(self, path: Path) -> bool:
        """Check if path matches any exclude pattern."""
        path_str = str(path)
        for pattern in self.config.exclude_patterns:
            if pattern.endswith("/**"):
                dir_pattern = pattern[:-3]
                if dir_pattern in path_str:
                    return True
            elif pattern.startswith("*."):
                if path.suffix == pattern[1:]:
                    return True
            elif pattern in path_str:
                return True
        return False

    def _check_file_for_stubs(self, file_path: Path) -> list[Issue]:
        """Check a single file for stub patterns."""
        issues = []

        try:
            # Directory discovery does not authorize its children. Recheck at the read.
            file_path = Path(validate_paths([file_path], self.workspace_root, self.working_dir)[0])
        except ValueError as exc:
            return [
                Issue(
                    file=str(file_path),
                    line=0,
                    column=0,
                    code="INVALID-PATH",
                    message=str(exc),
                    severity=Severity.ERROR,
                    source="stub-check",
                )
            ]

        try:
            content = file_path.read_text(encoding="utf-8")
            lines = content.split("\n")
        except Exception:
            return issues

        for line_num, line in enumerate(lines, 1):
            for pattern, description in self.config.stub_patterns:
                if re.search(pattern, line, re.IGNORECASE):
                    # Check for legitimate patterns
                    if self._is_legitimate_pattern(file_path, line_num, line, lines):
                        continue

                    issues.append(
                        Issue(
                            file=str(file_path),
                            line=line_num,
                            column=1,
                            code="STUB",
                            message=f"{description}: {line.strip()[:60]}",
                            severity=Severity.WARNING,
                            source="stub-check",
                            suggestion="Remove placeholder or implement functionality",
                        )
                    )

        return issues

    def _is_legitimate_pattern(self, file_path: Path, line_num: int, line: str, lines: list[str]) -> bool:
        """Check if a stub pattern is actually legitimate."""
        file_str = str(file_path).lower()

        # Test files are allowed to have mocks and stubs
        if "test" in file_str or "spec" in file_str or "__tests__" in file_str:
            return True

        # Config files often have console.log for debugging
        if file_path.name in ("jest.config.js", "webpack.config.js", "vite.config.ts"):
            return True

        # Type definition files may have 'any' legitimately
        if file_path.suffix == ".d.ts":
            return True

        # Console in scripts/tools directories
        return ("/scripts/" in file_str or "/tools/" in file_str) and "console." in line


# Convenience functions for direct use
def validate_paths(
    paths: list[str | Path],
    workspace_root: Path | None = None,
    working_dir: Path | None = None,
) -> list[str]:
    """Return canonical workspace-contained path operands safe for CLI use."""
    cwd = (working_dir or Path.cwd()).resolve()
    root = (workspace_root or cwd).resolve()
    validated = []

    for path_value in paths:
        raw_path = str(path_value)
        if raw_path.startswith("-"):
            raise ValueError(f"Path operands must not begin with '-': {raw_path}")

        path = Path(raw_path)
        resolved = (path if path.is_absolute() else cwd / path).resolve()
        if not resolved.is_relative_to(root):
            raise ValueError(f"Path is outside the workspace: {raw_path}")
        validated.append(str(resolved))

    return validated


def check_files(
    paths: list[str | Path],
    config: CheckConfig | None = None,
    fix: bool = False,
    *,
    working_dir: Path | None = None,
    workspace_root: Path | None = None,
) -> CheckResult:
    """Check TypeScript/JavaScript files for issues.

    Args:
        paths: Files or directories to check
        config: Optional config (defaults loaded from package.json)
        fix: If True, auto-fix issues where possible

    Returns:
        CheckResult with issues found
    """
    checker = TypeScriptChecker(config, working_dir=working_dir, workspace_root=workspace_root)
    return checker.check_files(paths, fix=fix)


def check_content(
    content: str,
    filename: str = "stdin.ts",
    config: CheckConfig | None = None,
    *,
    working_dir: Path | None = None,
    workspace_root: Path | None = None,
) -> CheckResult:
    """Check TypeScript/JavaScript content string.

    Args:
        content: Source code as string
        filename: Virtual filename for error reporting
        config: Optional config

    Returns:
        CheckResult with issues found
    """
    checker = TypeScriptChecker(config, working_dir=working_dir, workspace_root=workspace_root)
    return checker.check_content(content, filename)
