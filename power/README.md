# Fly overnight shutdown — active guarded controller

Verified December 2, 2026 at 18:46 UTC: release **v4** of
`stu-ror-power-controller` reports `mode=active` for both existing traders.
The controller runs on one shared CPU / 256 MB machine `86d2e2fe624338` in ORD,
with restart policy `always`, HTTP autostop disabled, and a passing `/health`
check. Source revision: `165099827ec9ea6181a4d44a9cc2ec0556d51dda` on
`codex/fly-power-controller`. Activation deployment: **2427378**.

This verifies activation, not a completed overnight cycle. Both traders are
currently running during market hours. The first safe after-close commissioning
stop/start and the first morning wake have **not yet occurred**.

TeamROR currently remains blocked by an existing worker error, incomplete or
missing reference sessions, and absent `core-reference-orders.json`. The probe
now reports the missing filename and still retrieves fresh broker/calendar
checks. It does not fabricate the missing journal or bypass recovery checks.
Enceladus currently reports the expected active-session/journal-change blocks.
No claim of a guaranteed sub-$20 invoice or completed trader recovery is made.

| Bot | Existing machine | Verified running size | Resource decision |
| --- | --- | --- | --- |
| Enceladus (`stu-enceladus-s2-paper`) | `d8952d5a152768` | 1 performance CPU, 2 GB | Reduced from 2 performance CPUs / 4 GB through the dashboard on December 2. |
| TeamROR / SPY Core (`wispy-song-231`) | `8d9625df215e98` | 1 shared CPU, 512 MB | Retained: Grafana reported about 362 MiB used, including about 320 MiB user-space memory. A 256 MB allocation is too small. |

## Schedule and safety behavior

Both bots use one hour before the exchange opens through at least 30 minutes
after it closes: normally **05:30–13:30 America/Los_Angeles**. Alpaca's paper
calendar and clock supply holidays, early closes, weekends, and daylight saving
transitions. No weekday-only UTC cron is used.

The controller runs separately from the two traders on one shared CPU / 256 MB.
It reads broker evidence inside each trader via Fly exec; Alpaca credentials
stay in their existing machines. It requires separate app-scoped Fly deploy
tokens, stored as Fly secrets `ENCELADUS_FLY_TOKEN` and `CORE_FLY_TOKEN`.
Both tokens were created with the user's explicit approval and installed as
Fly secrets. Enceladus expires December 2, 2027 around 18:39 UTC; TeamROR expires
around 18:40 UTC. The unused initial Enceladus token was revoked after the browser
session reset before it could be saved. Neither token is stored in this repo.
The Fly secret `POWER_MODE=active` overrides the source's observe-mode default.

A bot stays on when the broker has a position or open order, the journal changes
during capture, reads fail, or the exchange is in its preparation/trading/closeout
window. Core additionally needs complete reference history and settled reference
orders. Enceladus needs a completed worker session, no persisted exposure or
pending signals/reservations, and a fresh supervisor heartbeat.

Core's earlier reference-recovery work remains a possible stop blocker; see
`../CORE-RECOVERY.md`. A cost target does not override unresolved trading state.

`POWER_MODE=observe` is the committed default. It only audits and logs.
`wake` starts stopped bots when needed but never stops them. `active` also
permits overnight shutdown after a real stop/start check. At the first fresh
eligible shutdown window, it tests the start route against the running machine,
stops it once, immediately starts it, and requires a fresh audit before leaving
it off until the next trading day. Commissioning never runs during a trading
window or with unresolved exposure. One commissioning stop is attempted per
controller boot. A restart loses cached wake deadlines: an already stopped bot
is conservatively started and re-verified. This favors availability over savings
after an uncertain restart.

## Activation from an environment with working Fly access

Do not merely stop a trader and assume a future ChatGPT task will wake it.

1. Preserve the Enceladus audit history and apply the already prepared resource
   manifest patch in its canonical repository. Its local `fly.toml` still says
   2 CPUs / 4 GB and could undo the dashboard resize on a later deployment.
   Complete its required strategy-audit entry and verification before deployment.
2. Check fresh machine IDs, deployed images, journals, and the read-only probes
   against both actual machines. The remote exec API response and Enceladus SQLite schema were verified through
   successful live probes. Core's missing virtual-order journal remains an
   explicit stop blocker; errors deliberately keep power on.
3. Create the separate `stu-ror-power-controller` app in the existing personal
   organization, provision one short-lived app-scoped deploy token for each bot,
   and import those two tokens as secrets without printing or saving them in git.
4. From the repository root, deploy only the controller:

   ```sh
   fly deploy --config power/fly.toml --ha=false
   ```

   Confirm exactly one shared-CPU 256 MB controller with restart policy `always`.
   Its only HTTP endpoint is a read-only `/health` heartbeat returning a boolean;
   it exposes no account data or controls. The configuration starts in observe mode.
   Check that both apps produce fresh, valid probe results. This deployment
   must not redeploy either trading image or alter its persistent volume.
5. Set `POWER_MODE=active` for the controller after both probes are verified.
   Its guarded commissioning cycle runs separately for each bot at the first
   eligible shutdown window. Observe the stop/start and `wake_verified` event;
   a blocked bot stays on. The first after-close cycle and next-morning startup
   remain pending until their times actually arrive.
6. Verify the subsequent scheduled stop, retained volume, logged next wake time,
   and the first real morning startup and feed readiness before treating the
   schedule as operational. Review actual billable usage afterward.

Rollback: change the controller to `wake` mode, explicitly start both existing
machines, and verify the workers. Do not delete machines or volumes. If reducing
Enceladus to one performance CPU causes sustained saturation or stale feeds,
restore its prior performance 2 CPU / 4 GB allocation and record that change.

## Validation and limits

Fourteen controller/probe tests and nine existing Core power-policy tests pass.
They cover holiday/early-close/DST timing, pending exposure, stale evidence,
journal races, cold controller restarts, an uncertain stop response, and the
requirement to verify an external wake before stopping. The generated read-only
probe command is compressed and below 16 KiB. No API secrets appear in logs.

The broader unchanged Core test suite could not run in the currently available
Python environments because `requests` and `msgpack` were missing. The controller deployment, scoped-token access, live read-only probes, and
active-mode logs were verified. Real stop/start and next-day wake validation
remain pending until an eligible close and the following trading session.
The controller is a single always-running service, not an availability guarantee;
Fly API outages or expired credentials can delay wake-up. Errors are logged and
retried. No billing cap or guarantee of a sub-$20 invoice has been installed.

Official API references used during preparation:

- https://docs.fly.io/machines/api/machines-resource
- https://github.com/superfly/fly-go/blob/main/machine_types.go

Run the local targeted checks from the repository root:

```sh
python3 -m unittest discover -s power -p 'test_*.py'
python3 -m unittest discover -s core -p 'test_power_policy.py'
```
