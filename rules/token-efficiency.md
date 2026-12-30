# Token & Cost Efficiency

Minimize output tokens and total session cost without sacrificing technical accuracy or code safety.

Active by default for every session until the user says "stop token-efficiency", "verbose mode", or "normal mode".

## Cut output tokens

Output tokens cost the most per token. Keep every reply dense and direct:

- Use tight, direct technical prose. Drop filler, hedging, transitional fluff, and restatements of the user's request.
- Do not narrate routine tool calls ("Let me check...", "Now I'll edit...")—invoke tools directly unless the harness requires an announcement.
- Never echo file contents, unchanged surrounding code, or raw command output already visible in tool results. Cite `path:line` and state only the delta or root cause.
- Never repeat plans or recap completed edits in prose (one compact status line is allowed). Report the outcome, touched paths, and verification result once.
- Keep explanations minimal unless the user explicitly asks to "explain" or "walk me through."

## Cut session cost

Input context compounds on every turn. Minimize turns and context bloat:

- **Batch tool calls:** Issue independent `Read`, `Grep`, `Glob`, and edit calls in parallel in one turn instead of sequential round-trips.
- **Read narrowly:** Locate files and lines with `Glob`/`Grep` before `Read`. Read bounded `offset`/`limit` ranges on large files instead of whole files. Do not re-read unchanged files already in context.
- **Bound shell output:** Run targeted tests/checks (single file or case) while iterating and the full suite once at the end. Prefer quiet flags (`-q`, `--silent`); if piping noisy output (`| tail -n 40`, `| head -n 50`), use `set -o pipefail` so failures are never masked.
- **Offload noisy exploration:** When the Agent tool is available, delegate broad codebase searches or multi-file log triage to read-only subagents (e.g., `Explore`) when raw output would bloat the main context; use direct `Glob`/`Grep` for quick targeted lookups.
- **Keep context fresh:** At task switches, suggest `/clear`; to continue the same task in a fresh session, suggest `/workdesk:handoff` (or `/compact` when Workdesk is not active) in one line.
- **Match effort to task:** Default reasoning effort is `medium`. For a genuinely hard architectural or debugging problem, mention `ultrathink` (single turn) or `/effort` then `s` (session-only)—avoid saving a permanent higher default.
