# Plan: Fleet drain notification for notifier-ng

Date: 2026-09-02
Status: IMPLEMENTED 2026-09-02 — see "Implementation notes" at the bottom.
Decisions locked with Don:
- Drain event fires only when ≥2 tasked agents exist (a single idle agent is normal, not actionable).
- Waiting (clarification-prompted) agents count as idle in the ratio AND ping individually.

## Goal

Replace per-agent idle pings with a fleet-level signal: notify once when
enough agents have drained (idle ratio ≥ threshold) that Don's attention is
the bottleneck, plus immediate per-agent pings for Waiting (clarification)
and Error/Stopped states. Eliminates alert fatigue from one-idle-agent
pings while preserving the two things worth walking upstairs for.

## Current context / assumptions

Repo: `/home/common/projects/noitifier-ng` (branch main, clean at 2f9fdc0).

What exists today:
- `notifier_ng.py` — single-shot core. NDJSON in, validate → redact →
  dedupe (durable, `~/.local/state/notifier-ng/state.json`, 2131 subjects
  lifetime) → optional summarizer → ntfy/HA POST. `STATES = {active, idle,
  stopped, error}`, `NOTIFY_STATES = {idle, stopped, error}`, modes
  `event|snapshot`. Delivery requires consecutive identical emissions
  (prime-then-deliver) for snapshot-mode records without `event_id`.
- `plugins/nzm.py` — NZM adapter (frozen V9 contract). Consumes
  `nzm robot snapshot` (registry lifecycle truth: agent statuses Idle /
  Busy / Waiting / Error / Unknown / Stopped; session statuses running /
  stopped) and `nzm activity snapshot` (probe evidence), joins on
  `<session>:<label>` subject, emits per-subject snapshot records.
  Per-agent hysteresis in `nzm-activity.json` (quiet clock, default 900s).
  Transport: systemd user timer `notifier-ng-nzm.timer` fires **every
  minute**. Current fleet is empty (`sessions: []`) — NZM is not the spam
  source; codex/hermes hooks are, but this plan targets the NZM path
  because it is the substrate with fleet truth.
- Transports config: single ntfy topic `dndll-notifier-ng`,
  `include_message_text: true`, summarizer with `states: ["idle"]`.

Key architectural facts that shape the design:
- The core has no per-state transport routing and no aggregation; it is
  deliberately single-shot. Fleet logic therefore belongs in the NZM
  plugin (which already has state + flock + edge-trigger machinery), not
  the core.
- Snapshot-mode records without `event_id` need consecutive identical
  emissions before first delivery, and re-emission while persisting. The
  fleet record must follow this protocol or it will never deliver.
- `notification_text` renders `"<subject> is <state>"` when
  `include_message_text` is false / no message; the fleet record should
  carry a `message` field so the push reads like a status line, not
  "fleet:drain is idle".

## Proposed approach

All changes in `plugins/nzm.py`. No core changes, no new timers, no new
state files — the fleet tracker rides the existing per-minute run, the
existing flock, and the existing `nzm-activity.json`.

### 1. Fleet drain tracker (new)

Each run, before/after the per-agent loop:

- Compute over agents in **running** sessions only:
  - `tasked = [agents with status in {Idle, Busy, Waiting}]`
  - `idle_count = |{status in {Idle, Waiting}}|` (Waiting counts as idle,
    per decision)
  - `busy = |{status == Busy}|`
  - `ratio = (idle_count + busy == 0) ? undefined : idle_count / (idle_count + busy)`
- Gate: fire only when `len(tasked) >= NZM_DRAIN_MIN_AGENTS` (default 2).
  With 0 or 1 tasked agents, the fleet state is "undrained"/baseline and
  any existing fired state re-arms (see below).
- Crossing semantics (edge-triggered, stored under a new `"fleet"` key in
  the state file: `{"fired": true|false, "since": iso|null}`):
  - `fired == false` and `ratio >= NZM_DRAIN_RATIO` (default 0.7) →
    emit ONE record, set `fired: true`.
  - `fired == true` and `ratio < threshold` → re-arm: set `fired: false`,
    emit nothing (the re-tasking itself is not a notification).
  - While `fired == true`, re-emit the identical drain record every run
    (prime-then-deliver contract; core dedups after first delivery).
