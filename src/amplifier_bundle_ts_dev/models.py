"""Data models for TypeScript/JavaScript code checking."""

from dataclasses import dataclass
from dataclasses import field
from enum import Enum
from typing import Any


class Severity(Enum):
    """Issue severity levels."""

    ERROR = "error"
    WARNING = "warning"
    INFO = "info"


@dataclass
class Issue:
    """A single code quality issue."""

    file: str
    line: int
    column: int
    code: str
    message: str
    severity: Severity
    source: str  # eslint, prettier, tsc, stub-check
    suggestion: str | None = None
    end_line: int | None = None
    end_column: int | None = None

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for serialization."""
        return {
            "file": self.file,
            "line": self.line,
            "column": self.column,
            "code": self.code,
            "message": self.message,
            "severity": self.severity.value,
            "source": self.source,
            "suggestion": self.suggestion,
            "end_line": self.end_line,
            "end_column": self.end_column,
        }


@dataclass
class CheckResult:
    """Result of running code checks."""

    issues: list[Issue] = field(default_factory=list)
    files_checked: int = 0
    checks_run: list[str] = field(default_factory=list)

    @property
    def success(self) -> bool:
        """True if no errors (warnings are OK)."""
        return not any(i.severity == Severity.ERROR for i in self.issues)

    @property
    def clean(self) -> bool:
        """True if no issues at all."""
        return len(self.issues) == 0

    def merge(self, other: "CheckResult") -> "CheckResult":
        """Merge another result into this one."""
        return CheckResult(
            issues=self.issues + other.issues,
            files_checked=max(self.files_checked, other.files_checked),
            checks_run=list(set(self.checks_run + other.checks_run)),
        )

    def to_tool_output(self) -> dict[str, Any]:
        """Format for tool output."""
        # Group issues by severity
        errors = [i for i in self.issues if i.severity == Severity.ERROR]
        warnings = [i for i in self.issues if i.severity == Severity.WARNING]
        infos = [i for i in self.issues if i.severity == Severity.INFO]

        summary_parts = []
        if errors:
            summary_parts.append(f"{len(errors)} error(s)")
        if warnings:
            summary_parts.append(f"{len(warnings)} warning(s)")
        if infos:
            summary_parts.append(f"{len(infos)} info(s)")

        if not summary_parts:
            summary = f"All checks passed. {self.files_checked} file(s) checked."
        else:
            summary = f"Found {', '.join(summary_parts)} in {self.files_checked} file(s)."

        return {
            "success": self.success,
            "clean": self.clean,
            "summary": summary,
            "files_checked": self.files_checked,
            "checks_run": self.checks_run,
            "issues": [i.to_dict() for i in self.issues],
            "error_count": len(errors),
            "warning_count": len(warnings),
            "info_count": len(infos),
        }

    def to_hook_output(self) -> dict[str, Any]:
        """Format for hook injection."""
        issues_text = "\n".join(f"  {i.file}:{i.line}:{i.column}: [{i.code}] {i.message}" for i in self.issues)
        return {
            "summary": f"Found {len(self.issues)} issue(s)",
            "issues_text": issues_text,
            "has_errors": not self.success,
        }


@dataclass
class CheckConfig:
    """Configuration for the checker."""

    enable_eslint: bool = True
    enable_prettier: bool = True
    enable_tsc: bool = True
    enable_stub_check: bool = True
    allow_external_tools: bool = False
    enable_structure_check: bool = False
    enable_complexity_check: bool = False
    max_file_lines: int = 500
    max_function_lines: int = 100
    max_complexity: int = 20
    max_structure_bytes: int = 1_048_576
    structure_exclude_patterns: list[str] = field(
        default_factory=lambda: [
            "node_modules/**",
            "dist/**",
            "build/**",
            ".next/**",
            "coverage/**",
            "generated/**",
            "vendor/**",
            "*.min.js",
            "*.min.mjs",
            "*.d.ts",
            "*.bundle.js",
        ]
    )

    # Paths to exclude
    exclude_patterns: list[str] = field(
        default_factory=lambda: [
            "node_modules/**",
            "dist/**",
            "build/**",
            ".next/**",
            "coverage/**",
            "*.min.js",
        ]
    )

    # Stub patterns to detect (pattern, description)
    stub_patterns: list[tuple[str, str]] = field(
        default_factory=lambda: [
            (r"//\s*TODO:", "TODO comment"),
            (r"//\s*FIXME:", "FIXME comment"),
            (r"//\s*HACK:", "HACK comment"),
            (r"//\s*XXX:", "XXX comment"),
            (
                r'throw\s+new\s+Error\s*\(\s*["\']not\s+implemented',
                "Not implemented error",
            ),
            (r'throw\s+new\s+Error\s*\(\s*["\']TODO', "TODO error"),
            (r"console\.(log|debug|info)\s*\(", "Console statement (debugging)"),
            (r":\s*any\s*[;,\)\}=]", "Explicit 'any' type"),
            (r"as\s+any\s*[;,\)\}]", "Type assertion to 'any'"),
        ]
    )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "CheckConfig":
        """Create config from dictionary, using defaults for missing values."""
        return cls(
            enable_eslint=data.get("enable_eslint", True),
            enable_prettier=data.get("enable_prettier", True),
            enable_tsc=data.get("enable_tsc", True),
            enable_stub_check=data.get("enable_stub_check", True),
            allow_external_tools=data.get("allow_external_tools", False),
            enable_structure_check=data.get("enable_structure_check", False),
            enable_complexity_check=data.get("enable_complexity_check", False),
            max_file_lines=cls._positive_int(data, "max_file_lines", 500),
            max_function_lines=cls._positive_int(data, "max_function_lines", 100),
            max_complexity=cls._positive_int(data, "max_complexity", 20),
            max_structure_bytes=cls._positive_int(data, "max_structure_bytes", 1_048_576),
            structure_exclude_patterns=cls._patterns(data),
            exclude_patterns=data.get("exclude_patterns", cls().exclude_patterns),
        )

    @staticmethod
    def _positive_int(data: dict[str, Any], key: str, default: int) -> int:
        value = data.get(key)
        return value if type(value) is int and value > 0 else default

    @classmethod
    def _patterns(cls, data: dict[str, Any]) -> list[str]:
        value = data.get("structure_exclude_patterns")
        return (
            value
            if isinstance(value, list) and all(isinstance(p, str) for p in value)
            else cls().structure_exclude_patterns
        )
