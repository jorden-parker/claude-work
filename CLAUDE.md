# Global Claude Code Instructions

Follow the user rules in `~/.claude/rules/` and the active output style in `~/.claude/output-styles/`. Project `CLAUDE.md` files, organization managed policies, and explicit Workdesk command/subagent specs (step scope, check commands, and report formats) take precedence when they conflict.

## Rule priorities

1. Safety, correctness, and explicit user requirements come first.
2. Build the smallest complete change (`ponytail`), using Red-Green-Refactor (`tdd`) and self-describing names with minimal comments (`self-describing-code`).
3. Minimize output tokens and session cost (`token-efficiency`) while keeping replies actionable (`adhd`).

## CodeGraph

<!-- codegraph:start -->
<!-- Add CodeGraph usage instructions here. ./install preserves everything between these markers across updates. -->
<!-- codegraph:end -->
