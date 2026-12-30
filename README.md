# Work Claude Code Patcher

Patches your Claude Code user config natively—no third-party plugins, skills, or hooks—so sessions default to:

1. **Global `CLAUDE.md` + built-in `codemap` CLI** via `~/.claude/CLAUDE.md`, `~/.claude/bin/codemap`, and `~/.claude/codemap/`:
   - Lightweight, CLI-only code graph explorer (**zero MCP tool schema overhead** in context), built on Python 3.9+ stdlib only (`sqlite3`, `ast`, regex parsers).
   - Stores incremental per-repo SQLite caches externally under `~/.cache/claude-codemap/` (or `$CLAUDE_CODEMAP_CACHE_DIR` / `$XDG_CACHE_HOME/claude-codemap`) and runs with bytecode writing disabled so `~/.claude/codemap/` stays clean.
   - Core subcommands: `explore "<query>" [--scope DIR]`, `search "<query>" [--kind K] [--path P]`, `map [PATH]`, `callers <sym>`, `callees <sym>`, `impact <sym|file>`, `graph [target]` (Mermaid default, compact text, Graphviz DOT, JSON, and offline single-file interactive HTML via `--format html`, stdout-only), `index`, `status`, and `gc`.
   - Reserves a `<!-- codemap:start --> ... <!-- codemap:end -->` block in `~/.claude/CLAUDE.md` that `./install` preserves across updates and protects from accidental deletion on uninstall (and cleanly migrates older `<!-- codegraph:start --> ... <!-- codegraph:end -->` blocks).
