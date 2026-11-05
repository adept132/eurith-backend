# Recovery history release validation — 2026-11-05

Restores presentation recovery from saved legacy repetition/effort data without writing snapshots or guessing physical context. Keeps prior training baseline through a 39-day break and repeated inactivity. Adds no-history, initial-history, returning, inactive and limited-data states plus provenance. Missing API/cache resources no longer claim a history reset. Internal automation remains canonical-only: the HTTP recovery endpoint explicitly requests recovery_view=True; all other callers retain the original default.

Verification:
- 122 focused backend fatigue, legacy/canonical recovery, owner/root/date filtering, repetition/effort and unchanged automation tests passed.
- 5 real PostgreSQL/HTTP integration tests passed on isolated local eurith_recovery_test_20261105, including unchanged saved snapshots, uncertainty serialization and no-history state.
- 103 focused mobile tests passed across 10 suites (recovery copy, real HomeReadinessCard, translations, map colors and home navigation/cache reads). The host showed transient 5-second startup timeouts while full tests and TypeScript ran concurrently; the final isolated run used a 15-second per-test limit and completed in 6.863 seconds overall.
- TypeScript tsc --noEmit passed.
- Independent review findings resolved and re-reviewed: automation isolation, current inactivity age, default-effort disclosure and inclusive 14-day return state. No material findings remained.

Full repository suites are not green. Mobile: 4090 passed, 18 failed tests, 3 pending across 23 failed suites. All 23 suites and all named assertion failures reproduce on the exact prior APK source 4d19a17; no new failing suite/assertion in that comparison. Backend configured full run: 4001 passed, 78 failed, 19 setup errors. Its failure/error names occur in the prior release's known-baseline inventory (one line carried an attached unraisable-warning path; normalize at the final closing parameter bracket). Initial unconfigured bare pytest could not collect 15 modules because Firebase test configuration and TEST_DATABASE_URL were missing; configured run used the pre-existing dedicated local runner. Fresh final focused and isolated HTTP runs cover the final code after review corrections.

Full failure inventories and machine-readable comparisons are retained under D:/Eurith/releases/workout-bugfixes-20261104: recovery-backend-full-configured.log, recovery-backend-failure-inventory.md, recovery-mobile-full-results.json, recovery-mobile-baseline-failures.json and recovery-mobile-failure-comparison.json. This report does not certify a clean full repository suite.

Release authorization: user explicitly requested tests and publication. No migration, native dependency, signing configuration, production feature-flag or historical data change is needed. Backend deployment and OTA availability evidence will be recorded separately.
