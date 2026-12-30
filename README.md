# Work Claude Code Patcher

Patches your Claude Code user config natively—no third-party plugins, skills, or hooks—so sessions default to:

1. **Global `CLAUDE.md` with a preserved CodeGraph slot** via `~/.claude/CLAUDE.md` (ties the rules together and reserves a `<!-- codegraph:start --> ... <!-- codegraph:end -->` block that `./install` preserves across updates and protects from accidental deletion on uninstall).
2. **`i-have-adhd` output formatting** via `~/.claude/output-styles/adhd.md` (`keep-coding-instructions: true`) + `"outputStyle": "adhd"` in `~/.claude/settings.json`.
3. **`ponytail` ultra engineering behavior** via `~/.claude/rules/ponytail-ultra.md` (question unnecessary scope, write the smallest complete change).
4. **Output-token & session-cost reduction** via:
   - `~/.claude/rules/token-efficiency.md` (terse prose, no routine tool narration or echoing diffs, parallel tool batching, narrow reads, bounded shell output with `set -o pipefail`, subagent offloading for noisy searches, `/clear` & `/workdesk:handoff` / `/compact` reminders).
   - `"autoCompactWindow": 200000` in `~/.claude/settings.json` (cuts the 400K default auto-compact window in half on 1M-context models as a fallback cap above Workdesk's 150K Auto-Handoff, while staying capped to smaller models' windows).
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

**Restart Claude Code** after installing so it loads `CLAUDE.md`, the output style, rules, and cost settings. Confirm effective settings inside Claude Code with `/status` (and run `/doctor` if you want to check for contradictions with existing project rules).

### Status & uninstall

```sh
./install status
./install uninstall --dry-run
./install uninstall
```

### How it patches safely without clobbering your config or plugins

- **Preserves plugins and all other settings.** Patches only `"outputStyle"`, `"effortLevel"`, and `"autoCompactWindow"` via minimal top-level JSON text splice instead of reserializing `settings.json`—indentation, key order, Unicode characters, `"enabledPlugins"`, `"env"`, and every other setting stay byte-for-byte identical (for non-empty files; an empty/missing `settings.json` becomes `{}` on uninstall). Rejects malformed JSON or duplicate managed keys before writing anything.
- **Preserves custom CodeGraph instructions in `~/.claude/CLAUDE.md`.** If `~/.claude/CLAUDE.md` already exists and is unmanaged, `./install` refuses unless you pass `--force` (which backs it up first and restores it on uninstall). Once managed, anything you add between `<!-- codegraph:start -->` and `<!-- codegraph:end -->` is kept verbatim across `./install` upgrades and protected on `uninstall` unless you pass `--force`.
- **Symlink & permission safe.** Follows a symlinked `settings.json` to patch the target in place (so dotfiles links stay linked), preserves file permissions (e.g., `0600`), checks for concurrent edits before replacing, and stops with manual instructions if the target is read-only (Nix / home-manager).
- **SHA-256 ownership tracking.** Records hashes of installed files and previous settings values (including `previousInstalled` across default updates) in `~/.claude/.work-claude-defaults-state.json`. Never overwrites or deletes unmanaged or locally edited files unless you pass `--force` (which backs them up to `~/.claude/backups/` first), and leaves settings untouched on uninstall if you later changed them yourself.
- **Safe write ordering.** Installs write backups → state → files → `settings.json` last; uninstalls revert `settings.json` first → files → state last.
- **Override & conflict reporting.** `./install status` checks project `.claude/settings.json`, `.claude/settings.local.json` (including main checkout root in worktrees), local managed settings files, `modelSettings`, overriding `env` vars (`CLAUDE_CODE_EFFORT_LEVEL`, `CLAUDE_CODE_AUTO_COMPACT_WINDOW`, `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE`), and duplicate `ponytail` / `i-have-adhd` / `caveman` entries in `enabledPlugins`. Exit 0 means all managed files and user settings are installed; inspect `Warnings:` for overrides.
- Supports custom config dirs via `CLAUDE_CONFIG_DIR` or `--claude-dir <path>`.

## Manual install (no Python / no scripts)

1. Copy `CLAUDE.md` → `~/.claude/CLAUDE.md` (and add your CodeGraph instructions inside `<!-- codegraph:start --> ... <!-- codegraph:end -->`)
2. Copy `output-styles/adhd.md` → `~/.claude/output-styles/adhd.md`
3. Copy `rules/*.md` (`ponytail-ultra.md`, `token-efficiency.md`, `tdd.md`, `self-describing-code.md`) → `~/.claude/rules/`
4. Add to `~/.claude/settings.json`:
   ```json
   {
     "outputStyle": "adhd",
     "effortLevel": "medium",
     "autoCompactWindow": 200000
   }
   ```
5. Restart Claude Code

## Turning it off

- **Individual rules (current conversation only, may not survive compaction):** say `stop adhd mode`, `stop ponytail` (or `ponytail full` / `ponytail lite`), `stop token-efficiency` / `verbose mode`, `stop tdd`, or `stop self-describing-code` / `stop clean-code`.
- **All rules & output style at once (current conversation only):** say `normal mode`.
- **Raise reasoning effort temporarily:** type `ultrathink` for a single turn, or open `/effort` and press `s` for the current session only (avoid `/effort high`, which saves `high` permanently as the default; `/effort auto` clears a saved level).
- **Current project (persists in `.claude/settings.local.json`):** run `/output-style Default` inside Claude Code.
- **Machine-wide revert:** run `./install uninstall` and restart Claude Code.

## Tests & attribution

```sh
./test
```

Prompt rules in `output-styles/adhd.md` and `rules/ponytail-ultra.md` are adapted from two MIT-licensed projects—see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
