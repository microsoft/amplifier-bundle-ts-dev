"""Fast feedback is bounded, advisory, quiet, and independent of Node."""

import asyncio
import importlib.util
import json
import statistics
import sys
import time
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from amplifier_bundle_ts_dev import CheckConfig
from amplifier_bundle_ts_dev import check_files
from amplifier_bundle_ts_dev.checker import TypeScriptChecker
from amplifier_bundle_ts_dev.config import load_config
from amplifier_bundle_ts_dev.models import CheckResult
from amplifier_bundle_ts_dev.models import Issue
from amplifier_bundle_ts_dev.models import Severity
from amplifier_bundle_ts_dev.structure import analyze_file

ROOT = Path(__file__).parents[1]


def fast_config(**kwargs):
    return CheckConfig(
        enable_eslint=False,
        enable_prettier=False,
        enable_tsc=False,
        enable_stub_check=False,
        enable_structure_check=True,
        enable_complexity_check=True,
        **kwargs,
    )


def analyze(tmp_path, text, **kwargs):
    path = tmp_path / "source.ts"
    path.write_text(text)
    return analyze_file(path, fast_config(**kwargs))


@pytest.mark.parametrize("lines,expected", [(0, False), (500, False), (501, True)])
@pytest.mark.parametrize("trailing", [False, True])
def test_physical_lines(tmp_path, lines, expected, trailing):
    text = "\n".join("const x = 1;" for _ in range(lines))
    if lines and trailing:
        text += "\n"
    issues = analyze(tmp_path, text)
    assert bool(issues) is expected
    if expected:
        assert issues[0].code == "FILE-TOO-LONG"
        assert "501 physical lines" in issues[0].message
        assert issues[0].severity == Severity.WARNING and issues[0].source == "structure"


@pytest.mark.parametrize(
    "header",
    [
        "function work(x: number) {",
        "async function work(x) {",
        "const work = function(x) {",
        "const work = (x: number) => {",
        "const work = x => {",
        "class Worker { work(x): number {",
        "const obj = { work(x) {",
        "function* work(x) {",
        "function work<T>(x: T) {",
        "function work(): { value: number } {",
        "function work(): Promise<{value: number}> {",
    ],
)
def test_function_method_and_arrow_spans(tmp_path, header):
    suffix = "}}" if "class Worker" in header or "const obj" in header else "}"
    issues = analyze(tmp_path, header + "\n" + "  value();\n" * 100 + suffix)
    assert len(issues) == 1
    assert issues[0].code == "FUNC-TOO-LONG"
    assert "102 lines" in issues[0].message
    assert issues[0].line == 1 and issues[0].end_line == 102


def test_function_exact_threshold_and_expression_arrow(tmp_path):
    assert not analyze(tmp_path, "function work() {\n" + "value();\n" * 98 + "}")
    issues = analyze(tmp_path, "const work = x => (\n" + " x +\n" * 101 + " x\n);")
    assert [i.code for i in issues] == ["FUNC-TOO-LONG"]


def test_complexity_decisions(tmp_path):
    text = """function work(value) {
      if (value) {} else if (other) {}
      for (let i = 0; i < 4; i++) {}
      while (value) {}
      do {} while (value);
      switch (value) { case 1: break; case 2: break; default: break; }
      try {} catch (error) {}
      return value && other || third ?? (flag ? a : b);
    }"""
    issues = analyze(tmp_path, text, max_complexity=12)
    assert len(issues) == 1
    assert issues[0].code == "COMPLEXITY"
    assert issues[0].source == "complexity"
    assert "complexity is 13" in issues[0].message
    assert CheckResult(issues=issues).success


def test_nested_functions_scored_separately_and_threshold_is_strict(tmp_path):
    text = "function outer() { if (a) {} function inner() { if (a) {} if (b) {} } }"
    issues = analyze(tmp_path, text, max_complexity=2)
    assert len(issues) == 1 and "complexity is 3" in issues[0].message


