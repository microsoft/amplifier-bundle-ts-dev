"""Bounded, non-executing TS/JS structure and lexical complexity estimates.

This is deliberately not a TypeScript parser. It recognizes ordinary functions,
methods and arrows, ignores literal/comment contents (including template
interpolations), and attributes nested functions separately. Unusual syntax may
be undercounted; use ESLint for authoritative, parser-backed complexity checks.
"""

import fnmatch
import re
import stat
from pathlib import Path

from .models import CheckConfig
from .models import Issue
from .models import Severity

EXTENSIONS = {".ts", ".tsx", ".js", ".jsx", ".mts", ".mjs", ".cts", ".cjs"}
_REGEX = re.compile(r"/(?:\\.|\[(?:\\.|[^\]\\\r\n])*\]|[^/\\[\r\n])+/[a-z]*")
_LITERALS = re.compile(
    r"//[^\r\n]*|/\*[\s\S]*?(?:\*/|$)"
    r"""|"(?:\\[\s\S]|[^"\\])*(?:"|$)|'(?:\\[\s\S]|[^'\\])*(?:'|$)|`"""
    r"|" + _REGEX.pattern
)
_CODE = re.compile(r"[$\w]+|=>|\?\.|\?\?=?|&&=?|\|\|=?|[(){}\[\]:;,<>*?=.+/!&|%-]|\n+")
_IDENTIFIER = re.compile(r"[$\w]+")
_CLOSE = {")": "(", "}": "{", "]": "["}
_CONTROLS = {"if", "for", "while", "switch", "catch", "with"}
_DECISIONS = {"if", "for", "while", "case", "catch", "&&", "||", "??", "&&=", "||=", "??="}


def is_excluded(path: Path, patterns: list[str]) -> bool:
    """Match directory components or glob patterns, including nested directories."""
    name = path.as_posix()
    for pattern in patterns:
        if not pattern:
            continue
        if pattern.endswith("/**") and "/" not in pattern[:-3] and pattern[:-3] in path.parts:
            return True
        if path.match(pattern) or fnmatch.fnmatchcase(name, pattern):
            return True
    return False


def _template_end(text: str, start: int) -> int:
    """Skip a template, including nested templates in ${...}; no code is counted."""
    # Iterative lexical states avoid recursion on generated/adversarial input.
    stack = [("template", 0)]
    i = start + 1
    while i < len(text) and stack:
        state, depth = stack[-1]
        char = text[i]
        if char == "\\":
            i += 2
            continue
        if state == "template":
            if char == "`":
                stack.pop()
            elif text.startswith("${", i):
                stack.append(("expression", 1))
                i += 1
        elif char == "`":
            stack.append(("template", 0))
        elif char in "\"'":
            quote = char
            i += 1
            while i < len(text) and text[i] != quote:
                i += 2 if text[i] == "\\" else 1
        elif text.startswith("//", i):
            end = text.find("\n", i)
            i = len(text) if end == -1 else end
            continue
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = len(text) if end == -1 else end + 2
            continue
        elif char == "/" and (literal := _REGEX.match(text, i)):
            i = literal.end()
            continue
        elif char == "{":
            stack[-1] = (state, depth + 1)
        elif char == "}":
            if depth == 1:
                stack.pop()
            else:
                stack[-1] = (state, depth - 1)
        i += 1
    return i


def _strip_literals(text: str) -> str:
    """Discard literal contents, retaining newlines and an operand placeholder.

    A slash-delimited single-line sequence is conservatively treated as a regex,
    even in ambiguous division expressions. This can undercount decisions but
    never promotes regex contents into code.
    """
    parts = []
    position = 0
    while match := _LITERALS.search(text, position):
        end = _template_end(text, match.start()) if match.group() == "`" else match.end()
        parts.append(text[position : match.start()])
        parts.append(" LITERAL " if not match.group().startswith(("//", "/*")) else " ")
        parts.append("\n" * text.count("\n", match.start(), end))
        position = end
    parts.append(text[position:])
    return "".join(parts)


