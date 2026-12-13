"""Amplifier tool module for TypeScript/JavaScript code quality checks.

This module provides the `ts_check` tool that agents can use to
check TypeScript/JavaScript code for formatting, linting, type errors, and stubs.
"""

from pathlib import Path
from typing import Any

from amplifier_core import ToolResult

from amplifier_bundle_ts_dev import check_content
from amplifier_bundle_ts_dev import check_files
from amplifier_bundle_ts_dev.checker import validate_paths
from amplifier_bundle_ts_dev.config import find_project_root
from amplifier_bundle_ts_dev.config import load_config


class TsCheckTool:
    """Tool for checking TypeScript/JavaScript code quality."""

    def __init__(self, config: dict[str, Any] | None = None, *, working_dir: Path | None = None):
        self.module_config = config or {}
        self.working_dir = (working_dir or Path.cwd()).resolve()
        self.workspace_root = Path(self.module_config.get("workspace_root", self.working_dir))
        if not self.workspace_root.is_absolute():
            raise ValueError("Host workspace_root must be absolute")
        self.workspace_root = self.workspace_root.resolve()
        validate_paths([self.working_dir], self.workspace_root, self.working_dir)

    @property
    def name(self) -> str:
        return "ts_check"

    @property
    def description(self) -> str:
        return """Check TypeScript/JavaScript code for quality issues.

Runs ESLint (linting), Prettier (formatting), tsc (type checking), and stub detection
on TypeScript/JavaScript files or code content.

Input options:
- paths: List of file paths or directories to check
- content: TypeScript/JavaScript code as a string to check
- fix: If true, auto-fix issues where possible (only works with paths)

Examples:
- Check a file: {"paths": ["src/main.ts"]}
- Check a directory: {"paths": ["src/"]}
- Check multiple paths: {"paths": ["src/", "tests/test_main.ts"]}
- Check code string: {"content": "const x: any = 1;"}
- Auto-fix issues: {"paths": ["src/"], "fix": true}

Returns:
- success: True if no errors (warnings are OK)
- clean: True if no issues at all
- summary: Human-readable summary
- issues: List of issues with file, line, code, message, severity"""

    @property
    def input_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "List of file paths or directories to check",
                },
                "content": {
                    "type": "string",
                    "description": "TypeScript/JavaScript code as a string to check (alternative to paths)",
                },
                "fix": {
                    "type": "boolean",
                    "description": "Auto-fix issues where possible",
                    "default": False,
                },
                "checks": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": ["eslint", "prettier", "tsc", "stubs", "structure", "complexity"],
                    },
                    "description": "Specific checks to run (default: all)",
                },
            },
        }

    async def execute(self, input_data: dict[str, Any]) -> ToolResult:
        """Execute the TypeScript/JavaScript check tool.

        Args:
            input_data: Tool input with paths, content, fix, and/or checks

        Returns:
            ToolResult with check output
        """
        paths = input_data.get("paths")
        content = input_data.get("content")
        fix = input_data.get("fix", False)
        checks = input_data.get("checks")

        project_root = find_project_root(self.working_dir)
        if project_root is None or not project_root.is_relative_to(self.workspace_root):
            project_root = self.working_dir
        config = load_config(project_root=project_root, overrides=self.module_config.get("check_options"))
        config.allow_external_tools = self.module_config.get("allow_external_tools") is True
        if checks:
            config.enable_eslint = "eslint" in checks
            config.enable_prettier = "prettier" in checks
            config.enable_tsc = "tsc" in checks
            config.enable_stub_check = "stubs" in checks
            config.enable_structure_check = "structure" in checks
            config.enable_complexity_check = "complexity" in checks

        # Run checks
        if content:
            result = check_content(
                content,
                config=config,
                working_dir=self.working_dir,
                workspace_root=self.workspace_root,
            )
        elif paths:
            try:
                validated_paths: list[str | Path] = [
                    Path(path) for path in validate_paths(paths, self.workspace_root, self.working_dir)
                ]
            except ValueError as exc:
                return ToolResult(success=False, output={"error": str(exc), "code": "INVALID-PATH"})
            result = check_files(
                validated_paths,
                config=config,
                fix=fix,
                working_dir=self.working_dir,
                workspace_root=self.workspace_root,
            )
        else:
            # Default to current directory
            result = check_files(
                ["."],
                config=config,
                fix=fix,
                working_dir=self.working_dir,
                workspace_root=self.workspace_root,
            )

        return ToolResult(success=result.success, output=result.to_tool_output())


async def mount(coordinator: Any, config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Mount the ts_check tool into the coordinator.

    Args:
        coordinator: The Amplifier coordinator instance
        config: Optional module configuration

    Returns:
        Module metadata
    """
    working_dir = coordinator.get_capability("session.working_dir")
    tool = TsCheckTool(config, working_dir=Path(working_dir) if working_dir else None)

    # Register the tool
    await coordinator.mount("tools", tool, name=tool.name)

    return {
        "name": "tool-ts-check",
        "version": "0.2.0",
        "provides": ["ts_check"],
    }