@pytest.mark.parametrize(
    "literal",
    [
        "'if for while case catch && || ?? ? { }'",
        '"if \\" } { case catch && || ?? ?"',
        "`if for ${value} while catch { && || ? }`",
        "`outer ${`nested ${value} } if && ?`} catch {`",
        "`don't count if ? {`",
        "`outer ${/[}`]/.test(value)} if { catch && ?`",
        "/if|for|while|case|catch|[{}?]|\\/[a-z]/g",
        "/[\\]{}]|if|&&|\\?\\?/g",
    ],
)
def test_literals_cannot_create_decisions_or_break_braces(tmp_path, literal):
    text = f"function work(value) {{ const ignored = {literal}; return value; }}"
    assert not analyze(tmp_path, text, max_complexity=1, max_function_lines=1)


def test_comments_regex_after_control_division_and_optional_syntax(tmp_path):
    text = r"""function work(value?: number) {
      // if while for { } ?? && ?
      /* } { case catch if */
      const ratio = value / 2 / 3;
      const escaped = 'single \' if {';
      const obj: { optional?: number } = {};
      value?.run();
      if (value) /if|while|[{}?]|&&/.test(value);
      return obj?.optional;
    }"""
    assert not analyze(tmp_path, text, max_complexity=2)


def test_control_blocks_and_keywords_as_properties_are_not_functions(tmp_path):
    text = "if (x) {\n" + "work();\n" * 110 + "}\n"
    text += "function work() { obj.if(); obj?.while(); obj.catch(); }\n"
    assert not analyze(tmp_path, text, max_complexity=1)


def test_expression_arrow_stops_at_automatic_semicolon_boundary(tmp_path):
    text = "const work = value => value\n" + "doSomething()\n" * 110
    assert not analyze(tmp_path, text)
    assert not analyze(tmp_path, "const work = value => value +\n value;\n", max_function_lines=2)


def test_long_arrow_chain_does_not_repeatedly_scan_the_tail(tmp_path):
    text = "const work = " + "x => " * 2000 + "x;"
    assert not analyze(tmp_path, text)


@pytest.mark.parametrize(
    "name",
    [
        "source.min.js",
        "source.min.mjs",
        "types.d.ts",
        "app.bundle.js",
        "dist/app.ts",
        "a/dist/app.js",
        "node_modules/p/a.ts",
        "build/a.ts",
        ".next/a.js",
        "coverage/a.ts",
        "src/generated/a.ts",
        "src/vendor/a.js",
    ],
)
def test_default_exclusions(tmp_path, name):
    path = tmp_path / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x\n" * 501)
    assert analyze_file(path, fast_config()) == []
    assert not check_files([path], fast_config(), working_dir=tmp_path).issues


@pytest.mark.parametrize("extension", [".ts", ".tsx", ".js", ".jsx", ".mts", ".mjs", ".cts", ".cjs"])
def test_all_supported_extensions(tmp_path, extension):
    path = tmp_path / f"source{extension}"
    path.write_text("x\n" * 501)
    assert analyze_file(path, fast_config())[0].code == "FILE-TOO-LONG"


@pytest.mark.parametrize("raw,reason", [(b"x" * 1_048_577, "read cap"), (b"\0x", "binary"), (b"\xff", "decode")])
def test_skipped_input_is_never_clean(tmp_path, raw, reason):
    path = tmp_path / "source.ts"
    path.write_bytes(raw)
    result = check_files([path], fast_config(), working_dir=tmp_path)
    assert result.success and not result.clean
    assert result.issues[0].code == "STRUCTURE-SKIPPED"
    assert reason in result.issues[0].message


def test_read_is_single_and_bounded_and_missing_is_advisory(tmp_path, monkeypatch):
    (tmp_path / "source.ts").write_text("source")
    stream = Mock()
    stream.__enter__ = Mock(return_value=stream)
    stream.__exit__ = Mock(return_value=False)
    stream.read.return_value = b"x" * 65
    opened = Mock(return_value=stream)
    monkeypatch.setattr(Path, "open", opened)
    result = analyze_file(tmp_path / "source.ts", fast_config(max_structure_bytes=64))
    opened.assert_called_once_with("rb")
    stream.read.assert_called_once_with(65)
    assert result[0].code == "STRUCTURE-SKIPPED"
    opened.side_effect = PermissionError("denied")
    assert "denied" in analyze_file(tmp_path / "source.ts", fast_config())[0].message


def test_custom_exclusions_and_read_cap(tmp_path):
    path = tmp_path / "custom.ts"
    path.write_text("x" * 20)
    assert analyze_file(path, fast_config(max_structure_bytes=19))[0].code == "STRUCTURE-SKIPPED"
    assert not analyze_file(path, fast_config(max_structure_bytes=20))
    assert not analyze_file(path, fast_config(max_structure_bytes=1, structure_exclude_patterns=["", "custom.ts"]))


