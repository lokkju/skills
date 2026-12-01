# lokkju/skills: Agent Notes

## Layout

- `.claude-plugin/marketplace.json`: the marketplace manifest, named `lokkju`. Local plugins use a
  `./plugins/<name>` source; a plugin that lives in its own repo uses a `github` source (so far
  only `session-history`, from lokkju/claude-session-index). Third-party plugin names can't start
  with `claude-`, `anthropic-`, `anthropics-` or `cc-plugin-`; `claude plugin validate --strict`
  rejects them.
- `plugins/session-decisions/`: the in-session decision queue (a function-hooks module, a skill,
  `/decisions`). TypeScript, no dependencies; tests run with
  `claude plugin test plugins/session-decisions`. Its README covers type-checking and
  re-recording the demo.
- `plugins/forge-release/`: release-PR setup across forges. So far only `skills/forge-release/scripts/github-app-create`
  (GitHub App manifest flow); no skill yet. Standard-library Python plus `openssl`; tests run with
  `uv run --no-project --with pytest pytest plugins/forge-release/tests`.
- `plugins/forge-tracker/`: issue-tracker working rules and reports (design in
  `docs/specs/forge-tracker.md`). So far the read layer for GitHub, GitLab (through `glab`) and
  Forgejo/Gitea, `/catchup`, `/next` and `/groom`: a standard-library Python CLI
  (`skills/forge-tracker/scripts/forge-tracker`), an MCP server over the same functions
  (`forge_tracker/server.py`, started by the plugin's `.mcp.json`; the commands and skill call
  its tools and fall back to the CLI) and `commands/`. Only
  `skills/forge-tracker/scripts/forge_tracker/writes.py` writes to a forge, and only to GitHub.
  Tests run with `uv run --no-project --with pytest pytest plugins/forge-tracker/tests` over
  recorded fixtures and per-forge fixture worlds, no network; `tests/test_contract.py` runs the
  same scenarios against every adapter through a kit per forge in `tests/kits.py`.