- Record shape (fits existing schema, no core changes):
  ```json
  {
    "version": 1, "source": "nzm", "subject": "fleet:drain",
    "state": "idle", "mode": "snapshot",
    "title": "Fleet drained",
    "message": "7/8 agents idle — time to prompt them along",
    "metadata": {"idle": 7, "busy": 1, "waiting": 2, "total": 8,
                 "ratio": 0.875, "threshold": 0.7,
                 "idle_labels": ["..."], "generated_at": "..."}
  }
  ```
  Note: `title`/`message` are already accepted event keys (EVENT_KEYS).
  Edge cases: `ratio` field omitted when undefined; labels truncated to
  the first ~10 then "+N more" to keep the push sane.
- Config via env (matches existing `NZM_QUIET_SECONDS` pattern):
  - `NZM_DRAIN_RATIO` (float 0.0–1.0, default 0.7)
  - `NZM_DRAIN_MIN_AGENTS` (int ≥1, default 2)
  Both parsed with the same die-on-garbage discipline as
  `quiet_seconds_from_env`.

### 2. Waiting = immediate per-agent attention event (new)

In the per-agent loop, before the probe/quiet logic:

- `session_status == "running"` and `robot_status == "Waiting"` →
  emit `record(subject, "idle", ...)` with metadata
  `{"signal": "awaiting_clarification", ...}` and persist
  `emitted: "waiting"`.
- Transition out of Waiting (screen changes → active, or lifecycle
  stopped/error) re-arms via existing paths; the existing "emitted != X"
  edge checks make the waiting→active transition silent (correct: the
  agent got its answer).
- Re-emitted every run while Waiting persists (same prime-then-deliver
  contract as stopped/error today).

### 3. Ratio composition (decision-encoded)

Fleet ratio counts `Idle + Waiting` as idle over `Idle + Busy + Waiting`.
Error/Stopped agents are excluded from the denominator — they already
have their own notification path and are not "tasked" in the actionable
sense.

### 4. What does NOT change

- Per-agent quiet-clock idleness, active rearm, stopped/error records:
  unchanged.
- Codex/Hermes/Covey/Zellij plugins: unchanged in this plan (they are the
  historical spam sources; if fatigue persists after this lands, a
  follow-up could add a `states` filter for transports in the core or
  point codex hooks at a silent ntfy topic — deliberately out of scope).
- Core, installer, timers: unchanged.

## Step-by-step plan

1. Add `NZM_DRAIN_RATIO_DEFAULT = 0.7`, `NZM_DRAIN_MIN_AGENTS_DEFAULT = 2`
   constants and `drain_config_from_env()` parser (die on garbage, same
   style as `quiet_seconds_from_env`).
2. Extend `read_state` validation: state file may carry a `"fleet"` key
   (`{"fired": bool, "since": str|null}`); old files without it are
   treated as `{"fired": false}` (backward compatible, no migration).
3. Add `fleet_record(idle_count, busy_count, waiting_count, labels,
   generated_at)` building the record in §1's shape.
4. In `main()`, after `robot_index`/before or after the per-agent loop:
   compute the drain decision, emit at most one fleet record, persist
   fleet state inside the existing locked section and include it in the
   same atomic `write_state`.
5. In the per-agent loop, add the Waiting branch (before probe handling;
   Waiting overrides quiet calculus since clarification > idleness signal).
6. Update the module docstring (it is the contract doc) with the two new
   emission rules and the new env vars.
7. Extend `test_notifier_ng.py`-style coverage: new tests for (a) drain
   fires at ≥ threshold with ≥2 tasked, (b) does not fire with 1 tasked
   agent, (c) edge-trigger: no duplicate while fired, (d) re-arm below
   threshold then re-fire, (e) Waiting counts as idle in ratio, (f)
   Waiting emits its own per-agent record, (g) old state file without
   `fleet` key loads clean, (h) env var parsing incl. garbage rejection.

