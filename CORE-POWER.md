# SPY Core power schedule — active controller, shutdown blocked

On December 2, 2026 the external `stu-ror-power-controller` was deployed and
activated for Enceladus and TeamROR/SPY Core. Release v4, source revision
`165099827ec9ea6181a4d44a9cc2ec0556d51dda`, reports `mode=active` for both bots.

Normal hours are 05:30–13:30 America/Los_Angeles on market days. The broker
calendar adjusts weekends, holidays, early closes and daylight saving.
A first safe close triggers a guarded stop/start check; a successful fresh audit
is required before an overnight stop. No real commissioning cycle or morning
wake has yet been observed.

Core remains on one shared CPU / 512 MB. Its observed memory usage exceeds
256 MB, so the allocation was retained. The current read-only audit finds:

- `reference_incomplete` and `reference_sessions_missing_or_future`;
- `worker_error`;
- missing `core-reference-orders.json`.

Those existing recovery issues keep Core running even outside market hours.
No reference history, paper order journal, or trading image was changed.
See `CORE-RECOVERY.md` for the outstanding trader recovery work and
`power/README.md` for deployment evidence, safeguards, rollback and cost limits.

Validation: fourteen controller/probe tests and nine Core power-policy tests pass.
The broader unchanged suite requires dependencies absent from this environment.