- `plugins/term-recorder/`: drives a terminal program from a step file on a private tmux server
  and captures it (text snaps, asciicast, GIF via agg). A standard-library Python CLI
  (`skills/term-recorder/scripts/term-record`), an MCP server over the same code
  (`term_recorder/server.py`, started by the plugin's `.mcp.json`), a skill that calls its tools
  (`allowed-tools` pre-approves them, plus the script for the CLI fallback), and example step
  files for Claude Code. Tests run with
  `uv run --no-project --with pytest pytest plugins/term-recorder/tests` and need tmux.
- `mcp_stdio.py`, the standard-library MCP protocol layer, exists twice: forge-tracker's
  (`forge_tracker/mcp_stdio.py`) is the source and term-recorder's is a byte-for-byte copy,
  since the plugins install separately. Edit forge-tracker's, then run
  `uv run --no-project scripts/sync-mcp-stdio.py`; its `--check` runs in CI and pre-commit.
- `plugins/worktree-tidy/`: a SessionStart hook (`hooks/hooks.json`) that reports stale git
  worktrees, and a skill for the full list with removal commands. Both run a standard-library
  Python CLI (`skills/worktree-tidy/scripts/worktree-tidy`) that only reads; it never removes anything. Tests build
  temporary repos and worktrees and fake `gh`:
  `uv run --no-project --with pytest pytest plugins/worktree-tidy/tests`.
- `scripts/`: repo scripts that aren't part of any plugin. `check-skill-names.py` and
  `sync-mcp-stdio.py` (below) and
  `delegation-stats.py`, a standard-library `uv run` script that reads a project's Claude Code
  transcripts under `~/.claude/projects/` and prints delegation numbers per session: prompts
  with tool calls, the share with an Agent call, read runs, main-thread context and subagent
  tokens (lokkju/infra#284). It prints numbers only, never transcript content, and exits 2
  naming the file and line on a record shape it doesn't know, which is the cue to update it for
  a new Claude Code version. Tests run with `uv run --no-project --with pytest pytest
  scripts/tests` over synthetic transcripts; never commit real ones.

`npx skills add lokkju/skills` finds every `SKILL.md` under `plugins/*/skills/`, so a skill here
is installable for any agent as well as through the marketplace. It copies only the skill's own
directory, so a script a skill runs lives under `skills/<skill>/scripts/`, and the SKILL.md names
it as `${CLAUDE_SKILL_DIR}/scripts/<name>`, which Claude Code fills in (also in `allowed-tools`).
`${CLAUDE_PLUGIN_ROOT}` is only set in Claude Code's plugin runtime; hooks and `commands/*.md`
use `${CLAUDE_PLUGIN_ROOT}/skills/<skill>/scripts/<name>`, and the OpenCode entry below fills in
both variables in skills and commands for OpenCode.

### harness/

Code for agents other than Claude Code, kept out of the plugins' shared skills and commands.
`package.json` at the root makes the repo one OpenCode plugin (`@lokkju/skills`, not yet on
npm; installed from `git+https://github.com/lokkju/skills.git`), with
`harness/opencode/index.js` as its entry. It targets OpenCode's V1 plugin API: its `config` hook
adds each `plugins/<p>/skills` to `skills.paths` and registers each `plugins/<p>/commands/*.md`
as an OpenCode command with `${CLAUDE_PLUGIN_ROOT}` resolved, adds each `plugins/<p>/.mcp.json`
stdio server to `mcp` (with `"ask"` rules for the write tools listed in `ASK_TOOLS` in
`lib.js`, and the user's bash catch-all for the command-running tools in `SCRIPT_TOOLS`), and it fills in `${CLAUDE_SKILL_DIR}` when a skill loads. Options pick the plugins
(`plugins`), opt in to bash allow rules for the skills' scripts (`allowScripts`) and leave the
MCP servers out (`mcp: false`). Plain JavaScript, no dependencies; tests
run with `npm test` (Node's own runner). A plugin that needs OpenCode code of its own gets
`plugins/<p>/harness/opencode/`, imported by the entry; none does yet.

The package's `files` list decides what OpenCode installs: the entry plus each plugin's
`skills/`, `commands/` and `.mcp.json`. `.claude-plugin/`, `hooks/`, tests and docs stay out, so a plugin's
hooks and `allowed-tools` are Claude Code only. A new plugin's skills and commands are picked up
without changes here.

The OpenCode package isn't released: no yeet target, tags or changelog cover `package.json` or
`harness/`, so their changes release nothing. Its `version` stays at the placeholder `0.0.0`,
which npm needs to be valid SemVer even for a git install. Installs track `main` or pin a commit
(`git+https://github.com/lokkju/skills.git#<sha>`). `engines.opencode` is the package's minimum
OpenCode, raised when we start using a newer OpenCode feature, the same rule as
[Minimum Claude Code](#minimum-claude-code). Versioning comes back only if the package goes to
npm.

## Adding a plugin

1. Create `plugins/<name>/.claude-plugin/plugin.json` (name, description, version, author,
   repository, license) and put skills in `plugins/<name>/skills/<skill>/SKILL.md`. Each skill's
   frontmatter `name` must match its directory name.
2. Add the entry to `.claude-plugin/marketplace.json` and the table in `README.md`.
3. Add a target to `.yeet.yaml` shaped like the existing ones: `tag_prefix: <name>--v`, the
   `plugin.json` version file, its own `CHANGELOG.md`, and `exclude_paths` for whatever it has
   that doesn't ship behavior.
4. Give each skill and command an eval suite (see [Eval suites](#eval-suites)), or add it to
   `scripts/evals-allowlist.txt` until it has one.

## Versioning

[yeet](https://github.com/monkescience/yeet) owns plugin versions and changelogs (`.yeet.yaml`,
`.github/workflows/yeet.yml`). Each plugin is its own target with a CalVer version
(`YYYY.0M.0D.MICRO`, UTC), a `<plugin>--v<version>` tag and its own
`plugins/<plugin>/CHANGELOG.md`. Don't edit `version` in `plugin.json` or a `CHANGELOG.md` by
hand; yeet writes both. Marketplace entries carry no version.

Conventional Commit types decide what releases: `feat`, `fix`, `perf` and any breaking change
(`type!:`) release the plugins whose files they touch; other types don't. yeet reads the commit
messages that land on `main`. PRs merge with merge commits under GitHub's default merge message
("Merge pull request #N from <branch>"), which yeet skips, so a PR releases by its own commits;
squash and rebase merging are off. A merge commit titled with the PR title would count too and
list each PR twice in the changelog, as forge-tracker 2026.10.18.1's entry does. README.md, `docs/`, `tests/` and type-checking config don't count toward
a release (`exclude_paths` in `.yeet.yaml`).

A PR that changes a plugin's releasable files needs a `feat`, `fix` or `perf` commit, or the
`no-release` label when the change shouldn't reach users; `release-check` fails it otherwise.

After a releasable merge, yeet opens or refreshes one release PR (`yeet/release-main`) covering
every plugin with pending changes. Merging that PR ships the release: yeet tags each plugin and
creates its GitHub Release from the changelog entry. To edit release notes, edit the changelog on
the release branch before merging.

## Minimum Claude Code

A plugin that depends on host features (function hooks, mod elements, `$` APIs) declares the oldest
Claude Code it runs on. session-decisions keeps it in `hooks/version.ts` as `MIN_CLAUDE_CODE`; the
plugin manifest has no field for it, so the module checks `$.session.version()` at session start.

Keep the minimum recent. When a newer Claude Code has a feature we want or should be using, raise
the minimum and use the feature; don't contort code to keep older builds working. Below the
minimum the plugin refuses loudly rather than half working: session-decisions shows a toast and a
transcript line naming the version it needs, tells the model at SessionStart, registers nothing,
and lets every hook pass through. CI runs the plugin's tests on the minimum as well as the current
release, reading the version from that line, so raising it is a one-line change that CI checks.

## Validation

Install the pre-commit hooks once per clone:

```bash
uvx pre-commit install
```

They run JSON and YAML checks, end-of-file and trailing-whitespace fixes, `ruff check` and
`ruff format` (settings in `ruff.toml`), shellcheck, `scripts/check-skill-names.py`, which
fails when a skill's frontmatter `name` differs from its directory (`validate` doesn't check
that), `scripts/sync-mcp-stdio.py --check`, and `scripts/check-evals.py` (see
[Eval suites](#eval-suites)). `uvx pre-commit run --all-files` runs them on everything.

Ruff is pinned, because a new ruff release can add or tighten a rule and fail `main` with no
change here. The ruff-pre-commit `rev` in `.pre-commit-config.yaml` is the one source: CI reads
its version from there, and Dependabot (`.github/dependabot.yml`, the `pre-commit` ecosystem)
opens a PR when it moves. When that rev changes, fix whatever the new ruff reports in the same PR
and update the `uvx ruff@<version>` commands below to match.

CI (`.github/workflows/ci.yml`) runs on every pull request and on pushes to `main`:

- `plugins`: `claude plugin validate --strict` on the marketplace and each `plugins/*`, on the
  current Claude Code.
- `session-decisions`: `claude plugin test plugins/session-decisions` on its minimum Claude Code
  and on the current one. Neither job needs an Anthropic login or API key.
- `forge-release`, `forge-tracker`, `term-recorder` and `worktree-tidy`: `ruff check`,
  `ruff format --check` and the pytest suite on Python 3.11 and 3.14 (tmux is installed for
  term-recorder's).
- `scripts`: the same ruff checks and `scripts/tests` on Python 3.11 and 3.14.
- `evals`: `scripts/check-evals.py`, that every skill and command has a well-formed eval suite.
  It runs no evals and needs no Anthropic login or API key.
- `opencode`: `npm test` for the OpenCode entry, and a check that `npm pack` ships the entry,
  skills and commands but no tests, hooks or `.claude-plugin/`.
- `shell`: shellcheck on every `*.sh` file and every tracked file with an `sh` or `bash` shebang.
- `skill-names`: `scripts/check-skill-names.py`.
- `mcp-stdio`: `scripts/sync-mcp-stdio.py --check`, that the plugins' copies of `mcp_stdio.py`
  match.

`.github/workflows/pr-title.yml` checks that the PR title is a Conventional Commit. To run the CI
checks by hand:

```bash
claude plugin validate --strict .
claude plugin validate --strict plugins/<name>
claude plugin test plugins/session-decisions
uvx ruff@0.17.4 check plugins/forge-release && uvx ruff@0.17.4 format --check plugins/forge-release
uv run --no-project --with pytest pytest plugins/forge-release/tests
uvx ruff@0.17.4 check plugins/forge-tracker && uvx ruff@0.17.4 format --check plugins/forge-tracker
uv run --no-project --with pytest pytest plugins/forge-tracker/tests
uvx ruff@0.17.4 check plugins/term-recorder && uvx ruff@0.17.4 format --check plugins/term-recorder
uv run --no-project --with pytest pytest plugins/term-recorder/tests
uvx ruff@0.17.4 check plugins/worktree-tidy && uvx ruff@0.17.4 format --check plugins/worktree-tidy
uv run --no-project --with pytest pytest plugins/worktree-tidy/tests
uvx ruff@0.17.4 check scripts && uvx ruff@0.17.4 format --check scripts
uv run --no-project --with pytest --with pyyaml pytest scripts/tests
uv run --no-project scripts/check-skill-names.py
uv run --no-project scripts/sync-mcp-stdio.py --check
uv run --script scripts/check-evals.py
npm test
```

## Eval suites

Every skill and command ships an eval suite that `claude plugin eval` runs (Claude Code 2.1.269 or
later; the command is early access). This is the format from the
[plugin evals docs](https://code.claude.com/docs/en/plugin-evals), not skill-creator's
`evals.json`; the two tools don't read each other's files. The suite lives in the plugin, so a
marketplace install copies it: keep fixtures small.

```text
plugins/<plugin>/evals/
  <skill-or-command>/            # one group directory per skill or command, named after it
    <case>/
      prompt.md                  # frontmatter: run limits and tools; body: the prompt
      graders/<name>.md          # one grader per file; frontmatter: type and options
  mocks/<server>/<tool>.md       # MCP mocks, for a plugin that ships an MCP server
  results/                       # run output, gitignored
```

To start a suite, run `claude plugin eval init` from the plugin's directory. It interviews you,
proposes cases and graders, tries them once and writes the files; those calls are billed to your
account. `claude plugin eval init --bare <case>` writes a blank `prompt.md` and one `llm` grader
instead, and makes no model calls. Move the cases under `evals/<skill-or-command>/`: the group
directory is how a case says what it covers.

`scripts/check-evals.py` holds a suite to these rules:

- At least three cases per skill or command.
- For a skill, a case that should load it and a near-miss that shouldn't. The trigger grader is
  `type: tool_used`, `tool: Skill`, with an `input_match` on the skill's name, such as
  `'"skill"\s*:\s*"(?:[\w-]+:)?<skill>"'`. The near-miss case uses the same grader with
  `arm: both`, `min: 0` and `max: 0`.
- Every other case has a grader on the result (the final message or a produced file) and one on
  the steps taken (`tool_used` or `tool_order`).
- A plugin with an MCP server has mocks under `evals/mocks/<server>/`, with `mocks/.replay/`
  committed when it uses `type: agent` mocks.
- Every case loads: known frontmatter keys, a prompt, at least one grader, every grader file with
  frontmatter, grader regexes that compile with flags in `flags:` rather than inline `(?i)`, and
  no `TODO: describe what ...` lines left from `--bare`.

It warns, without failing, on a prompt that names its skill (phrase prompts the way a user would
type them), an `llm` grader where a free `regex`, `tool_used` or `file_exists` grader would do,
and `context.scaffold_script`. Skills and commands without a suite yet are listed in
`scripts/evals-allowlist.txt`; when you write one, delete its line in the same change, since an
allowlisted item with full coverage fails the check.

CI only checks the files. Run the evals by hand or at release time, with both models pinned so a
model rollout doesn't read as a plugin regression. Every run is a real model call on your
account:

```bash
claude plugin eval plugins/<plugin> --trust-plugin --no-publish \
  --threshold 0.8 --max-cost-usd 20 --json results.json \
  --model <pinned> --judge-model <pinned>
```

`--no-publish` keeps the HTML report local; by default it's published to claude.ai. The
with-minus-without delta is reported but never changes the exit code. A case that scores 1.0 with
and without the plugin shows the plugin isn't what made it pass; rewrite it.

## Commits

Conventional Commits. No AI attribution in commits, pull requests or docs.