def _tokens(text: str) -> tuple[list[tuple[str, int]], dict[int, int]]:
    """Tokenize relevant syntax after stripping literals in a C-backed scan."""
    text = _strip_literals(text)
    tokens: list[tuple[str, int]] = []
    pairs: dict[int, int] = {}
    stack: list[int] = []
    line = 1
    for match in _CODE.finditer(text):
        value = match.group()
        if value.startswith("\n"):
            line += len(value)
            continue
        index = len(tokens)
        tokens.append((value, line))
        if value in ("(", "{", "["):
            stack.append(index)
        elif value in _CLOSE and stack:
            opening = stack[-1]
            if tokens[opening][0] == _CLOSE[value]:
                stack.pop()
                pairs[opening] = index
                pairs[index] = opening
    return tokens, pairs


def _expression_ends(tokens: list[tuple[str, int]], pairs: dict[int, int], words: list[str]) -> list[int]:
    """Compute boundaries once, not quadratically for a long chain of arrows."""
    expression_ends = [len(words)] * (len(words) + 1)
    continuations = {"=>", ".", "?.", "?", ":", "&&", "||", "??", "+", "-", "*", "/", "%", "=", "<", ">", "&", "|"}
    for i in range(len(words) - 1, -1, -1):
        if words[i] in {",", ";", ")", "]", "}", "const", "let", "var", "export", "return"}:
            expression_ends[i] = i
        elif i in pairs and pairs[i] > i:
            after = pairs[i] + 1
            expression_ends[i] = expression_ends[after]
            if after < len(words) and tokens[after][1] > tokens[after - 1][1] and words[after] not in continuations:
                expression_ends[i] = after
        elif (
            i + 1 < len(words)
            and tokens[i + 1][1] > tokens[i][1]
            and words[i] not in continuations
            and words[i + 1] not in continuations
        ):
            expression_ends[i] = i + 1
        else:
            expression_ends[i] = expression_ends[i + 1]
    return expression_ends


def _function_body(close: int, words: list[str], pairs: dict[int, int]) -> int | None:
    """Skip ordinary return annotations, including object/generic return types."""
    body = close + 1
    if body < len(words) and words[body] == ":":
        body += 1
        first = body
        angles = 0
        while body < len(words):
            word = words[body]
            if word == "{" and (body == first or angles or words[body - 1] in {"|", "&"}):
                if body not in pairs:
                    return None
                body = pairs[body] + 1
                continue
            if word in {"{", ";", "=", "=>", "}"} and not angles:
                break
            if word == "<":
                angles += 1
            elif word == ">":
                angles = max(angles - 1, 0)
            body += 1
    return body if body < len(words) and words[body] == "{" and body in pairs else None


def _functions(tokens: list[tuple[str, int]], pairs: dict[int, int]) -> dict[int, tuple[int, int]]:
    """Return body-start -> (declaration-start, body-end) for recognized functions."""
    functions: dict[int, tuple[int, int]] = {}
    words = [t[0] for t in tokens]
    expression_ends = None
    for i, word in enumerate(words):
        if word == "(" and i in pairs and i > 0:
            before = i - 1
            # Generic function/method name, e.g. map<T>(value: T).
            if words[before] == ">":
                while before > 0 and words[before] not in {"<", ";", "{", "}"}:
                    before -= 1
                before -= 1
            if before < 0 or words[before] in _CONTROLS or not _IDENTIFIER.fullmatch(words[before]):
                continue
            if before and words[before - 1] not in {
                "function",
                "*",
                "{",
                "}",
                ";",
                ",",
                "get",
                "set",
                "static",
                "async",
                "public",
                "private",
                "protected",
                "override",
                "abstract",
                "declare",
                "export",
                "default",
            }:
                continue
            close = pairs[i]
            body = _function_body(close, words, pairs)
            if body is not None:
                start = before
                if before > 0 and words[before - 1] == "function":
                    start -= 1
                functions[body] = (start, pairs[body])
        elif word == "function":
            # Anonymous function expressions: function (...) {...}.
            opening = i + 1
            if opening < len(words) and words[opening] == "*":
                opening += 1
            if opening < len(words) and words[opening] == "(" and opening in pairs:
                body = _function_body(pairs[opening], words, pairs)
                if body is not None:
                    functions[body] = (i, pairs[body])
        elif word == "=>" and i + 1 < len(words):
            start = pairs.get(i - 1, i - 1)
            body = i + 1
            if words[body] == "{":
                if body in pairs:
                    functions[body] = (start, pairs[body])
                continue
            if expression_ends is None:
                expression_ends = _expression_ends(tokens, pairs, words)
            end = expression_ends[body]
            if end > body:
                functions[body] = (start, end - 1)
    return functions


