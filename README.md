# Work Claude Code Patcher (`ponytail` ultra + `i-have-adhd`)

Patches your Claude Code user config natively—no third-party plugins, skills, or hooks—so sessions default to:

1. **`i-have-adhd` output formatting** via `~/.claude/output-styles/adhd.md` (`keep-coding-instructions: true`) + `"outputStyle": "adhd"` in `~/.claude/settings.json`.
2. **`ponytail` ultra engineering behavior** via `~/.claude/rules/ponytail-ultra.md` (loaded automatically on every session; general-purpose/custom subagents inherit it, while built-in `Explore`, `Plan`, `web-fetch`, and `omitClaudeMd` subagents skip user rules).

Both files are guidance, not hard enforcement—project/local settings and organization managed policies still take precedence.

## Patch your work machine

Requires Python 3.9+ (stdlib only). Clone, preview the exact diff, then apply:

```sh
git clone https://github.com/jorden-parker/claude-work.git
cd claude-work
./install --dry-run   # preview unified diff, write nothing
./install             # shows diff and asks to confirm (use --yes without a TTY)
```

**Restart Claude Code** after installing so it loads the new output style file. Confirm effective settings inside Claude Code with `/status` (and run `/doctor` if you want to check for contradictions with existing `CLAUDE.md` rules).

### Status & uninstall

```sh
./install status
./install uninstall --dry-run
./install uninstall
```

### How it patches safely without clobbering your config

- **Never edits `~/.claude/CLAUDE.md`.** Adds only two standalone files (`output-styles/adhd.md`, `rules/ponytail-ultra.md`).
- **One-key text splice on `settings.json`.** Patches only the `"outputStyle"` entry instead of reserializing the file—indentation, key order, Unicode characters, and every other setting stay byte-for-byte identical. Rejects malformed JSON or duplicate `"outputStyle"` keys before writing anything.
- **Symlink & permission safe.** Follows a symlinked `settings.json` to patch the target in place (so dotfiles links stay linked), preserves file permissions (e.g., `0600`), checks for concurrent edits before replacing, and stops with manual instructions if the target is read-only (Nix / home-manager).
- **SHA-256 ownership tracking.** Records hashes of installed files in `~/.claude/.work-claude-defaults-state.json`. Never overwrites or deletes unmanaged or locally edited files unless you pass `--force` (which backs them up to `~/.claude/backups/` first).
- **Safe write ordering.** Installs write backups → state → files → `settings.json` last; uninstalls revert `settings.json` first → files → state last.
- **Override & conflict reporting.** `./install status` checks project `.claude/settings.json`, `.claude/settings.local.json` (including main checkout root in worktrees), local managed settings files, and duplicate `ponytail` / `i-have-adhd` entries in `enabledPlugins`.
- Supports custom config dirs via `CLAUDE_CONFIG_DIR` or `--claude-dir <path>`.

## Manual install (no Python / no scripts)

1. Copy `output-styles/adhd.md` → `~/.claude/output-styles/adhd.md`
2. Copy `rules/ponytail-ultra.md` → `~/.claude/rules/ponytail-ultra.md`
3. Add `"outputStyle": "adhd"` to `~/.claude/settings.json`
4. Restart Claude Code

## Turning it off

- **Current conversation only** (may not survive compaction): say `stop adhd mode`, `stop ponytail` (or `ponytail full` / `ponytail lite`), or `normal mode`.
- **Current project (persists in `.claude/settings.local.json`)**: run `/output-style Default` inside Claude Code.
- **Machine-wide revert**: run `./install uninstall` and restart Claude Code.

## Tests & attribution

```sh
./test
```

Prompt rules are adapted from two MIT-licensed projects—see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
