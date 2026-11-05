# Recovery history implementation plan

> For agentic workers: use superpowers:executing-plans; follow TDD and request one final review.

**Goal:** restore recovery estimates for saved history and disclose post-break and unavailable states.
**Architecture:** read-only AU observations and explicit lifecycle metadata beside unchanged mechanical/regional automation contracts.
**Tech Stack:** Python/SQLAlchemy/Pydantic, React Native/TypeScript, Expo EAS Update.
**Spec:** ../specs/2026-11-05-recovery-history-design.md

## Global constraints
- No historical snapshot rewrites, migration, native or credential changes.
- 35-day current decay window; 14-day initial history and post-break explanatory period.
- Preserve owner/date/working-root filters and deload comparability guards.
- RU/EN copy; no generic history message for missing/failed resources.

## Review focus
- Missing legacy repetitions versus zero, absent effort, negative/nonfinite quantities.
- A 39-day break with mature legacy history and a new Nov 3 workout.
- Canonical and legacy histories, first-time accounts, partial coverage and owner isolation.
- Baseline time selection, future records, rest decay and per-muscle last-load age.
- OTA compatibility for old/new binaries and additive server fields.

### Task 1: Recovery AU and lifecycle
- [x] Write failing service regressions in tests/test_recovery_history.py and run them.
- [x] Add fatigue/recovery.py pure observations/lifecycle/baseline calculation. Add optional current_value to core.readiness_z preserving existing behavior.
- [x] Attach recovery observations during load_tracking_events without changing shared events/comparability. Add recovery metadata to report/schema/router; use recovery AU in the active presentation calculation.
- [x] Run regression and existing fatigue/readiness suites; commit.

### Task 2: Explicit UI states
- [x] Write failing tests for rendered recovery copy, legacy provenance and resource errors.
- [x] Add API metadata types and shared recovery notice selection. Use it in progress, recovery, home and workout; add translations.
- [x] Run focused Jest, TypeScript and project suite; document baseline failures and commit.

### Task 3: Verify and release
- [x] Fresh source review; resolve material defects and rerun affected tests.
- [ ] Deploy backend with backup and rollback evidence; read-only check the affected account.
- [ ] Export and publish production-direct OTA groups for old and new runtimes; verify CDN and release discovery. Report availability.

## Execution ledger
- Design choices follow the user's explicit fix-and-release request and the preceding production diagnosis; no additional product decision is required.
- Ruling: isolate presentation recovery from shared fatigue comparability so compatibility estimates cannot authorize deload postponement with unknown physical context.

- Review ruling: recovery_view=True is requested only by the user-facing HTTP recovery route; automation retains original canonical-only inputs. Follow-up regressions pass.