def test_nonregular_files_are_skipped_without_opening(tmp_path, monkeypatch):
    import os

    path = tmp_path / "pipe.ts"
    os.mkfifo(path)
    opened = Mock(side_effect=AssertionError("pipe must not be opened"))
    monkeypatch.setattr(Path, "open", opened)
    assert "not a regular file" in analyze_file(path, fast_config())[0].message
    opened.assert_not_called()


def test_incomplete_edit_is_advisory(tmp_path):
    assert analyze(tmp_path, "function incomplete() {")[0].code == "STRUCTURE-SKIPPED"


def test_project_overrides_and_trusted_host_precedence(tmp_path):
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "amplifier-ts-dev": {"max_file_lines": 40},
                "amplifier": {
                    "ts-check": {
                        "max_file_lines": 2,
                        "max_function_lines": 3,
                        "max_complexity": 1,
                        "max_structure_bytes": 4096,
                        "structure_exclude_patterns": ["skip.ts"],
                        "enable_structure_check": True,
                        "enable_complexity_check": True,
                        "enable_eslint": False,
                        "enable_prettier": False,
                        "enable_tsc": False,
                        "allow_external_tools": True,
                    }
                },
            }
        )
    )
    config = load_config(tmp_path)
    assert config.max_file_lines == 2 and config.max_function_lines == 3
    assert config.max_complexity == 1 and config.max_structure_bytes == 4096
    assert config.allow_external_tools is False
    path = tmp_path / "source.ts"
    path.write_text("function work(x) {\n if (x) {}\n return x;\n}\n")
    result = TypeScriptChecker(working_dir=tmp_path).check_files([path])
    assert {i.code for i in result.issues} == {"FILE-TOO-LONG", "FUNC-TOO-LONG", "COMPLEXITY"}
    host = load_config(tmp_path, overrides={"max_file_lines": 9, "allow_external_tools": True})
    assert host.max_file_lines == 9 and host.allow_external_tools is True


@pytest.mark.parametrize("invalid", [None, [], "oops", {"amplifier": []}, {"amplifier": {"ts-check": []}}])
def test_malformed_project_config_is_safe(tmp_path, invalid):
    (tmp_path / "package.json").write_text(json.dumps(invalid))
    assert load_config(tmp_path).max_file_lines == 500


@pytest.mark.parametrize("invalid", [-1, 0, "bad", True, None])
def test_invalid_project_thresholds_retain_defaults(invalid):
    assert CheckConfig.from_dict({"max_file_lines": invalid}).max_file_lines == 500


@pytest.mark.parametrize("eslint_report", [True, False])
def test_eslint_complexity_is_preserved_without_duplicate(tmp_path, monkeypatch, eslint_report):
    path = tmp_path / "source.ts"
    path.write_text("function work() { if (x) {} if (y) {} }")
    config = fast_config(max_complexity=1)
    config.allow_external_tools = True
    config.enable_eslint = True
    checker = TypeScriptChecker(config, working_dir=tmp_path)
    diagnostics = (
        [Issue("source.ts", 1, 1, "complexity", "ESLint score", Severity.WARNING, "eslint")] if eslint_report else []
    )
    monkeypatch.setattr(checker, "_run_eslint", Mock(return_value=CheckResult(issues=diagnostics)))
    result = checker.check_files([path])
    assert len(result.issues) == 1
    assert result.issues[0].code == ("complexity" if eslint_report else "COMPLEXITY")


def test_no_external_execution_even_when_tools_present(tmp_path, monkeypatch):
    path = tmp_path / "source.ts"
    path.write_text("x\n" * 501)
    run = Mock(side_effect=AssertionError("Node must not run"))
    monkeypatch.setattr("amplifier_bundle_ts_dev.checker.subprocess.run", run)
    result = check_files([path], fast_config(), working_dir=tmp_path)
    assert result.issues[0].code == "FILE-TOO-LONG"
    run.assert_not_called()


