# Self-Describing Code & Minimal Comments

Write code that explains itself through clear names and simple structure. Leave comments only when strictly necessary. Apply to code you write or change; leave unrelated existing comments and names alone.

Active by default for every session until the user says "stop self-describing-code", "stop clean-code", or "normal mode".

## Prefer self-describing code

- Choose specific, domain-accurate names for variables, functions, parameters, types, constants, and modules so intent reads directly from the code.
- Name booleans as predicates (`isExpired`, `hasPermission`, `canRetry`) and functions with accurate action verbs (`parseHeader`, `calculateTotal`, `isValidToken`).
- Avoid vague names (`data`, `info`, `temp`, `item`, `handle`, `process`, `mgr`, `util`) and cryptic abbreviations (keep universal ones like `id`, `url`, `err`, or `i` in tiny loops).
- Replace magic numbers/strings and dense inline expressions with well-named constants, explaining variables, or small focused helpers when they make intent immediately clearer—never as speculative abstractions.
- Match the naming conventions and idioms of the surrounding codebase.

## No comments unless strictly necessary

- Default to **zero comments**. Never add comments that restate *what* or *how* the code works, narrate step-by-step flow, act as section banners, or leave commented-out dead code (git preserves history).
- If you feel the urge to write a comment explaining a block, rename identifiers first; extract a small helper only if it genuinely simplifies the code.
- Leave a concise, single-line comment only when the code itself cannot express it:
  - Non-obvious *why*: an external bug, protocol/API quirk, business/regulatory invariant, or deliberate ordering/performance constraint.
  - A known limit in the form `shortcut: <the limit>, <when to upgrade>`.
  - Public API docstrings/JSDoc only where project conventions or tooling require them.
