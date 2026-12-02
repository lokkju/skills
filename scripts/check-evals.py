#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.9"
# dependencies = ["pyyaml>=6"]
# ///
"""Fail when a skill or command has no eval suite, or a suite `claude plugin eval` would reject.

Static only: it reads the files `claude plugin eval` reads, runs no evals and needs no Claude
credential. `claude plugin validate` doesn't look inside `evals/`, so a broken case otherwise
surfaces only when someone pays for a run.

    uv run --script scripts/check-evals.py
    uv run --script scripts/check-evals.py --root <marketplace> --allowlist <file>

Plugins come from the marketplace's `.claude-plugin/marketplace.json` (entries whose source is
another repository are skipped) plus any `plugins/*/.claude-plugin/plugin.json` it doesn't list.
Every `skills/<name>/SKILL.md` and `commands/<name>.md` needs a group directory `evals/<name>/`
that satisfies the coverage rules, unless the allowlist names it as `<plugin>/<name>`. An
allowlisted item that is now fully covered is an error, so the list only shrinks. Cases that
exist are checked for well-formedness whether or not their item is allowlisted.

Prints one line per finding (`path: level [rule] message`) and a summary; warnings don't fail.
Exits 1 on any error.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent

# ---------------------------------------------------------------------------------------------
# Eval case schema, pinned to schema_version 1.1. `claude plugin eval` is early access, so every
# fact about the format lives here. Sources: https://code.claude.com/docs/en/plugin-evals and the
# Claude Code 2.1.330 loader, which also showed that a grader file without frontmatter is skipped
# silently, that grader objects reject unknown keys, and that the runner refuses the `--bare`
# template's TODO lines.
# ---------------------------------------------------------------------------------------------

SCHEMA_VERSION = "1.1"

# prompt.md frontmatter. An unknown key is a load error.
PROMPT_KEYS = frozenset(
    {
        "schema_version",
        "name",
        "description",
        "tags",
        "plugins",
        "runs",
        "expected_outcome",
        "model",
        "max_turns",
        "timeout_seconds",
        "allowed_tools",
        "disallowed_tools",
        "append_system_prompt",
        "env",
    }
)
# case.yaml: top level, `execution:` and `context:`.
CASE_KEYS = frozenset(
    {
        "schema_version",
        "name",
        "description",
        "tags",
        "plugins",
        "runs",
        "expected_outcome",
        "execution",
        "context",
        "graders",
    }
)
CASE_REQUIRED = ("schema_version", "name")
EXECUTION_KEYS = frozenset(
    {
        "model",
        "max_turns",
        "timeout_seconds",
        "allowed_tools",
        "disallowed_tools",
        "append_system_prompt",
        "env",
        "prompt",
    }
)
CONTEXT_KEYS = frozenset({"scaffold_script", "history_file", "add_dirs"})

RANGES = {"runs": (1, 50), "max_turns": (1, 200), "timeout_seconds": (1, 3600)}
STRING_FIELDS = frozenset(
    {"name", "description", "expected_outcome", "model", "append_system_prompt", "prompt"}
)
LIST_FIELDS = frozenset({"tags", "plugins", "allowed_tools", "disallowed_tools"})
ENV_KEY = re.compile(r"EVAL_[A-Z0-9_]*\Z")

# Graders. Every grader takes the common keys plus its type's fields; in a graders/*.md file the
# body is `criteria` for the judge types, and in case.yaml each grader also has a `name`.
GRADER_COMMON = frozenset({"type", "weight", "arm"})
GRADER_ARMS = frozenset({"with-only", "both"})
GRADER_TYPES = {
    "regex": {"required": ("pattern",), "optional": ("flags", "match", "target")},
    "tool_used": {"required": ("tool",), "optional": ("input_match", "min", "max")},
    "tool_order": {"required": ("before", "after"), "optional": ()},
    "file_exists": {"required": ("path",), "optional": ("exists",)},
    "llm": {"required": ("criteria",), "optional": ("focus",)},
    "baseline": {"required": ("baseline_file", "criteria"), "optional": ()},
}
BODY_IS_CRITERIA = frozenset({"llm", "baseline"})
# What a regex `target` or llm `focus` can name, besides {source: file, path: <path>}.
VIEWS = frozenset({"last_message", "trace", "files", "mock_calls"})
REGEX_MATCH = re.compile(r"(contains|not_contains|count:\d+)\Z")
JS_FLAGS = frozenset("dgimsuvy")
TOOL_REF_KEYS = frozenset({"tool", "input_match"})

# Grader kinds for the coverage rules: a result grader looks at the final message or a produced
# file; a steps grader looks at the tools Claude called.
STEPS_TYPES = frozenset({"tool_used", "tool_order"})
NON_RESULT_VIEWS = frozenset({"trace", "mock_calls"})

# `claude plugin eval init --bare` writes these; the runner refuses a case that still has them.
TODO_MARKER = re.compile(r"TODO: describe what\b")

# Directory names the case scan skips anywhere under the eval directory.
SKIPPED_DIRS = frozenset({"mocks", "results", "node_modules", ".claude"})
CASE_FILES = ("prompt.md", "case.yaml")
DEFAULT_EVAL_DIR = "evals"
MIN_CASES = 3

# ---------------------------------------------------------------------------------------------


@dataclass
class Finding:
    level: str  # "error" or "warning"
    path: str
    rule: str
    message: str

    def __str__(self) -> str:
        return f"{self.path}: {self.level} [{self.rule}] {self.message}"


@dataclass
class Grader:
    data: dict
    source: Path


@dataclass
class Case:
    path: Path
    group: str | None
    graders: list[Grader] = field(default_factory=list)
    prompt: str = ""
    prompt_file: Path | None = None


@dataclass
class Plugin:
    name: str
    path: Path
    skills: dict[str, Path]
    commands: dict[str, Path]
    servers: list[str]
    evals: Path


def split_frontmatter(text: str) -> tuple[str | None, str, str | None]:
    """Return (frontmatter, body, error). frontmatter is None when the file has none."""
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        return None, text, None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            return "".join(lines[1:i]), "".join(lines[i + 1 :]), None
    return None, text, "frontmatter opens with `---` but never closes"


def js_regex_to_python(pattern: str) -> str:
    """Rewrite the JavaScript-only syntax a grader regex is likely to use into Python's.

    Graders are JavaScript regexes; Python's `re` accepts nearly the same language, so compiling
    with it catches most mistakes without shelling out to node. Rewritten here: named groups
    `(?<name>` and backreferences `\\k<name>`, and `\\p{...}`/`\\P{...}` property escapes (which
    Python lacks; replaced with `.` so they don't fail). Not handled, and so possible false
    results: `[^]` (any character in JS, an error in Python), JS-only escapes such as `\\cX`, and
    Python-only syntax such as possessive quantifiers and atomic groups, which JS rejects but
    Python 3.11+ accepts.
    """
    pattern = re.sub(r"\(\?<(?=[A-Za-z_])", "(?P<", pattern)
    pattern = re.sub(r"\\k<([A-Za-z_]\w*)>", r"(?P=\1)", pattern)
    return re.sub(r"\\[pP]\{[^}]*\}", ".", pattern)


INLINE_FLAGS = re.compile(r"\(\?[a-zA-Z]+(?:-[a-zA-Z]+)?[:)]|\(\?-[a-zA-Z]+[:)]")


def compile_js(pattern: str) -> re.Pattern | None:
    try:
        return re.compile(js_regex_to_python(pattern))
    except re.error:
        return None


class Linter:
    def __init__(self, root: Path, allowlist: Path, marketplace: Path | None = None):
        self.root = root.resolve()
        self.allowlist_path = allowlist
        self.marketplace = marketplace or self.root / ".claude-plugin" / "marketplace.json"
        self.findings: list[Finding] = []
        self.plugins: list[Plugin] = []
        self.allowlisted = 0

    # Reporting

    def rel(self, path: Path) -> str:
        try:
            return path.resolve().relative_to(self.root).as_posix()
        except ValueError:
            return str(path)

    def error(self, path: Path | str, rule: str, message: str) -> None:
        where = path if isinstance(path, str) else self.rel(path)
        self.findings.append(Finding("error", where, rule, message))

    def warn(self, path: Path | str, rule: str, message: str) -> None:
        where = path if isinstance(path, str) else self.rel(path)
        self.findings.append(Finding("warning", where, rule, message))

    # Discovery

    def discover(self) -> None:
        dirs: list[Path] = []
        if self.marketplace.is_file():
            data = json.loads(self.marketplace.read_text(encoding="utf-8"))
            plugin_root = (data.get("metadata") or {}).get("pluginRoot") or ""
            for entry in data.get("plugins") or []:
                source = entry.get("source")
                if not isinstance(source, str):
                    continue  # another repository; its own CI checks it
                base = self.root if source.startswith("./") else self.root / plugin_root
                dirs.append((base / source).resolve())
        for manifest in sorted(self.root.glob("plugins/*/.claude-plugin/plugin.json")):
            d = manifest.parent.parent.resolve()
            if d not in dirs:
                dirs.append(d)
        for d in dirs:
            if d.is_dir():
                self.plugins.append(self.load_plugin(d))

    def load_plugin(self, path: Path) -> Plugin:
        manifest_file = path / ".claude-plugin" / "plugin.json"
        manifest = {}
        if manifest_file.is_file():
            manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        name = manifest.get("name") or path.name
        skills = {p.parent.name: p for p in sorted(path.glob("skills/*/SKILL.md"))}
        commands = {p.stem: p for p in sorted(path.glob("commands/*.md"))}
        return Plugin(
            name=name,
            path=path,
            skills=skills,
            commands=commands,
            servers=self.mcp_servers(path, manifest),
            evals=self.eval_dir(path, manifest, manifest_file),
        )

    @staticmethod
    def mcp_servers(path: Path, manifest: dict) -> list[str]:
        def names(config) -> list[str]:
            if isinstance(config, dict):
                inner = config.get("mcpServers", config)
                return list(inner) if isinstance(inner, dict) else []
            return []

        def from_file(file: Path) -> list[str]:
            if not file.is_file():
                return []
            try:
                return names(json.loads(file.read_text(encoding="utf-8")))
            except json.JSONDecodeError:
                return []

        servers = from_file(path / ".mcp.json")
        declared = manifest.get("mcpServers")
        for item in declared if isinstance(declared, list) else [declared]:
            if isinstance(item, str):
                servers += from_file(path / item)
            else:
                servers += names(item)
        return list(dict.fromkeys(servers))

    def eval_dir(self, path: Path, manifest: dict, manifest_file: Path) -> Path:
        configured = (manifest.get("experimental") or {}).get("evals")
        if configured is None:
            return path / DEFAULT_EVAL_DIR
        if (
            not isinstance(configured, str)
            or not configured
            or Path(configured).is_absolute()
            or ".." in Path(configured).parts
        ):
            self.error(
                manifest_file,
                "manifest-evals",
                f"experimental.evals {configured!r} must be a relative path of plain directory "
                f"names; the runner falls back to {DEFAULT_EVAL_DIR}/",
            )
            return path / DEFAULT_EVAL_DIR
        if not (path / configured).is_dir():
            self.error(
                manifest_file,
                "manifest-evals",
                f"experimental.evals names {configured}/, which does not exist",
            )
        return path / configured

    # Allowlist

    def read_allowlist(self) -> dict[str, str]:
        """Map each entry to the `file:line` it came from."""
        entries: dict[str, str] = {}
        if not self.allowlist_path.is_file():
            return entries
        shown = self.rel(self.allowlist_path)
        lines = self.allowlist_path.read_text(encoding="utf-8").splitlines()
        for number, line in enumerate(lines, 1):
            entry = line.split("#", 1)[0].strip()
            if not entry:
                continue
            where = f"{shown}:{number}"
            if entry.count("/") != 1 or entry.startswith("/") or entry.endswith("/"):
                self.error(where, "allowlist-format", f"{entry!r} is not <plugin>/<name>")
            elif entry in entries:
                self.error(where, "allowlist-duplicate", f"{entry} is listed twice")
            else:
                entries[entry] = where
        return entries

    # Cases

    def scan(self, evals: Path) -> list[Case]:
        cases: list[Case] = []

        def holds_case(d: Path) -> bool:
            return any(any(d.rglob(name)) for name in CASE_FILES)  # rglob includes d itself

        def walk(d: Path, group: str | None) -> None:
            for child in sorted(p for p in d.iterdir() if p.is_dir()):
                if child.name in SKIPPED_DIRS:
                    if holds_case(child):
                        self.error(
                            child,
                            "reserved-name",
                            f"the case scan skips directories named {child.name}, so the "
                            "cases in it never run; rename it",
                        )
                    continue
                if any((child / n).is_file() for n in CASE_FILES):
                    cases.append(Case(path=child, group=group))
                else:
                    walk(child, group if group is not None else child.name)

        if evals.is_dir():
            walk(evals, None)
        return cases

    def load_yaml(self, text: str, path: Path) -> dict | None:
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            mark = getattr(exc, "problem_mark", None)
            at = f" (line {mark.line + 1})" if mark is not None else ""
            problem = getattr(exc, "problem", None) or str(exc).splitlines()[0]
            self.error(path, "yaml", f"YAML does not parse{at}: {problem}")
            return None
        if data is None:
            return {}
        if not isinstance(data, dict):
            self.error(path, "yaml", "expected a mapping of keys to values")
            return None
        return data

    def check_fields(self, data: dict, path: Path, prefix: str = "") -> None:
        for key, value in data.items():
            label = f"{prefix}{key}"
            if key in RANGES:
                lo, hi = RANGES[key]
                if not isinstance(value, int) or isinstance(value, bool) or not lo <= value <= hi:
                    self.error(path, "range", f"{label} must be an integer from {lo} to {hi}")
            elif key == "schema_version":
                if value != SCHEMA_VERSION:
                    self.error(
                        path,
                        "field-value",
                        f'schema_version must be the string "{SCHEMA_VERSION}" (this check is '
                        f"pinned to it), got {value!r}",
                    )
            elif key in STRING_FIELDS:
                if not isinstance(value, str):
                    self.error(path, "field-value", f"{label} must be a string")
            elif key in LIST_FIELDS:
                if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                    self.error(path, "field-value", f"{label} must be a list of strings")
            elif key == "env":
                if not isinstance(value, dict):
                    self.error(path, "field-value", f"{label} must be a mapping")
                else:
                    for k in value:
                        if not ENV_KEY.match(str(k)):
                            self.error(
                                path, "field-value", f"{label} key {k!r} must match EVAL_[A-Z0-9_]*"
                            )

    def check_keys(self, data: dict, allowed: frozenset, path: Path, what: str) -> None:
        unknown = sorted(str(k) for k in data if k not in allowed)
        if unknown:
            self.error(path, "unknown-key", f"unknown {what} key(s): {', '.join(unknown)}")

    def check_todo(self, text: object, path: Path) -> None:
        if isinstance(text, str) and TODO_MARKER.search(text):
            self.error(
                path,
                "todo-placeholder",
                "still has the `claude plugin eval init --bare` placeholder "
                "(`TODO: describe what ...`); the runner refuses it",
            )

    def check_case(self, case: Case) -> None:
        prompt_md = case.path / "prompt.md"
        case_yaml = case.path / "case.yaml"
        yaml_prompt: str | None = ""
        if case_yaml.is_file():
            yaml_prompt = self.check_case_yaml(case, case_yaml)
        reported = yaml_prompt is None  # an unparseable case.yaml is reported already
        yaml_prompt = yaml_prompt or ""
        md_prompt = ""
        if prompt_md.is_file():
            front, body, problem = split_frontmatter(prompt_md.read_text(encoding="utf-8"))
            if problem:
                reported = True  # reported here; the body can't be told from the frontmatter
                self.error(prompt_md, "yaml", problem)
            else:
                md_prompt = body
                self.check_todo(body, prompt_md)
            if front is not None:
                data = self.load_yaml(front, prompt_md)
                if data is not None:
                    self.check_keys(data, PROMPT_KEYS, prompt_md, "prompt.md frontmatter")
                    known = {k: v for k, v in data.items() if k in PROMPT_KEYS}
                    self.check_fields(known, prompt_md)
        # prompt.md's body is the prompt; execution.prompt in case.yaml is the alternative.
        if md_prompt.strip():
            case.prompt, case.prompt_file = md_prompt, prompt_md
        else:
            case.prompt, case.prompt_file = yaml_prompt, case_yaml
        if not case.prompt.strip() and not reported:
            self.error(
                prompt_md if prompt_md.is_file() else case_yaml,
                "empty-prompt",
                "the case has no prompt (prompt.md body, or execution.prompt in case.yaml)",
            )
        for grader_file in sorted((case.path / "graders").glob("*.md")):
            self.check_grader_file(case, grader_file)
        if not case.graders:
            self.error(
                case.path, "no-graders", "a case needs at least one grader, or it fails to load"
            )

    def check_case_yaml(self, case: Case, path: Path) -> str | None:
        """Check case.yaml and add its graders; return its prompt, or None if it won't parse."""
        data = self.load_yaml(path.read_text(encoding="utf-8"), path)
        if data is None:
            # Unparseable: count a placeholder grader so the case isn't also reported as empty.
            case.graders.append(Grader(data={}, source=path))
            return None
        self.check_keys(data, CASE_KEYS, path, "case.yaml")
        missing = [k for k in CASE_REQUIRED if k not in data]
        if missing:
            self.error(path, "missing-key", f"case.yaml requires {', '.join(missing)}")
        self.check_fields({k: v for k, v in data.items() if k in PROMPT_KEYS}, path)
        prompt = ""
        execution = data.get("execution") or {}
        if not isinstance(execution, dict):
            self.error(path, "field-value", "execution must be a mapping")
        else:
            self.check_keys(execution, EXECUTION_KEYS, path, "execution")
            self.check_fields(
                {k: v for k, v in execution.items() if k in EXECUTION_KEYS}, path, "execution."
            )
            if isinstance(execution.get("prompt"), str):
                prompt = execution["prompt"]
                self.check_todo(prompt, path)
        context = data.get("context") or {}
        if not isinstance(context, dict):
            self.error(path, "field-value", "context must be a mapping")
        else:
            self.check_keys(context, CONTEXT_KEYS, path, "context")
            for key in ("scaffold_script", "history_file"):
                if key in context:
                    self.check_file_ref(case, path, f"context.{key}", context[key])
            if "scaffold_script" in context:
                self.warn(
                    path,
                    "scaffold-script",
                    "context.scaffold_script runs bash as you, outside the sandbox, and only "
                    "with --scaffold",
                )
            add_dirs = context.get("add_dirs", [])
            if not isinstance(add_dirs, list):
                self.error(path, "field-value", "context.add_dirs must be a list")
            else:
                for d in add_dirs:
                    self.check_file_ref(case, path, "context.add_dirs", d, directory=True)
        graders = data.get("graders", [])
        if not isinstance(graders, list):
            self.error(path, "field-value", "graders must be a list")
            graders = []
        for i, grader in enumerate(graders):
            if not isinstance(grader, dict):
                self.error(path, "grader-type", f"graders[{i}] must be a mapping")
                continue
            label = f"graders[{i}] ({grader.get('name', 'unnamed')}): "
            if "name" not in grader:
                self.error(path, "missing-key", f"{label}a case.yaml grader needs a name")
            data_ = {k: v for k, v in grader.items() if k != "name"}
            self.check_grader(case, data_, path, label)
            self.check_todo(data_.get("criteria"), path)
            case.graders.append(Grader(data=data_, source=path))
        return prompt

    def check_file_ref(self, case: Case, path: Path, label: str, value, directory=False) -> None:
        if not isinstance(value, str) or not value:
            self.error(path, "field-value", f"{label} must be a path in the case directory")
            return
        target = case.path / value
        if not (target.is_dir() if directory else target.is_file()):
            self.error(path, "missing-file", f"`{value}` named by {label} does not exist")

    def check_grader_file(self, case: Case, path: Path) -> None:
        front, body, problem = split_frontmatter(path.read_text(encoding="utf-8"))
        if problem:
            self.error(path, "yaml", problem)
            return
        if front is None:
            self.error(
                path,
                "grader-frontmatter",
                "a grader file needs frontmatter with its type; the runner skips one without "
                "it and says nothing",
            )
            return
        data = self.load_yaml(front, path)
        if data is None:
            case.graders.append(Grader(data={}, source=path))
            return
        if data.get("type") in BODY_IS_CRITERIA and body.strip() and "criteria" not in data:
            data["criteria"] = body
        self.check_todo(body, path)
        self.check_grader(case, data, path)
        case.graders.append(Grader(data=data, source=path))

    def check_grader(self, case: Case, data: dict, path: Path, label: str = "") -> None:
        kind = data.get("type")
        if "weight" in data:
            w = data["weight"]
            if not isinstance(w, (int, float)) or isinstance(w, bool) or w <= 0:
                self.error(path, "grader-weight", f"{label}weight must be a number above 0")
        if "arm" in data and data["arm"] not in GRADER_ARMS:
            self.error(
                path, "grader-value", f"{label}arm must be one of {', '.join(sorted(GRADER_ARMS))}"
            )
        if kind not in GRADER_TYPES:
            self.error(
                path,
                "grader-type",
                f"{label}type {kind!r} is not one of {', '.join(GRADER_TYPES)}",
            )
            return
        spec = GRADER_TYPES[kind]
        allowed = GRADER_COMMON | set(spec["required"]) | set(spec["optional"])
        self.check_keys(data, frozenset(allowed), path, f"{label}{kind} grader")
        missing = [
            k for k in spec["required"] if data.get(k) is None or str(data.get(k)).strip() == ""
        ]
        if missing:
            where = " (the file body)" if missing == ["criteria"] else ""
            self.error(
                path,
                "grader-missing-field",
                f"{label}{kind} grader needs {', '.join(missing)}{where}",
            )

        def bad(message: str) -> None:
            self.error(path, "grader-value", f"{label}{message}")

        if kind == "regex":
            self.check_regex(data.get("pattern"), path, f"{label}pattern")
            flags = data.get("flags")
            if flags is not None and (
                not isinstance(flags, str)
                or not set(flags) <= JS_FLAGS
                or len(set(flags)) != len(flags)
            ):
                self.error(
                    path,
                    "regex",
                    f"{label}flags {flags!r} must be JavaScript regex flags "
                    f"({''.join(sorted(JS_FLAGS))})",
                )
            match = data.get("match")
            if match is not None and not (isinstance(match, str) and REGEX_MATCH.match(match)):
                bad(f"match {match!r} must be contains, not_contains or count:N")
            if "target" in data and not self.view_ok(data["target"]):
                bad(f"target {data['target']!r} is not a view a grader can look at")
        elif kind == "tool_used":
            if "input_match" in data:
                self.check_regex(data["input_match"], path, f"{label}input_match")
            for key in ("min", "max"):
                v = data.get(key)
                if v is not None and (not isinstance(v, int) or isinstance(v, bool) or v < 0):
                    bad(f"{key} must be a non-negative integer")
            lo, hi = data.get("min"), data.get("max")
            if isinstance(lo, int) and isinstance(hi, int) and lo > hi:
                bad(f"min {lo} is above max {hi}")
        elif kind == "tool_order":
            for key in ("before", "after"):
                ref = data.get(key)
                if ref is None or isinstance(ref, str):
                    continue
                if not isinstance(ref, dict) or not isinstance(ref.get("tool"), str):
                    bad(f"{key} must be a tool name or {{tool, input_match}}")
                    continue
                extra = sorted(set(ref) - TOOL_REF_KEYS)
                if extra:
                    bad(f"{key} has unknown key(s): {', '.join(extra)}")
                if "input_match" in ref:
                    self.check_regex(ref["input_match"], path, f"{label}{key}.input_match")
        elif kind == "file_exists":
            if "exists" in data and not isinstance(data["exists"], bool):
                bad("exists must be true or false")
        elif kind == "llm":
            if "focus" in data and not self.view_ok(data["focus"]):
                bad(f"focus {data['focus']!r} is not a view a grader can look at")
        elif kind == "baseline" and isinstance(data.get("baseline_file"), str):
            self.check_file_ref(case, path, f"{label}baseline_file", data["baseline_file"])

    @staticmethod
    def view_ok(view) -> bool:
        if isinstance(view, str):
            return view in VIEWS
        return (
            isinstance(view, dict)
            and view.get("source") == "file"
            and isinstance(view.get("path"), str)
            and set(view) <= {"source", "path"}
        )

    def check_regex(self, pattern, path: Path, label: str) -> None:
        if not isinstance(pattern, str):
            if pattern is not None:
                self.error(path, "regex", f"{label} must be a string")
            return
        if INLINE_FLAGS.search(pattern):
            self.error(
                path,
                "regex-inline-flags",
                f"{label} uses inline flags such as (?i), which JavaScript regexes don't "
                "support; put them in flags:",
            )
            return
        try:
            re.compile(js_regex_to_python(pattern))
        except re.error as exc:
            self.error(path, "regex", f"{label} {pattern!r} does not compile: {exc}")

    # Coverage

    @staticmethod
    def skill_grader(grader: Grader, plugin: str, skill: str) -> str | None:
        """'trigger', 'no-trigger' or None for a tool_used Skill grader on this skill."""
        g = grader.data
        if g.get("type") != "tool_used" or g.get("tool") != "Skill":
            return None
        pattern = g.get("input_match")
        compiled = compile_js(pattern) if isinstance(pattern, str) else None
        if compiled is None:
            return None
        probes = []
        for value in (skill, f"{plugin}:{skill}"):
            probes.append(json.dumps({"skill": value}))
            probes.append(json.dumps({"skill": value}, separators=(",", ":")))
        if not any(compiled.search(p) for p in probes):
            return None
        if g.get("min") == 0 and g.get("max") == 0:
            return "no-trigger" if g.get("arm") == "both" else None
        return "trigger"

    @staticmethod
    def grader_kinds(case: Case) -> tuple[bool, bool]:
        result = steps = False
        for grader in case.graders:
            g = grader.data
            kind = g.get("type")
            if kind in STEPS_TYPES:
                steps = True
            elif kind in ("file_exists", "baseline"):
                result = True
            elif kind in ("regex", "llm"):
                view = g.get("target" if kind == "regex" else "focus")
                result = result or not looks_at_steps(view)
        return result, steps

    def coverage(
        self, plugin: Plugin, name: str, item: Path, is_skill: bool, cases: list[Case]
    ) -> list[tuple[Path, str, str]]:
        """The coverage problems for one skill or command, as (path, rule, message)."""
        group_dir = plugin.evals / name
        mine = [c for c in cases if c.group == name]
        label = f"{plugin.name}/{name}"
        if not mine:
            return [
                (
                    item,
                    "no-eval-suite",
                    (
                        f"{label} has no eval suite: expected {self.rel(group_dir)}/ with at least "
                        f"{MIN_CASES} cases"
                    ),
                )
            ]
        problems = []
        if len(mine) < MIN_CASES:
            problems.append(
                (
                    group_dir,
                    "too-few-cases",
                    f"{label} has {len(mine)} case(s); it needs at least {MIN_CASES}",
                )
            )
        near_misses = set()
        if is_skill:
            kinds = {
                c.path: {self.skill_grader(g, plugin.name, name) for g in c.graders} for c in mine
            }
            near_misses = {p for p, k in kinds.items() if "no-trigger" in k}
            if not any("trigger" in k for k in kinds.values()):
                problems.append(
                    (
                        group_dir,
                        "missing-trigger-case",
                        (
                            f"{label} needs a case that should load it: a tool_used grader with "
                            f"tool: Skill and an input_match on {name!r}"
                        ),
                    )
                )
            if not near_misses:
                problems.append(
                    (
                        group_dir,
                        "missing-near-miss-case",
                        (
                            f"{label} needs a near-miss case that shouldn't load it: the trigger "
                            "grader with arm: both, min: 0, max: 0"
                        ),
                    )
                )
        for c in mine:
            if c.path in near_misses:
                continue
            result, steps = self.grader_kinds(c)
            if not result:
                problems.append(
                    (
                        c.path,
                        "outcome-graders",
                        (
                            "outcome case has no result grader (regex, file_exists, llm or baseline "
                            "on the final message or a produced file)"
                        ),
                    )
                )
            if not steps:
                problems.append(
                    (
                        c.path,
                        "outcome-graders",
                        "outcome case has no steps grader (tool_used or tool_order)",
                    )
                )
        return problems

    def check_mocks(self, plugin: Plugin) -> None:
        mocks = plugin.evals / "mocks"
        for server in plugin.servers:
            d = mocks / server
            tools = sorted(d.glob("*.md")) if d.is_dir() else []
            if not tools:
                self.error(
                    d,
                    "mcp-mocks",
                    f"{plugin.name} ships the MCP server {server!r}; add mocks under "
                    f"{self.rel(d)}/ so runs are repeatable and need no real service",
                )
                continue
            agent = any(t.name == "_server.md" or self.mock_type(t) == "agent" for t in tools)
            replay = mocks / ".replay" / server
            if agent and not (replay.is_dir() and any(replay.iterdir())):
                self.error(
                    replay,
                    "mcp-replay",
                    f"{server!r} has agent mocks; commit their adopted recordings under "
                    f"{self.rel(replay)}/ so runs don't call the judge model",
                )

    def mock_type(self, path: Path) -> str | None:
        front, _, problem = split_frontmatter(path.read_text(encoding="utf-8"))
        if front is None or problem:
            return None
        try:
            data = yaml.safe_load(front)
        except yaml.YAMLError:
            return None
        return data.get("type") if isinstance(data, dict) else None

    def check_gitignore(self, plugin: Plugin) -> None:
        results = plugin.evals / "results"
        probe = self.rel(results / "probe")
        try:
            proc = subprocess.run(
                ["git", "-C", str(self.root), "check-ignore", "-q", "--no-index", probe],
                capture_output=True,
                text=True,
                check=False,
            )
        except FileNotFoundError:
            self.warn(results, "gitignore", "git is not installed; could not check .gitignore")
            return
        if proc.returncode == 1:
            self.error(
                results,
                "gitignore",
                "the runner writes results/ here; add it to .gitignore (e.g. **/evals/results/)",
            )
        elif proc.returncode != 0:
            self.warn(results, "gitignore", "not a git repository; could not check .gitignore")

    # Warnings

    LITERAL_CHECK = re.compile(
        r"\b(contain|contains|include|includes|mention|mentions|say|says)\b[^.\n]*?"
        r"(\"[^\"\n]+\"|`[^`\n]+`)",
        re.IGNORECASE,
    )

    def warn_case(self, plugin: Plugin, case: Case) -> None:
        if case.group in plugin.skills and case.prompt:
            names = re.compile(rf"(?<![\w-]){re.escape(case.group)}(?![\w-])", re.IGNORECASE)
            if names.search(case.prompt):
                self.warn(
                    case.prompt_file or case.path,
                    "prompt-names-skill",
                    f"the prompt names the skill {case.group!r}; phrase it the way a user "
                    "would type it",
                )
        for grader in case.graders:
            g = grader.data
            if g.get("type") != "llm":
                continue
            raw = g.get("criteria")
            criteria = raw if isinstance(raw, str) else ""
            if g.get("focus") == "files":
                why = "focus: files is the list of created paths; file_exists checks that free"
            elif self.LITERAL_CHECK.search(criteria):
                why = "the rubric checks for literal text; a regex grader does that free"
            else:
                continue
            self.warn(
                grader.source,
                "llm-grader",
                f"{why} (llm graders make three judge calls per run)",
            )

    # Driver

    def run(self) -> list[Finding]:
        self.discover()
        allow = self.read_allowlist()
        known = set()
        for plugin in self.plugins:
            cases = self.scan(plugin.evals)
            for case in cases:
                self.check_case(case)
            items = [(n, p, True) for n, p in plugin.skills.items()]
            items += [(n, p, False) for n, p in plugin.commands.items()]
            names = {n for n, _, _ in items}
            for case in cases:
                self.warn_case(plugin, case)
                if case.group is None:
                    self.warn(
                        case.path,
                        "ungrouped-case",
                        "the case is not under a skill or command group directory, so it "
                        "covers nothing",
                    )
            for group in sorted({c.group for c in cases if c.group and c.group not in names}):
                self.warn(
                    plugin.evals / group,
                    "unknown-group",
                    f"no skill or command named {group!r} in {plugin.name}",
                )
            covered_all_allowlisted = True
            for name, item, is_skill in items:
                key = f"{plugin.name}/{name}"
                known.add(key)
                problems = self.coverage(plugin, name, item, is_skill, cases)
                if key in allow:
                    self.allowlisted += 1
                    if not problems:
                        self.error(
                            allow[key],
                            "allowlist-stale",
                            f"{key} now has full eval coverage; remove it from the allowlist",
                        )
                    continue
                covered_all_allowlisted = False
                for path, rule, message in problems:
                    self.error(path, rule, message)
            if items and not covered_all_allowlisted:
                self.check_mocks(plugin)
            if plugin.evals.is_dir():
                self.check_gitignore(plugin)
        for key, where in allow.items():
            if key not in known:
                self.error(
                    where,
                    "allowlist-unknown",
                    f"{key} names no skill or command in this marketplace",
                )
        return self.findings


def looks_at_steps(view) -> bool:
    """True for a grader view of the session's steps rather than its result."""
    return isinstance(view, str) and view in NON_RESULT_VIEWS


def lint(root: Path, allowlist: Path, marketplace: Path | None = None) -> list[Finding]:
    return Linter(root, allowlist, marketplace).run()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--root", type=Path, default=ROOT, help="marketplace root (default: %(default)s)"
    )
    parser.add_argument(
        "--allowlist",
        type=Path,
        help="skills and commands not yet covered (default: <root>/scripts/evals-allowlist.txt)",
    )
    parser.add_argument(
        "--marketplace",
        type=Path,
        help="marketplace manifest (default: <root>/.claude-plugin/marketplace.json)",
    )
    args = parser.parse_args(argv)
    allowlist = args.allowlist or args.root / "scripts" / "evals-allowlist.txt"
    linter = Linter(args.root, allowlist, args.marketplace)
    findings = linter.run()
    for finding in findings:
        print(finding)
    errors = sum(f.level == "error" for f in findings)
    warnings = len(findings) - errors
    items = sum(len(p.skills) + len(p.commands) for p in linter.plugins)
    print(
        f"{errors} error(s), {warnings} warning(s); {items} skill(s) and command(s) in "
        f"{len(linter.plugins)} plugin(s), {linter.allowlisted} allowlisted"
    )
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
