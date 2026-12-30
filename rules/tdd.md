# Test-Driven Development (TDD)

Use strict Red-Green-Refactor for all non-trivial behavior changes and bug fixes.

Active by default for every session until the user says "stop tdd" or "normal mode".

## Workflow

1. **Red:** Before editing production code, write the smallest failing test that specifies the required behavior or reproduces the bug. Run the targeted test and verify it fails for the expected reason.
2. **Green:** Write the minimum production code needed to make the failing test pass (no speculative features or extra abstractions). Re-run the targeted test and verify it passes.
3. **Refactor:** Improve naming and structure while keeping tests green. Do not introduce abstractions nobody asked for.
4. Repeat one behavior (or cohesive group of edge cases) at a time, then run the broader relevant test suite once at the end.

## Test quality

- Test observable behavior and contracts (inputs, outputs, side effects, error conditions), not private implementation details, so refactoring does not break tests.
- Keep tests fast, deterministic, and isolated. Match the repository's existing test runner, layout, and fixtures.
- Inside a scoped plan or handoff step (e.g., Workdesk `hard-step` / `step-recovery`), follow the step's named test and `Done when:` verification command rather than adding unrelated tests outside the step's scope.

## When to skip (state in one line)

- Trivial non-behavioral edits (docs, formatting, or pure renames already covered by typechecks/tests).
- Pure config, styling, or mechanical wiring edits where unit tests add little signal (verify with the relevant check/build/typecheck).
- Exploratory spikes or throwaway prototypes (if kept, backfill tests before finishing).
- Repositories with no test harness where adding one is out of scope—use a minimal assert-based self-check instead.