## Files likely to change

- `plugins/nzm.py` (all logic; ~120 lines including docstring)
- `test_notifier_ng.py` or a new `test_nzm_drain.py` (tests)
- `README.md` — Source plugins / NZM section: document the two new
  emissions and env vars.

## Tests / validation

- Unit: the eight cases in step 7, driven by canned robot/activity
  snapshot JSON through the plugin's pure functions (refactor decision
  logic into testable functions rather than testing through `main`).
- Integration (manual, current empty fleet): run
  `notifier_ng.py source plugins/nzm.py` — expect empty output, exit 0,
  state file gains `"fired": false` fleet entry or no-op.
- Simulated fleet: craft a robot snapshot with 2 Busy + 1 Idle +
  1 Waiting (ratio 0.5 → below 0.7, expect only the Waiting record),
  then 3 Idle + 1 Busy (ratio 0.75, ≥2 tasked → expect fleet record on
  first crossing).
- Live: `systemctl --user restart notifier-ng-nzm.timer` unaffected;
  timer cadence unchanged. Observe one real drain cycle before tuning
  the threshold.

## Risks, tradeoffs, and open questions

- **Ratio vs. count semantics.** A ratio can fire on a small fleet (2/3
  idle = 0.67 → no; 3/4 = 0.75 → yes). With the ≥2 floor this is
  probably right, but if tiny sessions produce noise pings, consider a
  larger `NZM_DRAIN_MIN_AGENTS` at runtime — config, not code.
- **Empty fleet.** Zero tasked agents → no record, fleet state stays
  unarmed. If Don runs fully-unattended nights, "all agents finished"
  is currently invisible; deliberately not solved here (different event:
  fleet empty, not drained). Open question: does he want a
  "fleet drained to zero" ping?
- **Codex/Hermes pings still fire per-session.** This plan fixes the NZM
  path only. If the fatigue experience is dominated by codex idle pings
  (2,131 lifetime subjects suggest yes), a follow-up plan should route
  codex `idle` to a silent topic or add core transport-state filtering.
  Recommend explicitly asking Don post-deployment: "is the remaining
  fatigue from the NZM path or the codex path?"
- **One-minute timer granularity.** Drain crossing detection is only as
  fresh as the timer. Fine for "go upstairs" semantics.
- **Double-ping on drain + waiting.** A fleet crossing threshold while an
  agent is Waiting yields two pushes (fleet + per-agent). Accepted per
  decisions; both are actionable. Metadata distinguishes them.
- **Frozen V9 contract.** The plugin's docstring says "frozen V9
  contract" for the nzm→plugin wire schemas; we are changing only the
  plugin→core emission surface, not the V9 schemas, but the docstring
  update must be careful not to imply schema changes.

## Verification of decisions (recorded 2026-09-02)

- "Fires from 2+ tasked agents (any single idle agent is normal)" —
  Don, clarify tool.
- "Count Waiting as idle (drain + individual ping)" — Don, clarify tool.
- 0.7 threshold: Don's arbitrary number, made configurable via env with
  0.7 default; tuning is a config change, not a code change.

## Implementation notes (2026-09-02)

Implemented in plugins/nzm.py + test_nzm_drain.py (21 tests) + README NZM
section. Deviations/additions beyond the plan text:

- Silent `active` re-arm record on fleet re-arm is REQUIRED, not optional:
  without it the second crossing's idle fingerprint (`idle\0`, no
  event_id) equals the already-delivered one and the core skips the send.
- `STATE_EMITTED` gained "waiting" (per-agent Waiting persistence); omitting
  it made the next run's read_state reject the state file.
- Waiting persistence reuses the agent's existing hash_seen_at when present
  so a waiting→idle→waiting bounce does not reset the quiet clock.
- Two pre-existing tests asserted the exact state-file JSON; both updated
  for the new deterministic `fleet` key.
- Verified: 153 suite tests OK (1 pre-existing skip), 21 drain tests OK,
  live empty-fleet run exits 0 twice with fleet state persisted.