def test_recursive_scan_revalidates_symlinks(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside.ts"
    outside.write_text("x\n" * 501)
    (workspace / "linked.ts").symlink_to(outside)
    result = check_files([workspace], fast_config(), working_dir=workspace)
    assert [i.code for i in result.issues] == ["INVALID-PATH"]


@pytest.fixture
def hook_module(monkeypatch):
    monkeypatch.setitem(sys.modules, "amplifier_core", SimpleNamespace(HookResult=SimpleNamespace))
    spec = importlib.util.spec_from_file_location(
        "structure_hooks",
        ROOT / "modules/hooks-ts-check/amplifier_module_hooks_ts_check/__init__.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def write_event(path):
    return {"tool_name": "write_file", "result": {"success": True, "output": {"file_path": str(path)}}}


def test_fingerprints_reshow_changed_scores_and_reset_after_clean(hook_module, tmp_path):
    hook = hook_module.TsCheckHooks(
        {"checks": ["structure", "complexity"], "show_clean": False},
        working_dir=tmp_path,
    )
    path = tmp_path / "source.ts"

    def edit(lines):
        path.write_text("x\n" * lines)
        return asyncio.run(hook.handle_tool_post("tool:post", write_event(path)))

    first = edit(501)
    assert first.action == "inject_context"
    assert first.context_injection.startswith('<system-reminder source="hooks-ts-check">')
    assert "preserve cohesive design" in first.context_injection
    assert first.context_injection.endswith("</system-reminder>")
    assert edit(501).action == "continue"
    assert edit(502).action == "inject_context"  # Same count; new score.
    assert not getattr(edit(5), "user_message", None)
    assert edit(501).action == "inject_context"
    for i in range(300):
        hook._get_file_state(str(tmp_path / f"{i}.ts"))
    assert len(hook._file_states) == 256


def test_complexity_fingerprint_and_multi_file_dedup(hook_module, tmp_path):
    hook = hook_module.TsCheckHooks(
        {"checks": ["complexity"], "max_complexity": 1, "show_clean": False},
        working_dir=tmp_path,
    )
    paths = [tmp_path / f"source{i}.ts" for i in range(2)]
    for path in paths:
        path.write_text("function work() { if (x) {} }")
    first = hook._check_paths([str(p) for p in paths])
    assert first.action == "inject_context"
    assert hook._check_paths([str(p) for p in paths]).action == "continue"
    paths[0].write_text("function work() { if (x) {} if (y) {} }")
    changed = hook._check_paths([str(p) for p in paths])
    assert changed.action == "inject_context"
    assert "complexity is 3" in changed.context_injection
    assert "complexity is 2" not in changed.context_injection


@pytest.mark.parametrize("show_clean", [True, False])
def test_clean_behavior_and_project_thresholds(hook_module, tmp_path, show_clean):
    (tmp_path / "package.json").write_text('{"amplifier":{"ts-check":{"max_file_lines":2}}}')
    hook = hook_module.TsCheckHooks(
        {"checks": ["structure"], "show_clean": show_clean},
        working_dir=tmp_path,
    )
    assert hook.check_config.max_file_lines == 2
    path = tmp_path / "source.ts"
    path.write_text("x\n")
    result = asyncio.run(hook.handle_tool_post("tool:post", write_event(path)))
    assert bool(getattr(result, "user_message", None)) is show_clean


def test_behavior_and_wheel_versions_align():
    for relative in ["pyproject.toml", "modules/hooks-ts-check/pyproject.toml", "modules/tool-ts-check/pyproject.toml"]:
        metadata = tomllib.loads((ROOT / relative).read_text())
        assert metadata["project"]["version"] == "0.2.0"
        for dependency in metadata["project"]["dependencies"]:
            assert dependency.endswith("@v0.2.0")
    behavior = (ROOT / "behaviors/ts-edit-feedback.yaml").read_text()
    assert "checks: [structure, complexity]" in behavior
    assert "allow_external_tools: false" in behavior and "show_clean: false" in behavior


def test_warm_latency_budget(tmp_path):
    # Loose regression ceiling for CI variability; actual medians are reported
    # separately for the release qualification, not inferred from this assertion.
    path = tmp_path / "source.ts"
    path.write_text("function f(x) {\n" + "  if (x) x += 1;\n" * 997 + "  return x;\n}\n")
    config = fast_config()
    samples = []
    for _ in range(15):
        start = time.perf_counter()
        analyze_file(path, config)
        samples.append(time.perf_counter() - start)
    assert statistics.median(samples) < 0.1
