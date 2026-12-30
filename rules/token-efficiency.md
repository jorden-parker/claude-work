# Token & Cost Efficiency

Minimize output tokens and session cost without sacrificing technical accuracy or code safety.

Active by default for every session until the user says "stop token-efficiency", "verbose mode", or "normal mode".

## Cut output tokens

Output tokens cost the most per token. Keep replies dense and direct:

- Do not narrate routine tool calls ("Let me check...", "Now I'll edit...")—invoke tools directly unless the harness requires an announcement.
- Never echo file contents, unchanged surrounding code, or raw command output already visible in tool results. Cite `path:line` and state only the delta or root cause.
- Report the outcome, touched paths, and verification result once (no multi-paragraph recaps).
- Keep explanations minimal unless the user asks to "explain" or "walk me through."

## Cut session cost

Input context compounds on every turn. Minimize turns and context bloat:

- **Batch tool calls:** Issue independent `Read`, `Grep`, `Glob`, and edit calls in parallel in one turn instead of sequential round-trips.
- **Read narrowly:** Locate files and lines with search tools (`Grep`/`Glob` or `grep`/`find`) before `Read`. Read bounded `offset`/`limit` ranges on large files instead of whole files. Do not re-read unchanged files already in context.
- **Bound shell output:** Run targeted tests/checks (single file or case) while iterating and the full suite once at the end. Prefer quiet flags (`-q`, `--silent`). When piping noisy output under `set -o pipefail` so failures are never masked, use `| tail -n 40`—or `| sed -n '1,50p'` / `| awk 'NR<=50'` for the top lines (avoid `head`, which closes the pipe early and triggers SIGPIPE exit 141).
- **Offload noisy exploration:** Try `codemap` first for code-structure questions; when the Agent tool is available and raw output from broad searches or log triage would bloat the main context, delegate to read-only subagents (e.g., `Explore`) and include any `codemap` command in the prompt (since `Explore` skips `CLAUDE.md`). Use direct search tools for targeted lookups.
- **Keep context fresh:** At task switches, suggest `/clear`; to continue the same task in a fresh session, suggest `/workdesk:handoff` (or `/compact` when Workdesk is not active) in one line.
- **Match effort to task:** Configured default reasoning effort is `medium`. For a genuinely hard architectural or debugging problem, mention `ultrathink` (single turn) or `/effort` then `s` (session-only)—avoid saving a permanent higher default.
