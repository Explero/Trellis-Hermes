# Project Constraints

## Fixed Boundaries

- In-scope and out-of-scope areas:
- Compatibility or API requirements:
- Files, services, data, or platforms that must not change:

## Research And Operational Constraints

- Dataset, split, metric, baseline, or reproducibility requirements:
- Resource, runtime, security, privacy, or approval constraints:

## Decision Rules

- Changes that require a focused grill or human approval:
- Conditions that block execution or closure:

## Fix And Release Integrity

- Do not call a defect resolved only because its focused tests pass. A completed fix requires root-cause coverage, boundary and negative tests, the authoritative host/platform contract when integration behavior is involved, and a clean installed-project smoke test when packaging or updates are affected.
- Changes to hooks, permissions, task state, closure, platform adapters, or update behavior must check the full interaction surface: runtime behavior, state and audit records, compatibility and migration, packaged templates, documentation, and real host behavior.
- Finish implementation and deterministic preflight before requesting one independent release review. A high-severity finding blocks release; after correction, run a targeted confirmation of the changed risk.
- `Tests passed`, `review passed`, and `release ready` are separate claims and must not be substituted for one another.
- A release-review finding counts as a defect only when it names a frozen project invariant, gives a reproducible path, and explains user impact. A new design preference is a follow-up proposal, not a defect in the current release.
- Dispatch lifecycle changes must be checked against the complete state-by-event matrix, including retries, delayed results, stale plans, terminal states, and recovery of already stored results.
- Platform hooks and the shared Hermes runtime form one versioned compatibility group. Skipping a required member leaves the update incomplete and must not advance the installed version.

## Public User Journey Integrity

- A documented workflow is usable only when a freshly initialized or updated project can complete it using public commands and fields emitted by those commands.
- The canonical dispatch journey is `create -> run -> spawn -> bounded read/write -> result -> apply`; closure changes also require the public audit and close path.
- Journey tests must not derive hidden job names, bindings, revisions, or launch inputs with internal helpers. Fixtures may prepare the environment, but every runtime input a user needs must come from public output.
- Packaging or update changes require a smoke test against the built or packed artifact. Source-template tests do not prove the installed user journey.

## Test Oracle Independence

- Internal unit tests may call private helpers. Public-contract and user-journey tests must exercise the real public consumer path and must not use the implementation under test to calculate expected values.
- Record four verification layers separately: internal logic, installed-project smoke, real host contract, and release readiness. Passing one layer does not imply another passed.
- Test fixtures must not have more runtime knowledge than a user. State files may be inspected for assertions only after the public action completes.
- A hook-output claim is valid only when the authoritative host documents the field and a supported real host consumes it. Hermes must reject a host below the recorded minimum version instead of treating hook JSON generation as proof of enforcement.

## Compatibility Receipt Semantics

- User customization is not template lag. The stored template hash is the receipt for the previously accepted template baseline.
- A skipped compatibility member blocks version advancement only when its stored baseline differs from the current release template, or when the baseline is missing and compatibility cannot be established.
- A resolved compatibility group advances the installed version only after all required members are updated or proven current. Host hook changes must also report the required restart or approval step.

## Review Convergence

- Freeze the affected public invariants and acceptance paths before implementation. Review findings must name an invariant, a reproducible path, and user impact.
- Run one independent release review after implementation and deterministic verification. Fix blocking findings, then run one targeted confirmation of those findings and their changed surface.
- New preferences without a demonstrated invariant breach belong to a later task. Release readiness requires all required verification layers, compatibility checks, packaging checks, and the independent review result.
