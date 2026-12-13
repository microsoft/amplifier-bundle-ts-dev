"""Amplifier hook module for automatic TypeScript/JavaScript code checking.

This hook triggers on file write/edit events and runs TS/JS quality
checks, injecting feedback into the agent's context when issues are found.
"""

import fnmatch
import hashlib
from pathlib import Path
from typing import Any
from weakref import WeakKeyDictionary

from amplifier_core import HookResult

from amplifier_bundle_ts_dev import CheckConfig
from amplifier_bundle_ts_dev import check_files
from amplifier_bundle_ts_dev.checker import validate_paths
from amplifier_bundle_ts_dev.config import find_project_root
from amplifier_bundle_ts_dev.config import load_config


class FileCheckState:
    """Most recent diagnostic fingerprint, not a growing edit history."""

    def __init__(self):
        self.fingerprint: str | None = None


class TsCheckHooks:
    """Hook handlers for automatic TypeScript/JavaScript quality checking."""

    # File extensions to check
    TS_EXTENSIONS = {".ts", ".tsx", ".mts", ".cts"}
    JS_EXTENSIONS = {".js", ".jsx", ".mjs", ".cjs"}
    ALL_EXTENSIONS = TS_EXTENSIONS | JS_EXTENSIONS

    def __init__(self, config: dict[str, Any] | None = None, *, working_dir: Path | None = None):
        """Initialize hooks with configuration.

        Args:
            config: Hook configuration dict with:
                - enabled: bool (default: True)
                - file_patterns: list[str] (default: ["*.ts", "*.tsx", "*.js", "*.jsx"])
                - report_level: str (default: "warning") - minimum level to report
                - auto_inject: bool (default: True) - inject issues into context
                - checks: list[str] (default: ["stubs"]) - which checks to run
        """
        config = config or {}
        self.working_dir = (working_dir or Path.cwd()).resolve()
        self.workspace_root = Path(config.get("workspace_root", self.working_dir))
        if not self.workspace_root.is_absolute():
            raise ValueError("Host workspace_root must be absolute")
        self.workspace_root = self.workspace_root.resolve()
        validate_paths([self.working_dir], self.workspace_root, self.working_dir)
        self.enabled = config.get("enabled", True)
        self.file_patterns = config.get(
            "file_patterns", ["*.ts", "*.tsx", "*.js", "*.jsx", "*.mts", "*.mjs", "*.cts", "*.cjs"]
        )
        self.report_level = config.get("report_level", "warning")
        self.auto_inject = config.get("auto_inject", True)
        self.checks = config.get("checks", ["stubs"])
        self.show_clean = config.get("show_clean", True)

        project_root = find_project_root(self.working_dir)
        if project_root is None or not project_root.is_relative_to(self.workspace_root):
            project_root = self.working_dir
        overrides = dict(config.get("check_options", {}))
        for key in (
            "max_file_lines",
            "max_function_lines",
            "max_complexity",
            "max_structure_bytes",
            "structure_exclude_patterns",
        ):
            if key in config:
                overrides[key] = config[key]
        overrides.update(
            enable_eslint="eslint" in self.checks,
            enable_prettier="prettier" in self.checks,
            enable_tsc="tsc" in self.checks,
            enable_stub_check="stubs" in self.checks,
            enable_structure_check="structure" in self.checks,
            enable_complexity_check="complexity" in self.checks,
            allow_external_tools=config.get("allow_external_tools") is True,
        )
        self.check_config = load_config(project_root, overrides=overrides)
        self._file_states: dict[str, FileCheckState] = {}
        # Dispatcher-owned identities expire even when cancellation skips tool:post.
        self.patch_writes: WeakKeyDictionary = WeakKeyDictionary()
        self.coordinator: Any = None

    def _active_patch(self):
        dispatch = self.coordinator.get_capability("tools.dispatch") if self.coordinator else None
        observe = getattr(dispatch, "current_call", None)
        call = observe(self.coordinator) if callable(observe) else None
        return call if call is not None and call.name == "apply_patch" else None

    async def observe_patch(self, event: str, data: dict[str, Any]) -> HookResult:
        """Record committed destinations, not proposed patch text or deleted paths."""
        path = data.get("written_path")
        if self.enabled and isinstance(path, str) and Path(path).is_absolute() and self._matches_patterns(path):
            call = self._active_patch()
            if call is not None:
                self.patch_writes.setdefault(call.identity, {})[path] = None
        return HookResult(action="continue")

    def _get_file_state(self, path: str) -> FileCheckState:
        if path not in self._file_states:
            if len(self._file_states) >= 256:
                self._file_states.pop(next(iter(self._file_states)))
            self._file_states[path] = FileCheckState()
        return self._file_states[path]

    def _matches_patterns(self, file_path: str) -> bool:
        """Check if file path matches any configured pattern."""
        path = Path(file_path)

        # Check extension directly
        if path.suffix in self.ALL_EXTENSIONS:
            return True

        # Check patterns
        for pattern in self.file_patterns:
            if fnmatch.fnmatch(path.name, pattern):
                return True
            if fnmatch.fnmatch(str(path), pattern):
                return True
        return False

    def _filter_by_level(self, issues: list) -> list:
        """Filter issues by configured report level."""
        level_order = {"error": 0, "warning": 1, "info": 2}
        min_level = level_order.get(self.report_level, 1)

        return [i for i in issues if level_order.get(i.severity.value, 0) <= min_level]

    async def handle_tool_post(self, event: str, data: dict[str, Any]) -> HookResult:
        """Handle post-tool-use events to check TypeScript/JavaScript files.

        Triggers on: write_file, edit_file, Write, Edit, MultiEdit

        Args:
            event: Event name (e.g., "tool:post")
            data: Event data with tool_name, tool_input, result (or legacy tool_result)

        Returns:
            HookResult with action and optional context injection
        """
        if not self.enabled:
            return HookResult(action="continue")

        # Check if this is a file write/edit operation
        tool_name = data.get("tool_name", "")
        write_tools = ["write_file", "edit_file", "Write", "Edit", "MultiEdit"]

        if tool_name == "apply_patch":
            call = self._active_patch()
            if call is None or call.call_id != data.get("tool_call_id"):
                return HookResult(action="continue")
            paths = [p for p in self.patch_writes.pop(call.identity, {}) if Path(p).is_file()]
            return self._check_paths(paths) if paths else HookResult(action="continue")

        if tool_name not in write_tools:
            return HookResult(action="continue")

        tool_result = data.get("result", data.get("tool_result"))
        succeeded = (
            tool_result.get("success") if isinstance(tool_result, dict) else getattr(tool_result, "success", None)
        )
        if succeeded is False:
            return HookResult(action="continue")

        tool_output = (
            tool_result.get("output") if isinstance(tool_result, dict) else getattr(tool_result, "output", None)
        )
        resolved_path = tool_output.get("file_path") if isinstance(tool_output, dict) else None
        # Successful filesystem receipts already resolve mentions and working directories.
        # Legacy events without that receipt retain their input-path behavior.
        if succeeded is True and isinstance(resolved_path, str) and resolved_path:
            file_path = resolved_path
        else:
            tool_input = data.get("tool_input", {})
            file_path = tool_input.get("file_path", tool_input.get("path", ""))

        if not file_path:
            return HookResult(action="continue")

        # Check if this is a TypeScript/JavaScript file
        if not self._matches_patterns(file_path):
            return HookResult(action="continue")

        return self._check_paths([file_path])

    def _check_paths(self, paths: list[str]) -> HookResult:
        try:
            paths = validate_paths(paths, self.workspace_root, self.working_dir)
        except ValueError as exc:
            return HookResult(action="continue", user_message=str(exc), user_message_level="error")
        paths = [p for p in paths if Path(p).is_file()]
        if not paths:
            return HookResult(action="continue")
        result = check_files(
            paths,
            config=self.check_config,
            working_dir=self.working_dir,
            workspace_root=self.workspace_root,
        )

        # Filter by report level
        result.issues = self._filter_by_level(result.issues)
        for issue in result.issues:
            if issue.file:
                issue.file = str((self.working_dir / issue.file).resolve())
        unbound = [i for i in result.issues if i.file not in paths]

        # Track each path independently, so multi-file patches deduplicate too.
        changed = []
        for path in paths:
            issues = [i for i in result.issues if i.file == path] + unbound
            fingerprint = hashlib.sha256(
                repr(
                    sorted(
                        (
                            i.line,
                            i.column,
                            i.code,
                            i.message,
                            i.severity.value,
                            i.source,
                            i.end_line or 0,
                            i.end_column or 0,
                        )
                        for i in issues
                    )
                ).encode()
            ).hexdigest()
            state = self._get_file_state(path)
            if state.fingerprint != fingerprint:
                changed.extend(issues)
            state.fingerprint = fingerprint

        if result.clean:
            return HookResult(
                action="continue",
                user_message=f"TS/JS check: {len(paths)} file(s) clean" if self.show_clean else None,
            )
        if not changed:
            return HookResult(action="continue")
        # Findings from external tools may use package-relative paths.
        result.issues = list({(i.file, i.line, i.column, i.code, i.message): i for i in changed}.values())

        if self.auto_inject:
            # Inject issues into agent context
            visible = "\n".join(f"  {i.file}:{i.line}:{i.column}: [{i.code}] {i.message}" for i in result.issues[:10])
            if len(result.issues) > 10:
                visible += f"\n  ... and {len(result.issues) - 10} more issue(s)"
            context_text = (
                '<system-reminder source="hooks-ts-check">\n'
                f"TS/JS check found issues:\n{visible}\n"
                "Complexity/size warnings are review prompts; preserve cohesive design rather than chasing scores.\n"
                "</system-reminder>"
            )

            return HookResult(
                action="inject_context",
                context_injection=context_text,
                context_injection_role="user",
                ephemeral=True,
                append_to_last_tool_result=True,
                user_message=f"Found {len(result.issues)} issue(s) in {len(paths)} TS/JS file(s)",
                user_message_level="warning" if result.success else "error",
            )
        else:
            # Just report to user without context injection
            return HookResult(
                action="continue",
                user_message=f"Found {len(result.issues)} issue(s)",
                user_message_level="warning" if result.success else "error",
            )


async def mount(coordinator: Any, config: dict[str, Any] | None = None) -> dict[str, Any]:
    """Mount the TypeScript/JavaScript check hooks into the coordinator.

    Args:
        coordinator: The Amplifier coordinator instance
        config: Module configuration for the hooks

    Returns:
        Module metadata
    """
    working_dir = coordinator.get_capability("session.working_dir")
    hooks = TsCheckHooks(config, working_dir=Path(working_dir) if working_dir else None)

    hooks.coordinator = coordinator
    coordinator.hooks.register("apply-patch:applied", hooks.observe_patch, priority=15, name="ts-check")
    # Register the post-tool hook
    coordinator.hooks.register(
        "tool:post",
        hooks.handle_tool_post,
        priority=15,  # Run after most other hooks but before logging
    )

    return {
        "name": "hooks-ts-check",
        "version": "0.2.0",
        "provides": ["ts_check_hook"],
        "config": {
            "enabled": hooks.enabled,
            "file_patterns": hooks.file_patterns,
            "report_level": hooks.report_level,
            "auto_inject": hooks.auto_inject,
            "checks": hooks.checks,
            "show_clean": hooks.show_clean,
        },
    }
