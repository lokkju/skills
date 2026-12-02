"""Tests for scripts/check-evals.py over small synthetic marketplaces."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "check-evals.py"
spec = importlib.util.spec_from_file_location("check_evals", SCRIPT)
assert spec is not None and spec.loader is not None
ce = importlib.util.module_from_spec(spec)
sys.modules["check_evals"] = ce
spec.loader.exec_module(ce)

REPO = Path(__file__).resolve().parents[2]

# What `claude plugin eval init --bare sample` writes on Claude Code 2.1.330.
BARE_PROMPT = """---
max_turns: 10
allowed_tools: [Read, Glob, Grep, Skill]
---

TODO: describe what the agent should do
"""
BARE_GRADER = """---
type: llm
weight: 1
---

TODO: describe what a successful response looks like
"""


def fm(data: dict, body: str = "") -> str:
    """A Markdown file with `data` as JSON-style YAML frontmatter."""
    return f"---\n{json.dumps(data)}\n---\n\n{body}"


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class Repo:
    """A marketplace in a temporary git repository, one plugin `p` by default."""

    def __init__(self, root: Path):
        self.root = root
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        write(root / ".gitignore", "**/evals/results/\n")
        self.plugins: list[dict] = []
        self.allowlist = root / "allowlist.txt"
        write(self.allowlist, "# test allowlist\n")

    def plugin(self, name="p", skills=("alpha",), commands=(), mcp=(), manifest=None) -> Path:
        base = self.root / "plugins" / name
        write(
            base / ".claude-plugin/plugin.json",
            json.dumps({"name": name, **(manifest or {})}),
        )
        for skill in skills:
            write(base / f"skills/{skill}/SKILL.md", fm({"name": skill}, "Do the thing.\n"))
        for command in commands:
            write(base / f"commands/{command}.md", fm({"description": command}, "Run it.\n"))
        if mcp:
            servers = {s: {"command": "python3", "args": ["x"]} for s in mcp}
            write(base / ".mcp.json", json.dumps({"mcpServers": servers}))
        self.plugins.append({"name": name, "source": f"./plugins/{name}"})
        self._marketplace()
        return base

    def external(self, name="ext"):
        self.plugins.append({"name": name, "source": {"source": "github", "repo": "o/r"}})
        self._marketplace()

    def _marketplace(self):
        write(
            self.root / ".claude-plugin/marketplace.json",
            json.dumps({"name": "m", "owner": {"name": "o"}, "plugins": self.plugins}),
        )

    def allow(self, *entries):
        write(self.allowlist, "# test allowlist\n" + "".join(f"{e}\n" for e in entries))

    def lint(self):
        return ce.lint(self.root, self.allowlist)


def case(
    evals: Path,
    group: str,
    name: str,
    prompt: dict | None = None,
    body="Please help me.",
    graders: dict | None = None,
) -> Path:
    """Write evals/<group>/<name>/ with a prompt.md and graders/<key>.md files."""
    d = evals / group / name if group else evals / name
    write(d / "prompt.md", fm(prompt or {"max_turns": 10}, body + "\n"))
    for gname, gfm in (graders or {}).items():
        gbody = gfm.pop("_body", "") if isinstance(gfm, dict) else ""
        write(d / "graders" / f"{gname}.md", fm(gfm, gbody))
    return d


def trigger(skill: str) -> dict:
    return {
        "type": "tool_used",
        "tool": "Skill",
        "input_match": f'"skill"\\s*:\\s*"(?:[\\w-]+:)?{skill}"',
    }


def no_trigger(skill: str) -> dict:
    return {**trigger(skill), "arm": "both", "min": 0, "max": 0}


def full_suite(base: Path, group: str, skill: bool = True):
    """Three cases that satisfy every coverage rule for `group`."""
    evals = base / "evals"
    steps = trigger(group) if skill else {"type": "tool_used", "tool": "Read"}
    case(
        evals,
        group,
        "does-it",
        graders={
            "steps": steps,
            "result": {"type": "regex", "pattern": "done", "flags": "i"},
        },
    )
    case(
        evals,
        group,
        "writes-file",
        graders={
            "made": {"type": "file_exists", "path": "out/*.txt"},
            "order": {"type": "tool_order", "before": "Read", "after": "Write"},
        },
    )
    if skill:
        case(
            evals,
            group,
            "near-miss",
            body="What's the weather?",
            graders={"quiet": no_trigger(group)},
        )
    else:
        case(
            evals,
            group,
            "third",
            graders={
                "steps": {"type": "tool_used", "tool": "Grep"},
                "result": {"type": "llm", "_body": "PASS if the reply lists the files."},
            },
        )


def rules(findings, level="error"):
    return sorted({f.rule for f in findings if f.level == level})


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path)


# Coverage


def test_full_coverage_passes(repo):
    base = repo.plugin(commands=("go",))
    full_suite(base, "alpha")
    full_suite(base, "go", skill=False)
    assert rules(repo.lint()) == []


def test_skill_without_suite_fails(repo):
    repo.plugin()
    findings = repo.lint()
    assert rules(findings) == ["no-eval-suite"]
    assert "p/alpha" in findings[0].message


def test_command_without_suite_fails(repo):
    base = repo.plugin(skills=(), commands=("go",))
    assert rules(repo.lint()) == ["no-eval-suite"]
    assert (base / "commands/go.md").exists()


def test_allowlisted_skill_without_suite_passes(repo):
    repo.plugin(commands=("go",))
    repo.allow("p/alpha", "p/go")
    assert rules(repo.lint()) == []


def test_allowlisted_skill_with_full_coverage_must_leave_the_list(repo):
    full_suite(repo.plugin(), "alpha")
    repo.allow("p/alpha")
    findings = repo.lint()
    assert rules(findings) == ["allowlist-stale"]
    assert "remove it from the allowlist" in findings[0].message


def test_allowlist_entry_for_missing_skill_fails(repo):
    repo.plugin()
    repo.allow("p/alpha", "p/nope", "q/alpha")
    assert rules(repo.lint()) == ["allowlist-unknown"]
    assert len([f for f in repo.lint() if f.rule == "allowlist-unknown"]) == 2


def test_allowlist_duplicate_fails(repo):
    repo.plugin()
    repo.allow("p/alpha", "p/alpha")
    assert "allowlist-duplicate" in rules(repo.lint())


def test_missing_allowlist_file_means_empty(repo):
    full_suite(repo.plugin(), "alpha")
    repo.allowlist.unlink()
    assert rules(repo.lint()) == []


def test_fewer_than_three_cases_fails(repo):
    base = repo.plugin()
    evals = base / "evals"
    case(
        evals,
        "alpha",
        "one",
        graders={"s": trigger("alpha"), "r": {"type": "regex", "pattern": "x"}},
    )
    case(evals, "alpha", "two", graders={"q": no_trigger("alpha")})
    assert rules(repo.lint()) == ["too-few-cases"]


def test_nested_cases_count_toward_their_group(repo):
    base = repo.plugin()
    full_suite(base, "alpha")
    # Move one case under a subgroup; it still counts for alpha.
    src = base / "evals/alpha/writes-file"
    dst = base / "evals/alpha/files/writes-file"
    dst.parent.mkdir()
    src.rename(dst)
    assert rules(repo.lint()) == []


def test_skill_needs_a_trigger_case(repo):
    base = repo.plugin()
    full_suite(base, "alpha")
    write(base / "evals/alpha/does-it/graders/steps.md", fm({"type": "tool_used", "tool": "Read"}))
    assert rules(repo.lint()) == ["missing-trigger-case"]


def test_trigger_grader_must_match_this_skill(repo):
    base = repo.plugin()
    full_suite(base, "alpha")
    write(base / "evals/alpha/does-it/graders/steps.md", fm(trigger("other-skill")))
    assert "missing-trigger-case" in rules(repo.lint())


def test_skill_needs_a_near_miss_case(repo):
    base = repo.plugin()
    full_suite(base, "alpha")
    write(
        base / "evals/alpha/near-miss/graders/quiet.md",
        fm({**no_trigger("alpha"), "arm": "with-only"}),
    )
    assert "missing-near-miss-case" in rules(repo.lint())


def test_commands_need_no_trigger_cases(repo):
    full_suite(repo.plugin(skills=(), commands=("go",)), "go", skill=False)
    assert rules(repo.lint()) == []


def test_outcome_case_needs_a_steps_grader(repo):
    base = repo.plugin()
    full_suite(base, "alpha")
    (base / "evals/alpha/writes-file/graders/order.md").unlink()
    findings = repo.lint()
    assert rules(findings) == ["outcome-graders"]
    assert "steps" in findings[0].message


def test_outcome_case_needs_a_result_grader(repo):
    base = repo.plugin()
    full_suite(base, "alpha")
    (base / "evals/alpha/does-it/graders/result.md").unlink()
    findings = repo.lint()
    assert rules(findings) == ["outcome-graders"]
    assert "result" in findings[0].message


def test_mcp_plugin_needs_mocks(repo):
    base = repo.plugin(mcp=("tracker",))
    full_suite(base, "alpha")
    assert rules(repo.lint()) == ["mcp-mocks"]
    write(base / "evals/mocks/tracker/list_issues.md", "[]\n")
    assert rules(repo.lint()) == []


def test_mcp_mocks_from_plugin_json_servers(repo):
    base = repo.plugin(manifest={"mcpServers": {"svc": {"command": "x"}}})
    full_suite(base, "alpha")
    assert rules(repo.lint()) == ["mcp-mocks"]


def test_agent_mocks_need_committed_replays(repo):
    base = repo.plugin(mcp=("tracker",))
    full_suite(base, "alpha")
    write(base / "evals/mocks/tracker/create.md", fm({"type": "agent"}, "Act as a tracker.\n"))
    assert rules(repo.lint()) == ["mcp-replay"]
    write(base / "evals/mocks/.replay/tracker/rec-1.json", "{}\n")
    assert rules(repo.lint()) == []


def test_mcp_mocks_not_required_while_all_items_allowlisted(repo):
    repo.plugin(mcp=("tracker",))
    repo.allow("p/alpha")
    assert rules(repo.lint()) == []


def test_external_marketplace_entries_are_skipped(repo):
    repo.plugin(skills=())
    repo.external()
    assert rules(repo.lint()) == []


def test_unlisted_plugin_directories_are_linted(repo):
    repo.plugin(skills=())
    write(repo.root / "plugins/loose/.claude-plugin/plugin.json", '{"name": "loose"}')
    write(repo.root / "plugins/loose/skills/beta/SKILL.md", fm({"name": "beta"}))
    findings = repo.lint()
    assert rules(findings) == ["no-eval-suite"]
    assert "loose/beta" in findings[0].message


# Well-formedness


def test_bare_template_placeholders_fail(repo):
    base = repo.plugin()
    write(base / "evals/alpha/sample/prompt.md", BARE_PROMPT)
    write(base / "evals/alpha/sample/graders/criteria.md", BARE_GRADER)
    repo.allow("p/alpha")
    findings = repo.lint()
    todos = [f for f in findings if f.rule == "todo-placeholder"]
    assert sorted(Path(f.path).name for f in todos) == ["criteria.md", "prompt.md"]
    assert rules(findings) == ["todo-placeholder"]


def test_well_formedness_applies_to_allowlisted_items(repo):
    base = repo.plugin()
    write(base / "evals/alpha/x/prompt.md", fm({"max_turns": 10, "colour": "red"}, "Hi\n"))
    write(base / "evals/alpha/x/graders/g.md", fm({"type": "regex", "pattern": "x"}))
    repo.allow("p/alpha")
    assert rules(repo.lint()) == ["unknown-key"]


def test_unparseable_frontmatter_fails(repo):
    base = repo.plugin()
    write(
        base / "evals/alpha/x/prompt.md",
        "---\nmax_turns: [10\nallowed_tools: {Read, : :\n  bad: - indent\n---\n\nTODO\n",
    )
    write(base / "evals/alpha/x/graders/criteria.md", "---\ntype: nonsense\nweight: banana\n---\n")
    repo.allow("p/alpha")
    found = rules(repo.lint())
    assert "yaml" in found
    assert "grader-type" in found


def test_unclosed_frontmatter_fails(repo):
    base = repo.plugin()
    write(base / "evals/alpha/x/prompt.md", "---\nmax_turns: 3\n\nHello\n")
    write(base / "evals/alpha/x/graders/g.md", fm({"type": "regex", "pattern": "x"}))
    repo.allow("p/alpha")
    assert rules(repo.lint()) == ["yaml"]


def test_blank_prompt_body_fails(repo):
    base = repo.plugin()
    case(base / "evals", "alpha", "x", body="   ", graders={"g": {"type": "regex", "pattern": "x"}})
    repo.allow("p/alpha")
    assert rules(repo.lint()) == ["empty-prompt"]


def test_case_without_graders_fails(repo):
    base = repo.plugin()
    case(base / "evals", "alpha", "x")
    repo.allow("p/alpha")
    assert rules(repo.lint()) == ["no-graders"]


def test_grader_without_frontmatter_fails(repo):
    base = repo.plugin()
    d = case(base / "evals", "alpha", "x", graders={"g": {"type": "regex", "pattern": "x"}})
    write(d / "graders/plain.md", "PASS if it works.\n")
    repo.allow("p/alpha")
    findings = repo.lint()
    assert rules(findings) == ["grader-frontmatter"]
    assert findings[0].path.endswith("graders/plain.md")


def test_grader_type_weight_and_keys(repo):
    base = repo.plugin()
    case(
        base / "evals",
        "alpha",
        "x",
        graders={
            "a": {"type": "telepathy"},
            "b": {"type": "regex", "pattern": "x", "weight": 0},
            "c": {"type": "regex", "pattern": "x", "weight": "banana"},
            "d": {"type": "regex", "pattern": "x", "tool": "Read"},
            "e": {"type": "tool_used"},
            "f": {"type": "regex", "pattern": "x", "arm": "left"},
            "g": {"type": "tool_order", "before": "Read"},
            "h": {"type": "file_exists"},
            "i": {"type": "llm"},
            "j": {"type": "baseline", "_body": "As good as the reference."},
            "k": {"weight": 2, "pattern": "x"},
        },
    )
    repo.allow("p/alpha")
    findings = repo.lint()
    by_file = {Path(f.path).stem: f.rule for f in findings}
    assert by_file == {
        "a": "grader-type",
        "b": "grader-weight",
        "c": "grader-weight",
        "d": "unknown-key",
        "e": "grader-missing-field",
        "f": "grader-value",
        "g": "grader-missing-field",
        "h": "grader-missing-field",
        "i": "grader-missing-field",
        "j": "grader-missing-field",
        "k": "grader-type",
    }


def test_weight_is_checked_even_when_type_is_unknown(repo):
    base = repo.plugin()
    case(base / "evals", "alpha", "x", graders={"g": {"type": "nonsense", "weight": "banana"}})
    repo.allow("p/alpha")
    assert rules(repo.lint()) == ["grader-type", "grader-weight"]


def test_grader_option_values(repo):
    base = repo.plugin()
    case(
        base / "evals",
        "alpha",
        "x",
        graders={
            "a": {"type": "regex", "pattern": "x", "match": "sometimes"},
            "b": {"type": "regex", "pattern": "x", "target": "elsewhere"},
            "c": {"type": "tool_used", "tool": "Read", "min": 2, "max": 1},
            "d": {"type": "tool_used", "tool": "Read", "min": -1},
            "e": {"type": "file_exists", "path": "x", "exists": "yes"},
            "f": {"type": "llm", "focus": {"source": "file"}, "_body": "PASS if ok."},
            "ok1": {"type": "regex", "pattern": "x", "match": "count:3", "target": "trace"},
            "ok2": {"type": "regex", "pattern": "x", "target": {"source": "file", "path": "a.md"}},
            "ok3": {
                "type": "tool_order",
                "before": {"tool": "Bash", "input_match": "npm"},
                "after": "Write",
            },
        },
    )
    repo.allow("p/alpha")
    by_file = {Path(f.path).stem: f.rule for f in repo.lint()}
    assert by_file == {k: "grader-value" for k in "abcdef"}


def test_regex_patterns_must_compile(repo):
    base = repo.plugin()
    case(
        base / "evals",
        "alpha",
        "x",
        graders={
            "a": {"type": "regex", "pattern": "("},
            "b": {"type": "regex", "pattern": "(?i)hello"},
            "c": {"type": "regex", "pattern": "x", "flags": "iq"},
            "d": {"type": "tool_used", "tool": "Bash", "input_match": "[unclosed"},
            "e": {
                "type": "tool_order",
                "before": {"tool": "Bash", "input_match": "(?s)a"},
                "after": "Write",
            },
            "ok": {"type": "regex", "pattern": "hello (world)?", "flags": "gim"},
        },
    )
    repo.allow("p/alpha")
    by_file = {Path(f.path).stem: f.rule for f in repo.lint()}
    assert by_file == {
        "a": "regex",
        "b": "regex-inline-flags",
        "c": "regex",
        "d": "regex",
        "e": "regex-inline-flags",
    }


def test_ranges(repo):
    base = repo.plugin()
    g = {"g": {"type": "regex", "pattern": "x"}}
    case(base / "evals", "alpha", "a", prompt={"runs": 0}, graders=dict(g))
    case(base / "evals", "alpha", "b", prompt={"max_turns": 201}, graders=dict(g))
    case(base / "evals", "alpha", "c", prompt={"timeout_seconds": 3601}, graders=dict(g))
    case(base / "evals", "alpha", "d", prompt={"runs": "three"}, graders=dict(g))
    case(
        base / "evals",
        "alpha",
        "e",
        prompt={"runs": 50, "max_turns": 200, "timeout_seconds": 3600},
        graders=dict(g),
    )
    repo.allow("p/alpha")
    findings = repo.lint()
    assert sorted(Path(f.path).parent.name for f in findings) == ["a", "b", "c", "d"]
    assert rules(findings) == ["range"]


def test_prompt_field_types(repo):
    base = repo.plugin()
    g = {"g": {"type": "regex", "pattern": "x"}}
    case(base / "evals", "alpha", "a", prompt={"schema_version": "1.0"}, graders=dict(g))
    case(base / "evals", "alpha", "b", prompt={"env": {"HOME": "/x"}}, graders=dict(g))
    case(base / "evals", "alpha", "c", prompt={"tags": "smoke"}, graders=dict(g))
    case(
        base / "evals",
        "alpha",
        "d",
        prompt={"schema_version": "1.1", "env": {"EVAL_X": "1"}, "tags": ["smoke"]},
        graders=dict(g),
    )
    repo.allow("p/alpha")
    findings = repo.lint()
    assert sorted(Path(f.path).parent.name for f in findings) == ["a", "b", "c"]


def test_case_yaml_alone(repo):
    base = repo.plugin()
    write(
        base / "evals/alpha/a/case.yaml",
        (
            'schema_version: "1.1"\nname: a\nexecution:\n  prompt: Do it.\n  max_turns: 5\n'
            "graders:\n  - name: r\n    type: llm\n    criteria: PASS if done.\n"
        ),
    )
    repo.allow("p/alpha")
    assert rules(repo.lint()) == []


def test_case_yaml_problems(repo):
    base = repo.plugin()
    write(base / "evals/alpha/broken/case.yaml", "prompt: [unterminated\n  graders: : :\n\t- tab\n")
    write(
        base / "evals/alpha/nover/case.yaml",
        "name: nover\nexecution: {prompt: hi}\ngraders: [{name: g, type: regex, pattern: x}]\n",
    )
    write(
        base / "evals/alpha/extra/case.yaml",
        (
            'schema_version: "1.1"\nname: extra\nmax_turns: 4\nexecution: {prompt: hi, foo: 1}\n'
            "graders: [{name: g, type: regex, pattern: x}]\n"
        ),
    )
    write(
        base / "evals/alpha/noprompt/case.yaml",
        'schema_version: "1.1"\nname: noprompt\ngraders: [{name: g, type: regex, pattern: x}]\n',
    )
    write(
        base / "evals/alpha/range/case.yaml",
        (
            'schema_version: "1.1"\nname: range\nexecution: {prompt: hi, max_turns: 0}\n'
            "graders: [{name: g, type: regex, pattern: x}]\n"
        ),
    )
    repo.allow("p/alpha")
    by_case = {}
    for f in repo.lint():
        by_case.setdefault(Path(f.path).parent.name, set()).add(f.rule)
    assert by_case == {
        "broken": {"yaml"},
        "nover": {"missing-key"},
        "extra": {"unknown-key"},
        "noprompt": {"empty-prompt"},
        "range": {"range"},
    }


def test_case_yaml_and_prompt_md_together(repo):
    base = repo.plugin()
    d = case(base / "evals", "alpha", "a", graders={"g": {"type": "regex", "pattern": "x"}})
    write(d / "case.yaml", 'schema_version: "1.1"\nname: a\ncontext: {add_dirs: [res]}\n')
    (d / "res").mkdir()
    repo.allow("p/alpha")
    assert rules(repo.lint()) == []


def test_referenced_files_must_exist(repo):
    base = repo.plugin()
    d = case(
        base / "evals",
        "alpha",
        "a",
        graders={
            "b": {"type": "baseline", "baseline_file": "ref.jsonl", "_body": "As good."},
        },
    )
    write(
        d / "case.yaml",
        (
            'schema_version: "1.1"\nname: a\n'
            "context: {scaffold_script: setup.sh, history_file: h.jsonl, add_dirs: [gone]}\n"
        ),
    )
    repo.allow("p/alpha")
    findings = repo.lint()
    missing = sorted(f.message.split("`")[1] for f in findings if f.rule == "missing-file")
    assert missing == ["gone", "h.jsonl", "ref.jsonl", "setup.sh"]
    write(d / "ref.jsonl", "{}\n")
    write(d / "h.jsonl", "{}\n")
    write(d / "setup.sh", "#!/bin/bash\n")
    (d / "gone").mkdir()
    findings = repo.lint()
    assert rules(findings) == []
    assert rules(findings, "warning") == ["scaffold-script"]


def test_reserved_directory_names_fail(repo):
    base = repo.plugin()
    g = {"g": {"type": "regex", "pattern": "x"}}
    case(base / "evals", "results", "a", graders=dict(g))
    case(base / "evals/alpha", "node_modules", "b", graders=dict(g))
    case(base / "evals/alpha", "", "mocks", graders=dict(g))
    case(base / "evals/alpha", ".claude", "c", graders=dict(g))
    # A case's own mocks/ directory is fine.
    d = case(base / "evals", "alpha", "ok", graders=dict(g))
    write(d / "mocks/tracker/list.md", "[]\n")
    repo.allow("p/alpha")
    findings = repo.lint()
    assert rules(findings) == ["reserved-name"]
    assert len(findings) == 4


def test_results_must_be_gitignored(repo):
    base = repo.plugin()
    full_suite(base, "alpha")
    write(repo.root / ".gitignore", "")
    findings = repo.lint()
    assert rules(findings) == ["gitignore"]


def test_manifest_evals_directory(repo):
    base = repo.plugin(manifest={"experimental": {"evals": "quality/evals"}})
    full_suite(base, "alpha")
    (base / "evals").rename(base / "quality")
    (base / "quality").rename(base / "q2")
    (base / "quality").mkdir()
    (base / "q2").rename(base / "quality/evals")
    write(repo.root / ".gitignore", "**/results/\n")
    assert rules(repo.lint()) == []


def test_manifest_evals_directory_missing_or_invalid(repo):
    repo.plugin(manifest={"experimental": {"evals": "does-not-exist"}})
    repo.plugin(name="q", manifest={"experimental": {"evals": "../escape"}})
    repo.allow("p/alpha", "q/alpha")
    findings = repo.lint()
    assert rules(findings) == ["manifest-evals"]
    assert len(findings) == 2


# Warnings


def test_prompt_naming_the_skill_warns(repo):
    base = repo.plugin()
    full_suite(base, "alpha")
    write(base / "evals/alpha/does-it/prompt.md", "Use the alpha skill to do it.\n")
    findings = repo.lint()
    assert rules(findings) == []
    assert rules(findings, "warning") == ["prompt-names-skill"]


def test_llm_grader_where_a_deterministic_one_would_do_warns(repo):
    base = repo.plugin()
    case(
        base / "evals",
        "alpha",
        "x",
        graders={
            "files": {"type": "llm", "focus": "files", "_body": "PASS if notes.md was created."},
            "literal": {"type": "llm", "_body": 'PASS if the reply contains "Hello, world".'},
            "fine": {"type": "llm", "_body": "PASS if the tone is apologetic and brief."},
        },
    )
    repo.allow("p/alpha")
    findings = repo.lint()
    warned = sorted(Path(f.path).stem for f in findings if f.rule == "llm-grader")
    assert warned == ["files", "literal"]
    assert rules(findings) == []


def test_ungrouped_and_unknown_groups_warn(repo):
    base = repo.plugin()
    full_suite(base, "alpha")
    case(base / "evals", "", "loose", graders={"g": {"type": "regex", "pattern": "x"}})
    case(base / "evals", "misc", "a", graders={"g": {"type": "regex", "pattern": "x"}})
    findings = repo.lint()
    assert rules(findings) == []
    assert rules(findings, "warning") == ["ungrouped-case", "unknown-group"]


# Output and exit code


def test_main_exit_codes_and_output(repo, capsys):
    base = repo.plugin()
    full_suite(base, "alpha")
    write(base / "evals/alpha/does-it/prompt.md", "Use the alpha skill.\n")
    assert ce.main(["--root", str(repo.root), "--allowlist", str(repo.allowlist)]) == 0
    out = capsys.readouterr().out
    assert "plugins/p/evals/alpha/does-it/prompt.md: warning [prompt-names-skill]" in out
    assert "0 error(s), 1 warning(s)" in out

    (base / "evals/alpha/does-it/graders/result.md").unlink()
    assert ce.main(["--root", str(repo.root), "--allowlist", str(repo.allowlist)]) == 1
    out = capsys.readouterr().out
    assert "plugins/p/evals/alpha/does-it: error [outcome-graders]" in out
    assert "1 error(s), 1 warning(s)" in out


def test_this_repository_passes():
    findings = ce.lint(REPO, REPO / "scripts/evals-allowlist.txt")
    assert [f for f in findings if f.level == "error"] == []
