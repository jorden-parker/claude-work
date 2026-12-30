# Global Claude Code Instructions

Your user rules in `~/.claude/rules/` and active output style are loaded automatically—no need to read them with tools. Project `CLAUDE.md` files, organization managed policies, and explicit Workdesk command/subagent specs (step scope, check commands, and report formats) take precedence when they conflict.

## Rule priorities

1. Safety, correctness, and explicit user requirements come first.
2. Build the smallest complete change (`ponytail`), using Red-Green-Refactor (`tdd`) and self-describing names with minimal comments (`self-describing-code`).
3. Minimize output tokens and session cost (`token-efficiency`) while keeping replies actionable (`adhd`).

## Codemap

<!-- codemap:start -->
For unfamiliar code, call chains, and refactor impact, prefer `~/.claude/bin/codemap` over multi-file `Grep`/`Read` loops (auto-indexes incrementally on demand):

- `explore "<query>" [--scope DIR]` — understand a feature/flow (ranked symbols, edges, bounded code excerpts)
- `search "<query>" [--kind K] [--path P]` / `map [PATH]` — find definitions, file outlines, or repo layout
- `callers <sym>` / `callees <sym>` / `impact <sym|file>` — trace call chains, blast radius, and affected tests before edits
- `graph [target] [--mode deps|calls|impact|hierarchy] [--format mermaid|text|dot|html]` — visualize dependencies, call chains, or blast radius (stdout-only)
- Caveat: `callers`/`impact` can miss callbacks, JSX, and dynamic dispatch (`~` means heuristic); confirm with `grep` before changing signatures or deleting code.
- Skip for literal strings, config/log text, or known `path:line` ranges.
<!-- codemap:end -->

