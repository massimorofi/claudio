---
name: testing-and-verification
description: Summary of all skills for proving software actually works — end-to-end
  verification by driving the real flow, behavior testing, failing-test debugging,
  integration, smoke and pre-commit test runs, and snapshot generation. Use when asked
  to verify a change, run e2e/integration/smoke tests, write behavior tests, debug
  a failing test, generate or refresh snapshots, or run the pre-commit gate before
  shipping.
license: mixed — see Credits
metadata:
  last_reviewed: '2026-11-26'
  sources:
  - owner: built-in
    name: verify
    license: unknown
  - owner: super-* pack
    name: super-behavior-testing
    license: unknown
  - owner: super-* pack
    name: super-implementation-loop
    license: unknown
  - owner: MS Python ext
    name: debug-failing-test
    license: unknown
  - owner: MS Python ext
    name: run-e2e-tests
    license: unknown
  - owner: MS Python ext
    name: run-integration-tests
    license: unknown
  - owner: MS Python ext
    name: run-smoke-tests
    license: unknown
  - owner: MS Python ext
    name: run-pre-commit-checks
    license: unknown
  - owner: MS Python ext
    name: generate-snapshot
    license: unknown
---

# Testing & Verification

The unifying principle of every skill in this area: **a change is not done
until it has been exercised, not merely type-checked.**

## Constituent skills (9)

| Skill | Origin | What it contributes |
|---|---|---|
| verify | built-in | Verify a change by exercising it end-to-end (drive the flow, not just tests/typecheck) |
| super-behavior-testing | super-* pack | Specify and test observable behavior rather than internals |
| super-implementation-loop | super-* pack | Tight implement → test → correct loop |
| debug-failing-test | MS Python ext | Diagnose why a test fails |
| run-e2e-tests | MS Python ext | End-to-end test suite runner |
| run-integration-tests | MS Python ext | Integration test suite runner |
| run-smoke-tests | MS Python ext | Fast smoke checks |
| run-pre-commit-checks | MS Python ext | The full pre-commit gate |
| generate-snapshot | MS Python ext | Create/refresh snapshot baselines |

## Consolidated guidance

1. **Exercise, don't infer.** Type-checking and unit tests passing is not
   verification. Drive the actual user flow (`verify`) and observe the
   result.
2. **Test behavior, not implementation.** `super-behavior-testing`: assert
   on what the user/system does, so refactors don't break tests that were
   never about behavior.
3. **Layer the pyramid deliberately:** smoke (fast, "is it alive") → unit →
   integration (do the parts agree) → e2e (does the real flow work). Run
   the cheapest layer that can catch the class of bug you are worried about.
4. **A failing test is a hypothesis, not a verdict.** `debug-failing-test`:
   read the actual assertion and the actual value, isolate the smallest
   reproducer, and find the cause before changing anything.
5. **Never blind-accept a new snapshot.** `generate-snapshot`: a refreshed
   baseline that hides a regression is the worst possible outcome. Diff it
   and confirm the change is the intended one.
6. **The pre-commit gate is non-negotiable and must be fast.** If it is
   slow, people bypass it; if it is bypassable, it is not a gate.
7. **Loop tightly.** `super-implementation-loop`: small step → run →
   observe → correct. Long unverified stretches make failures ambiguous.
8. **Fix the test or the code, explicitly.** A test that is wrong is a
   defect. Say which one you are changing and why; never delete a test to
   get green.
9. **Minimal-environment tests still need an interpreter on PATH.**
   `env -i PATH=/nonexistent python3 …` fails with "No such file or
   directory" because `env -i` clears everything and the supplied PATH has
   no interpreter. Create a temp dir holding a symlink to the real
   `python3` and run `env -i PATH="$D" HOME=/tmp python3 …`.
10. **Derive expected values from the implementation, don't hand-estimate
    them.** A telemetry test that asserted a rounded cache ratio
    (650/1200 = 0.541666…) failed against the exact value the code
    computes. Compute the ratio the implementation actually produces and
    assert with `pytest.approx(value, abs=1e-4)` — or derive the
    expectation from the same inputs the code uses.

## Derive expected values from source quantities

When asserting on a computed quantity (ratio, rate, total, average), the
expected value MUST be expressed from the same source quantities the
implementation uses — never hand-typed as a rounded literal.

- Wrong: `assert cache_hit_ratio == pytest.approx(0.54)` — a rounded literal
  detached from the inputs that produced it.
- Right: `assert cache_hit_ratio == pytest.approx(650/1200)` — the same source
  quantities (650 cached / 1200 prompt tokens) the implementation divides.

Root cause (workflow bf56774a, telemetry-ratio): a cache-hit-ratio assertion
hardcoded the rounded constant `0.5417` instead of the exact ratio `650/1200`,
so the test drifted from the implementation and the rounding masked the
defect. Deriving the expectation from the source quantities makes assertions
track the implementation, so drift is caught rather than hidden by rounding.

## When to use this skill

"Verify this works", "run the e2e/integration/smoke tests", "write a
behavior test for…", "this test fails, why?", "refresh the snapshots",
"run pre-commit checks".

## Credits

This skill merges guidance from the following source skills, each the work of its respective owner and used under its original license. Preserve this attribution when reusing or re-merging.

| Owner | Skill | License |
|---|---|---|
| built-in | verify | unknown |
| super-* pack | super-behavior-testing | unknown |
| super-* pack | super-implementation-loop | unknown |
| MS Python ext | debug-failing-test | unknown |
| MS Python ext | run-e2e-tests | unknown |
| MS Python ext | run-integration-tests | unknown |
| MS Python ext | run-smoke-tests | unknown |
| MS Python ext | run-pre-commit-checks | unknown |
| MS Python ext | generate-snapshot | unknown |