def analyze_file(path: Path, config: CheckConfig, *, skip_complexity: bool = False) -> list[Issue]:
    """Read once up to cap+1, then return warnings (never execute project code)."""
    if path.suffix not in EXTENSIONS or is_excluded(path, config.structure_exclude_patterns):
        return []
    issues: list[Issue] = []

    def warn(code: str, message: str, source: str = "structure", line: int = 1, end: int | None = None):
        issues.append(Issue(str(path), line, 1, code, message, Severity.WARNING, source, end_line=end))

    try:
        if not stat.S_ISREG(path.stat().st_mode):
            raise ValueError("not a regular file")
        with path.open("rb") as stream:
            raw = stream.read(config.max_structure_bytes + 1)
        if len(raw) > config.max_structure_bytes:
            raise ValueError(f"file exceeds {config.max_structure_bytes} byte read cap")
        if b"\0" in raw:
            raise ValueError("binary content")
        text = raw.decode("utf-8-sig")
    except (OSError, UnicodeError, ValueError) as exc:
        warn("STRUCTURE-SKIPPED", f"Structure/complexity analysis skipped: {exc}")
        return issues

    lines = text.count("\n") + bool(text and not text.endswith("\n"))
    if config.enable_structure_check and lines > config.max_file_lines:
        warn("FILE-TOO-LONG", f"File has {lines} physical lines (threshold {config.max_file_lines}).")
    tokens, pairs = _tokens(text)
    functions = _functions(tokens, pairs)
    active: list[tuple[int, int, int, int]] = []  # body, declaration, end, complexity
    for i, (word, _line) in enumerate(tokens):
        if i in functions:
            start, end = functions[i]
            active.append((i, start, end, 1))
        if active:
            body, start, end, score = active[-1]
            previous = tokens[i - 1][0] if i else ""
            following = tokens[i + 1][0] if i + 1 < len(tokens) else ""
            decision = word in _DECISIONS or (word == "?" and following != ":")
            if decision and previous not in {".", "?."} and following != ":":
                active[-1] = (body, start, end, score + 1)
        while active and active[-1][2] <= i:
            body, start, end, score = active.pop()
            first, last = tokens[start][1], tokens[end][1]
            span = last - first + 1
            if config.enable_structure_check and span > config.max_function_lines:
                warn(
                    "FUNC-TOO-LONG",
                    f"Function spans {span} lines (threshold {config.max_function_lines}).",
                    line=first,
                    end=last,
                )
            if config.enable_complexity_check and not skip_complexity and score > config.max_complexity:
                warn(
                    "COMPLEXITY",
                    f"Estimated function complexity is {score} (threshold {config.max_complexity}).",
                    source="complexity",
                    line=first,
                    end=last,
                )
    if any(word == "{" and i not in pairs for i, (word, _) in enumerate(tokens)):
        warn("STRUCTURE-SKIPPED", "Function analysis incomplete: unmatched braces (possibly an edit in progress).")
    return issues
