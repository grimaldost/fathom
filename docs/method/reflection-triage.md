# Reflection triage (closing the loop)

This file is a pointer. The template for the reflection-triage step is keel's, and keel's copy is
the source: a copy kept here drifts, and the one this file replaced had missed every step added
to keel's template since 0.8.0.

## Where the template is

- From an installed kit: `keel show reflection-triage`.
- In the keel repository: `src/keel/templates/reflection-triage.md`, which `keel init` copies into
  a project.

## What this repository binds to it

- **Reflection sink:** the pull requests of a series (their descriptions and review threads); see
  [`method-bindings.md`](method-bindings.md).
- **Home of engine items:** `docs/backlog.md`. Anything still open after a triage is recorded
  there, so it travels with the repository.
- **Home of data and campaign items:** a data root's `docs/STATUS.md` (not in this repository).
- **Promotion target for a review finding:** [`review-checklist.md`](review-checklist.md).