2. **`i-have-adhd` output formatting** via `~/.claude/output-styles/adhd.md` (`keep-coding-instructions: true` — a harmless no-op on newer models that use the shorter system prompt) + `"outputStyle": "adhd"` in `~/.claude/settings.json`.
3. **`ponytail` ultra engineering behavior** via `~/.claude/rules/ponytail-ultra.md` (question unnecessary scope, write the smallest complete change).
4. **Output-token & session-cost reduction** via:
   - `~/.claude/rules/token-efficiency.md` (terse prose, no routine tool narration or echoing diffs, parallel tool batching, narrow reads, bounded shell output with `set -o pipefail`, subagent offloading for noisy searches, `/clear` & `/workdesk:handoff` / `/compact` reminders).
   - `"autoCompactWindow": 200000` in `~/.claude/settings.json` (halves the 400K default auto-compact window on 1M-context models, stays capped to smaller models' windows, and sits above Workdesk's 120K Pit-Stop prompt; Workdesk's mid-turn Auto-Handoff triggers at 30% of live context with an 80K floor, so on 1M models set `WORKDESK_AUTO_HANDOFF_PCT=15` if you want mid-turn handoff before the 200K auto-compact cap).
   - `"effortLevel": "medium"` in `~/.claude/settings.json` (sets default reasoning effort for older models such as Opus 4.8 that default to `high`; Opus/Sonnet/Haiku 5.5+ and Fable 5.2+ already default to `medium` and ignore top-level user `effortLevel`).
5. **Test-Driven Development (TDD)** via `~/.claude/rules/tdd.md` (Red-Green-Refactor loop for non-trivial behavior changes and bug fixes, harmonized with `ponytail` minimalism).
6. **Self-describing code & minimal comments** via `~/.claude/rules/self-describing-code.md` (clear domain-accurate names over comments on touched code; zero comments by default unless expressing non-obvious *why*, invariants, or `shortcut:` limits).

All rules in `~/.claude/rules/` load automatically on every session (general-purpose/custom subagents inherit them; built-in `Explore`, `Plan`, `web-fetch`, and `omitClaudeMd` subagents skip user rules, and output styles do not apply to ordinary subagents). Prompt rules are guidance, not hard enforcement—project/local settings and organization managed policies still take precedence.

## Patch your work machine

Requires Python 3.9+ (stdlib only). Clone, preview the exact diff, then apply:

```sh
git clone https://github.com/jorden-parker/claude-work.git
cd claude-work
./install --dry-run   # preview unified diff, write nothing
./install             # shows diff and asks to confirm (use --yes without a TTY)
```

**Restart Claude Code** after installing so it loads `CLAUDE.md`, `codemap`, the output style, rules, and cost settings. Confirm active settings sources with `/status`, individual effective values with `/effort status`, `/output-style`, and `/autocompact`, and rule contradictions with `/doctor prompt-audit`.

> **Optional permission tip:** To let Claude Code run read-only `codemap` queries without prompting each time, add the specific subcommands you want to `permissions.allow` in `~/.claude/settings.json` (adjust the path if using `CLAUDE_CONFIG_DIR`): `"Bash(~/.claude/bin/codemap explore *)"`, `"Bash(~/.claude/bin/codemap search *)"`, `"Bash(~/.claude/bin/codemap map *)"`, `"Bash(~/.claude/bin/codemap callers *)"`, `"Bash(~/.claude/bin/codemap callees *)"`, `"Bash(~/.claude/bin/codemap impact *)"`, `"Bash(~/.claude/bin/codemap graph *)"` (`graph` is strictly stdout-only with no `--out`/`--open`), and `"Bash(~/.claude/bin/codemap status *)"` (plus bare no-argument rules such as `"Bash(~/.claude/bin/codemap map)"`, `"Bash(~/.claude/bin/codemap status)"`, and `"Bash(~/.claude/bin/codemap graph)"` if desired). Per-subcommand `*` rules exclude `gc` and `index`, while still permitting `--repo` (and `status --full`/`--reindex`) because of the trailing `*` wildcard. Left opt-in; `./install` does not touch `permissions`.

### Status & uninstall

```sh
./install status
./install uninstall --dry-run
./install uninstall
```

### How it patches safely without clobbering your config or plugins

- **Preserves plugins and all other settings.** Patches only `"outputStyle"`, `"effortLevel"`, and `"autoCompactWindow"` via minimal top-level JSON text splice instead of reserializing `settings.json`—indentation, key order, Unicode characters, `"enabledPlugins"`, `"env"`, `"permissions"`, and every other setting stay byte-for-byte identical (for non-empty files; an empty/missing `settings.json` becomes `{}` on uninstall). Rejects malformed JSON or duplicate managed keys before writing anything.
- **Preserves custom Codemap instructions in `~/.claude/CLAUDE.md`.** If `~/.claude/CLAUDE.md` already exists and is unmanaged, `./install` refuses unless you pass `--force` (which backs it up first and restores it on uninstall). Once managed, untouched shipped Codemap blocks auto-update across releases (tracked by block SHA-256), while any edits you make between `<!-- codemap:start -->` and `<!-- codemap:end -->` are kept verbatim across `./install` upgrades and protected on `uninstall` unless you pass `--force`. Older installs with the empty `<!-- codegraph:start --> ... <!-- codegraph:end -->` placeholder upgrade automatically to `## Codemap`, while custom legacy `codegraph` content is migrated into the `codemap` block. Custom `CLAUDE_CONFIG_DIR` / `--claude-dir` installs render the matching path in `CLAUDE.md`.
- **Executable mode & clean uninstall for `codemap`.** Installs `~/.claude/bin/codemap` with `0755` permissions and `~/.claude/codemap/*.py` with `0644` permissions; `./install status` checks the execute bit and `./install` repairs it automatically without `--force`. `uninstall` removes managed `codemap` files and cleans up empty `~/.claude/codemap/` and `~/.claude/bin/` directories (leaving the cache under `~/.cache/claude-codemap` intact, with a reminder if present).
- **Symlink & permission safe.** Follows a symlinked `settings.json` to patch the target in place (so dotfiles links stay linked), preserves file permissions (e.g., `0600`), checks for concurrent edits before replacing, and stops with manual instructions if the target is read-only (Nix / home-manager).
- **SHA-256 ownership tracking.** Records hashes of installed files and previous settings values (including `previousInstalled` across default updates) in `~/.claude/.work-claude-defaults-state.json`. Never overwrites or deletes unmanaged or locally edited files unless you pass `--force` (which backs them up to `~/.claude/backups/` first), and leaves settings untouched on uninstall if you later changed them yourself.
- **Safe write ordering.** Installs write backups → state → files → `settings.json` last; uninstalls revert `settings.json` first → files → state last.
- **Override & conflict reporting.** `./install status` checks project `.claude/settings.json`, `.claude/settings.local.json` (including main checkout root in worktrees), local managed settings files, `modelSettings`, overriding `env` vars (`CLAUDE_CODE_EFFORT_LEVEL`, `CLAUDE_CODE_AUTO_COMPACT_WINDOW`, `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE`), duplicate `ponytail` / `i-have-adhd` / `caveman` / `codegraph` entries in `enabledPlugins`, and read-only detection of separate `codegraph` MCP servers in `~/.claude.json` and project `.mcp.json` (never modifies `.claude.json` or `.mcp.json`). Exit 0 means all managed files and user settings are installed; inspect `Warnings:` for overrides.
- Supports custom config dirs via `CLAUDE_CONFIG_DIR` or `--claude-dir <path>`.

## Manual install (no Python / no scripts)

1. Copy `CLAUDE.md` → `~/.claude/CLAUDE.md` (customize inside `<!-- codemap:start --> ... <!-- codemap:end -->` if needed)
2. Copy `bin/codemap` → `~/.claude/bin/codemap` (`chmod 755 ~/.claude/bin/codemap`) and `codemap/*.py` → `~/.claude/codemap/`
3. Copy `output-styles/adhd.md` → `~/.claude/output-styles/adhd.md`
4. Copy `rules/*.md` (`ponytail-ultra.md`, `token-efficiency.md`, `tdd.md`, `self-describing-code.md`) → `~/.claude/rules/`
5. Add to `~/.claude/settings.json`:
   ```json
   {
     "outputStyle": "adhd",
     "effortLevel": "medium",
     "autoCompactWindow": 200000
   }
   ```
6. Restart Claude Code

## Turning it off

- **Individual rules (current conversation only, may not survive compaction):** say `stop adhd mode`, `stop ponytail` (or `ponytail full` / `ponytail lite`), `stop token-efficiency` / `verbose mode`, `stop tdd`, or `stop self-describing-code` / `stop clean-code`.
- **All rules & output style at once (current conversation only):** say `normal mode`.
- **Raise reasoning effort temporarily:** type `ultrathink` for a single turn, or open `/effort` and press `s` for the current session only (avoid `/effort high`, which saves `high` permanently as the default for the current model; `/effort auto` clears a saved level).
- **Current project (persists in `.claude/settings.local.json`):** run `/output-style Default` inside Claude Code.
- **Machine-wide revert:** run `./install uninstall` and restart Claude Code.

## Tests & attribution

```sh
./test
./test_codemap
```

Prompt rules in `output-styles/adhd.md` and `rules/ponytail-ultra.md` are adapted from two MIT-licensed projects—see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
