# iphone-camera-watcher

Pauses `iphone-control` (daemon + viewer) whenever any app on the iPhone is using
the camera, and starts it again once the camera is released. Nothing is changed on
the iPhone itself: the watcher only *reads* the device log via `idevicesyslog`
(libimobiledevice) and calls the `iphone-control` CLI on the Mac.

Why: while `iphone-control` holds the iOS continuity-display stream, iOS blackens
every camera frame and mutes the mic. If the camera opens first, iOS refuses the
stream and the daemon retries about every 10 s, which can steal the stream
mid-selfie. Stopping the daemon (not just the viewer) boots the launchd job out so
those retries stop too.

Files:

| file | purpose |
| --- | --- |
| `iphone-camera-watcher.py` | the watcher (Python 3.9+ stdlib only, runs with `/usr/bin/python3`) |
| `com.hark.iphone-camera-watcher.plist` | LaunchAgent for your macOS user |
| `test_camera_watcher.py` | unit tests (fixtures + fakes; no real device, no real `iphone-control`) |
| `WATCHER-NOTES.md` | this file (the build notes, as written with the watcher) |

## How it decides

* **Camera held (start)**: `cameracaptured` + `captureSession_transitionToSessionStatus:`
  with `-> Starting Running` or `-> Running`, keyed by `PID:bundle.id` (e.g.
  `769:com.apple.camera`); or the line
  `Remote device control is disallowed as microphone is in use by client`
  (camera opened first, daemon refused) which adds the synthetic key `disallowed`.
* **Cold-start pending start (`pending`, SPEC-SPEED2)**: a session line from
  `cameracaptured` whose client part is `[-1][(null)]` (pid -1 and/or bundle
  `(null)`) and whose transition ends with `-> Starting Running` or `-> Running`
  is a start with key `pending:<session pointer>` (the `0x...` before the `[`,
  e.g. `pending:0x77ca69c000`). It pauses immediately on the same fast path.
  The pending key is dropped ONLY when (a) a later start line for the same
  session pointer names a real client (that real key holds instead), (b) any
  `-> Idle` line for that pointer arrives (then normal release grace), or
  (c) the fallback fires (`fallback_quiet_s` / `max_pause_s`). It is NOT
  dropped by a timer (SPEC-SPEED3 removed the 5 s `intent_confirm_s` expiry:
  in trial T4 the `Starting Running -> Running` line never came, the key was
  dropped after 5 s and the watcher resumed while the Camera app was still
  open). `prewarming:1` lines stay ignored. The LINK_DOWN
  metric for a pending-triggered pause is measured from the first line's phone
  timestamp (only `intent` pauses are re-anchored to the real start).
* **Late intent (SPEC-SPEED2)**: a SpringBoard open request that arrives while a
  real session key is already held (e.g. `... from linkd:188` two seconds after
  a cold start) adds its `intent:` key but does not trigger a second
  PAUSE/RESUME cycle; the key expires or is dropped with the real key.
* **Camera released (end)**: the same session key going `-> Idle` (this also clears
  the synthetic `disallowed` key). A `-> Idle` line with client part
  `[-1][(null)]` clears `pending:<ptr>` and also counts as an end for any real
  key with the same session pointer.
* **Informational only** (logged, never the sole trigger): `setBlackenFramesForContinuityDisplayConnected`
  "Will start/stop blackening frames", `dtremotedisplayd` `MediaStreamStartActionImplementation` /
  `MediaStreamStopActionImplementation`, `IsInputMutedBecauseDeviceIsRemoteControlled(): 1`.
* **Early camera intent (`intent`, SPEC-SPEED)**: a SpringBoard line
  (`SpringBoard...` before the `[`) containing
  `Received request to open "com.apple.camera"` or (`Executing request:` and
  `OpenApplication(sceneID:com.apple.camera-default)`) adds the key
  `intent:com.apple.camera` and pauses immediately, ~128 ms before the
  capture-session start line. Indented continuation lines
  (`    Request: <SBMainWorkspaceTransitionRequest ...`) never produce `intent`.
  Any `start` drops the intent key (the real session key holds instead); if no
  `start` arrives within `intent_confirm_s` (default 5.0) the key is dropped and
  the normal release grace leads to RESUME. Since SPEC-SPEED3 that timeout is
  not applied while a `pending:` key or any real session key is held, so an
  intent + pending pause stays paused until the session goes `-> Idle` or the
  fallback fires. Disable with `early_triggers: false`;
  other apps via `intent_bundles`.
* **Ignored**: clients whose bundle/process contains `continuity`, `biometrickit`,
  `pearl`, or any name in the config `ignore_clients` list; any line mentioning
  `prewarming:1`. Lines with and without the `Dec 28` date prefix both parse.

## State machine

* `held` = set of active session keys. When the first key is added, wait
  `start_debounce_s` (default 0.0) then PAUSE.
* `intent` keys behave like `start` keys for PAUSE, but expire after
  `intent_confirm_s` unless a real `start` confirms them. Since SPEC-SPEED3 the
  timer is skipped while a `pending:` key or a real session key is held.
* `pending:<session pointer>` keys (SPEC-SPEED2) behave like `start` keys for
  PAUSE and have NO timer (SPEC-SPEED3): they are dropped only by a real
  `start` for the same session pointer, an `-> Idle` line for that pointer, or
  the fallback below (so a pending key can never hold a pause forever, but it
  is never timed out while the camera may still be running). Intent keys that
  arrive while a real session key is held are marked late and never schedule
  their own PAUSE; they may still add and drop their own key.
* When `held` becomes empty, wait `release_grace_s` (default 2.0) with no new
  start, then RESUME.
* **Fallback resume**: if paused and no camera line has arrived for
  `fallback_quiet_s` (default 600) **or** the pause exceeds `max_pause_s`
  (default 1800) -> RESUME and log `FALLBACK_RESUME reason=quiet|max_pause`.
* If `idevicesyslog` exits or the phone disconnects: RESUME (fail open) if
  paused, then restart `idevicesyslog` with backoff 2 s, 4 s ... max 30 s.
* On SIGTERM/SIGINT or any unhandled exception: if the watcher paused things,
  RESUME before exiting (signal handler + try/finally).

## PAUSE / RESUME actions

All run as your macOS user, each command with a 30 s timeout. Paths come from config
(default `/Users/YOUR_USER/.local/bin/iphone-control`), so tests inject fakes.

PAUSE (fast path, SPEC-SPEED — the daemon holds the screen-media link, so the
graceful SIGTERM to the daemon is what stops the stream; never SIGKILL):

1. A background **pre-arm thread** refreshes a cache
   `{daemon_pid, daemon_running, viewer_running, checked_at}` every
   `prearm_interval_s` (default 5.0) and right after every RESUME, using
   `pgrep -fx "<daemon_cmdline>"` (default
   `"/Users/YOUR_USER/.local/bin/iphone-control daemon"`) and
   `pgrep -f "<iphone_control> viewer"`.
2. On the trigger event: if the cache is fresh (age <= 2 x `prearm_interval_s`)
   and has a daemon pid, IMMEDIATELY send `SIGTERM` to that pid (through an
   injectable killer) **before** running any subprocess — no `service status`
   first. If the cache is stale or empty, do one `pgrep` then SIGTERM; if there
   is still no daemon, log `SKIP_PAUSE daemon-not-running` as before.
3. Then, in a worker thread (the log reader keeps consuming lines meanwhile):
   `iphone-control service stop` (bootout, so launchd does not respawn it and
   its ~10 s retries stop), then `iphone-control service viewer stop` only if the
   viewer was running.
4. Log `PAUSE key=<key> reason=<why> sigterm_ms=<t_sigterm - t_event_recv>
   bootout_ms=<ms> viewer_ms=<ms> stopped=<daemon,viewer>` and write the state file.

RESUME:

1. `iphone-control service start`, then `iphone-control service viewer start`
   (only for what PAUSE stopped).
2. Poll `iphone-control status` and accept only a line matching
   `^\s*State\s+Ready` (so `State     Ready` with several spaces matches, and the
   `Daemon ... running` line that only `service status` prints is no longer
   needed). Wait up to `resume_ready_timeout_s` (default 90) with backoff
   0.5, 1, 2, 4, 5, 5, ... seconds.
3. Log `RESUME ok=<true|false> ready_ms=<ms|none> latency_ms=<ms> reason=<why>
   started=<list>`, clear the state file and refresh the pre-arm cache.

**Pause-delay metric (`LINK_DOWN`, phone clock)**: after a PAUSE the watcher
watches for up to 10 s for the first
`MediaStreamStopAction.invoke: asking MediaStreamManager to stop streams` (or
the `dtremotedisplayd` `type=MediaStreamStopActionImplementation` line) and the
first `Will stop blackening frames`. It then logs one line
`LINK_DOWN event=<kind> stream_stop_ms=<phone ts(stream stop) - phone ts(event)>
blacken_stop_ms=<..|none> recv_lag_ms=<mac recv - phone ts(event)>
sigterm_ms=<t_sigterm - t_event_recv>` (an intent-triggered pause is measured
from the real session `start` once it arrives). If neither arrives in 10 s it
logs `LINK_DOWN timeout event=<kind>`. The same numbers go into state.json under
`last_pause`.

Never touched: your screen-viewer proxy LaunchAgent (if any), the MCP stdio processes,
the phone, `~/.config/iphone-control/env`.

## Install (Hark runs these)

```sh
# 1. put the watcher where the LaunchAgent expects it
mkdir -p ~/.agents/bin ~/Library/Logs/iphone-control
cp iphone-camera-watcher.py ~/.agents/bin/iphone-camera-watcher.py
chmod +x ~/.agents/bin/iphone-camera-watcher.py

# 2. install the LaunchAgent for your macOS user
cp com.hark.iphone-camera-watcher.plist ~/Library/LaunchAgents/
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.hark.iphone-camera-watcher.plist
```

## Status

```sh
# what the watcher thinks (prints the state.json file)
/usr/bin/python3 ~/.agents/bin/iphone-camera-watcher.py --status

# launchd's view
launchctl print gui/$(id -u)/com.hark.iphone-camera-watcher

# the watcher's own log (one line per event, ISO time with offset)
tail -f ~/Library/Logs/iphone-control/camera-watcher.log
```

State file: `~/Library/Application Support/iphone-camera-watcher/state.json`
(written atomically via temp file + rename):

```json
{"paused": true, "since": "2026-12-28T15:55:53.123-05:00", "reason": "camera",
 "held": ["769:com.apple.camera"], "stopped": ["daemon", "viewer"],
 "last_event": "2026-12-28T15:55:53.123-05:00", "pid": 12345,
 "last_pause": {"event": "start", "stream_stop_ms": 1072, "blacken_stop_ms": 1228,
                "recv_lag_ms": 9, "sigterm_ms": 0, "timeout": false}}
```

## Manual recovery

```sh
# if the state file says things were paused, start them again and exit
/usr/bin/python3 ~/.agents/bin/iphone-camera-watcher.py --once-resume
```

## Undo (uninstall)

```sh
launchctl bootout gui/$(id -u)/com.hark.iphone-camera-watcher
rm -f ~/Library/LaunchAgents/com.hark.iphone-camera-watcher.plist
rm -f ~/.agents/bin/iphone-camera-watcher.py
# start iphone-control again if the watcher left it stopped
/Users/YOUR_USER/.local/bin/iphone-control service start
/Users/YOUR_USER/.local/bin/iphone-control service viewer start
# optional: remove state/config/logs
rm -f ~/Library/Application\ Support/iphone-camera-watcher/state.json
rm -f ~/.agents/config/iphone-camera-watcher.json
rm -f ~/Library/Logs/iphone-control/camera-watcher.log ~/Library/Logs/iphone-control/camera-watcher.log.1
```

## Config options

Optional JSON at `~/.agents/config/iphone-camera-watcher.json` (every key optional;
override the path with env `IPHONE_CAMERA_WATCHER_CONFIG`):

| key | default | meaning |
| --- | --- | --- |
| `udid` | `<DEVICE_ID>` | iPhone UDID passed to `idevicesyslog -u` |
| `idevicesyslog` | `/opt/homebrew/bin/idevicesyslog` | log stream binary |
| `iphone_control` | `/Users/YOUR_USER/.local/bin/iphone-control` | control CLI (tests inject a fake) |
| `start_debounce_s` | `0.0` | wait this long after a start before pausing |
| `release_grace_s` | `2.0` | wait this long after the last Idle before resuming |
| `fallback_quiet_s` | `600` | resume if no camera line for this long while paused |
| `max_pause_s` | `1800` | hard cap on a single pause |
| `ignore_clients` | `[]` | extra bundle/process substrings to ignore |
| `enabled` | `true` | `false` = watch and log only, never pause |
| `idevicesyslog_args` | `[]` | extra args appended to the idevicesyslog command |
| `state_file` | `~/Library/Application Support/iphone-camera-watcher/state.json` | state/status file |
| `log_file` | `~/Library/Logs/iphone-control/camera-watcher.log` | rotated on startup if over 5 MB |
| `prearm_interval_s` | `5.0` | pre-arm cache refresh interval (fresh if age <= 2 x this) |
| `daemon_cmdline` | `/Users/YOUR_USER/.local/bin/iphone-control daemon` | exact command line `pgrep -fx` looks for |
| `early_triggers` | `true` | `false` disables the SpringBoard `intent` trigger |
| `intent_bundles` | `["com.apple.camera"]` | bundle ids watched for the SpringBoard open request |
| `intent_confirm_s` | `5.0` | drop an unconfirmed `intent` key after this long |
| `resume_ready_timeout_s` | `90.0` | max wait for `State     Ready` after RESUME |

### idevicesyslog process filter (optional)

The parser works on the unfiltered stream (cheap substring checks, then one regex
only on `captureSession_transitionToSessionStatus:` lines). If your libimobiledevice
build supports a process filter (`idevicesyslog --help`; typically `-p`/`--process`),
you can opt in by adding it to `idevicesyslog_args`, e.g.
`{"idevicesyslog_args": ["-p", "cameracaptured"]}`. Note that the "disallowed" line
comes from `audiomxd`, so filtering to `cameracaptured` would hide it; leaving the
stream unfiltered (the default) is recommended.

## Logging

One line per event to stdout (launchd appends it to
`~/Library/Logs/iphone-control/camera-watcher.log`), ISO 8601 with milliseconds
and UTC offset (`2026-12-28T17:34:10.951-05:00`):
`CAMERA_START`, `CAMERA_END`, `CAMERA_INTENT`, `INFO`, `PAUSE`, `RESUME`,
`SKIP_PAUSE`, `FALLBACK_RESUME`, `FORCE_RESUME`, `LINK_DOWN`, `STREAM_ENDED`,
`STREAM_RESTART`. No raw log dump. On startup, if the log file is over 5 MB it is
renamed to `.1` (one kept). The reader thread keeps consuming lines while PAUSE
and RESUME subprocess work runs in worker threads (line queue size 200000).

Fields of the new lines:

* `PAUSE key=<key> reason=<camera|intent|disallowed> sigterm_ms=<ms>
  bootout_ms=<ms> viewer_ms=<ms> stopped=<daemon[,viewer]>` — `sigterm_ms` is
  SIGTERM time minus event receive time; `bootout_ms` / `viewer_ms` are the
  worker-thread subprocess durations.
* `LINK_DOWN event=<start|intent|disallowed> stream_stop_ms=<ms>
  blacken_stop_ms=<ms|none> recv_lag_ms=<ms> sigterm_ms=<ms|none>` — all phone
  clock except `recv_lag_ms` (Mac receive time minus phone event timestamp);
  `LINK_DOWN timeout event=<kind>` when nothing arrived within 10 s.
* `RESUME ok=<true|false> ready_ms=<ms|none> latency_ms=<ms> reason=<why>
  started=<list>` — `ready_ms` is how long until `State     Ready` (backoff
  0.5, 1, 2, 4, 5, ... s).

## Tests

```sh
/usr/bin/python3 -m unittest -v test_camera_watcher
```

The tests use the fixture logs in `fixtures/` plus a fake clock and a fake
`iphone-control` runner: no real `idevicesyslog`, no real `iphone-control`, no
`launchctl`, no device access. They cover parser behaviour (a, k, g), replay of
`logD_trials.txt` (b), the "disallowed" line (c), both fallbacks (d), daemon
already stopped (e), viewer not running (f), ignored clients (g), stream end
while paused (h), SIGTERM while paused (i), overlapping sessions (j), the state
file, `--status`, `--once-resume`, `enabled=false`, debounce, log rotation and the
LaunchAgent plist.

SPEC-SPEED additions (fakes only: fake `pgrep`, fake killer recording `(pid, sig)`):
`SpeedTests` (SIGTERM to the cached daemon pid before any runner command and no
`service status` first; killer never called with SIGKILL on any pause path;
stale/empty cache -> one pgrep then SIGTERM, no daemon -> `SKIP_PAUSE`;
`service stop` before `viewer stop`, viewer stop skipped when the viewer was not
running), `IntentTests` (SpringBoard `Received request to open` and
`Executing request:` lines trigger PAUSE, indented `    Request:` does not; intent
without start dropped after `intent_confirm_s` then RESUME; intent + start keeps
the pause and drops the intent key; `early_triggers=false`), `PhoneTsTests` (both
formats, microseconds, continuation -> None, year rollover), `LinkDownTests`
(fixture `logS_speed_trial.txt` with fake receive times gives
`stream_stop_ms ~= 1072`, `blacken_stop_ms ~= 1228`, and `last_pause` in state;
timeout after 10 s; `blacken_stop_ms=none`), `ReadyTests` (`State     Ready` ->
ok=true; never ready -> ok=false only after 90 s of fake clock with backoff
0.5, 1, 2, 4, 5, 5, ...), `ConcurrencyTests` (logger format
`^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}[+-]\d\d:\d\d `; lines keep being
consumed while a slow fake PAUSE action runs).

Existing tests adjusted because SPEC-SPEED changed the behaviour they check:
* the mutating-command order is now `service stop` **before** `service viewer stop`
  (was viewer first) — updated in the replay expectations;
* `test_pause_log_has_latency` now checks the new PAUSE line
  `PAUSE key=.. reason=.. sigterm_ms=.. bootout_ms=.. viewer_ms=.. stopped=..`
  (the old `latency_ms` field is gone);
* `test_logger_iso_time_with_offset` now requires milliseconds in the timestamp.
The test `Harness` also gained the fake `pgrep`/killer injection, a cleanup that
joins worker threads, and joins workers between fake-clock steps.

SPEC-SPEED2 additions (`ColdStartTests`, fakes only): the `[-1][(null)]`
`Idle -> Starting Running` line pauses immediately (SIGTERM before any runner
command); replaying `fixtures/logS_cold_start.txt` with fake receive times gives
exactly one PAUSE, `held == {"1261:com.apple.camera"}` (no pending key) and
`LINK_DOWN event=start stream_stop_ms=879 blacken_stop_ms=1024` (+/- 2); a
pending key with no real start used to be dropped after `intent_confirm_s`
(replaced by SPEC-SPEED3, see below) and then RESUMEs after the release grace;
a `[-1][(null)] ... -> Idle` line clears the
pending key (and a real key with the same session pointer); the late `linkd`
intent while the real key is held causes no extra PAUSE or RESUME; the
`prewarming:1` variant of the pending line is ignored. Test helpers added:
`pending_start_line`, `pending_end_line`, `sess_line`, `LATE_INTENT_OPEN`,
`LATE_INTENT_EXEC`.

SPEC-SPEED3 (never time out a cold-start pending key while the camera may still
be running):
* Rule 2c of SPEC-SPEED2 is removed: `pending:<ptr>` is no longer dropped by a
  timer. It is dropped only by a real-client start for the same session pointer,
  any `-> Idle` line for that pointer (any client, including `[-1][(null)]`), or
  the fallback (`fallback_quiet_s` / `max_pause_s`). `intent:` keys keep their
  `intent_confirm_s` timer, but the timer does not drop them while a pending key
  or any real session key is held (a late intent key still may expire).
* Test changed for the removed timeout:
  `test_pending_without_real_start_expires_then_resumes` was replaced by
  `test_pending_without_real_start_stays_held_until_fallback` (pending key with
  no real start stays held past 5 s, 30 s and 300 s of fake time with no
  RESUME, then RESUMEs via the quiet fallback). Added
  `test_pending_without_real_start_resumes_on_idle_line` (same, but released by
  a `-> Idle` line for the same pointer), and the two SPEC-SPEED3 tests:
  `test_cold_missing_running_fixture_stays_paused_20s` (feed
  `fixtures/logS_cold_missing_running.txt` then advance 20 s: still paused,
  exactly one PAUSE, no RESUME) and `test_pending_then_intent_stays_paused_20s`
  (pending line then intent, advance 20 s: still paused, one PAUSE, no RESUME).
  All other 60 tests unchanged and passing; total 63 tests.

### Final test output

```
test_cold_missing_running_fixture_stays_paused_20s (test_camera_watcher.ColdStartTests) ... ok
test_cold_start_fixture_metric_and_real_key_holds (test_camera_watcher.ColdStartTests) ... ok
test_late_linkd_intent_while_real_key_held_causes_no_extra_cycle (test_camera_watcher.ColdStartTests) ... ok
test_pending_cleared_by_pending_idle_line (test_camera_watcher.ColdStartTests) ... ok
test_pending_idle_clears_real_key_with_same_session (test_camera_watcher.ColdStartTests) ... ok
test_pending_start_pauses_immediately_with_sigterm (test_camera_watcher.ColdStartTests) ... ok
test_pending_then_intent_stays_paused_20s (test_camera_watcher.ColdStartTests) ... ok
test_pending_without_real_start_resumes_on_idle_line (test_camera_watcher.ColdStartTests) ... ok
test_pending_without_real_start_stays_held_until_fallback (test_camera_watcher.ColdStartTests)
SPEC-SPEED3: replaces the SPEC-SPEED2 intent_confirm_s expiry test. ... ok
test_prewarming_pending_line_is_ignored (test_camera_watcher.ColdStartTests) ... ok
test_lines_consumed_while_slow_pause_runs (test_camera_watcher.ConcurrencyTests) ... ok
test_logger_lines_match_iso_millis_format (test_camera_watcher.ConcurrencyTests) ... ok
test_early_triggers_false_disables_intent (test_camera_watcher.IntentTests) ... ok
test_indented_request_line_does_not_trigger (test_camera_watcher.IntentTests) ... ok
test_intent_then_start_keeps_pause_and_drops_intent (test_camera_watcher.IntentTests) ... ok
test_intent_triggers_pause (test_camera_watcher.IntentTests) ... ok
test_intent_without_start_is_dropped_then_resumes (test_camera_watcher.IntentTests) ... ok
test_springboard_open_lines_produce_intent (test_camera_watcher.IntentTests) ... ok
test_link_down_metric_from_speed_trial_fixture (test_camera_watcher.LinkDownTests) ... ok
test_link_down_timeout_after_ten_seconds (test_camera_watcher.LinkDownTests) ... ok
test_link_down_without_blackening_logs_none (test_camera_watcher.LinkDownTests) ... ok
test_debounce_delays_pause (test_camera_watcher.MiscTests) ... ok
test_debounce_fires_when_still_held (test_camera_watcher.MiscTests) ... ok
test_disabled_config_only_watches (test_camera_watcher.MiscTests) ... ok
test_idevicesyslog_argv (test_camera_watcher.MiscTests) ... ok
test_load_config_reads_json_and_defaults (test_camera_watcher.MiscTests) ... ok
test_log_rotate_keeps_one_old_file (test_camera_watcher.MiscTests) ... ok
test_logger_iso_time_with_offset (test_camera_watcher.MiscTests) ... ok
test_once_resume_uses_state_file (test_camera_watcher.MiscTests) ... ok
test_pause_log_has_latency (test_camera_watcher.MiscTests) ... ok
test_plist_matches_spec (test_camera_watcher.MiscTests) ... ok
test_state_file_written_atomically_with_fields (test_camera_watcher.MiscTests) ... ok
test_status_prints_state (test_camera_watcher.MiscTests) ... ok
test_date_prefixed_and_bare_lines_parse (test_camera_watcher.ParserTests) ... ok
test_disallowed_line_parses (test_camera_watcher.ParserTests) ... ok
test_informational_lines (test_camera_watcher.ParserTests) ... ok
test_logA_session_start_parses (test_camera_watcher.ParserTests) ... ok
test_logD_exact_sequence_for_clients (test_camera_watcher.ParserTests) ... ok
test_prewarming_and_ignored_clients (test_camera_watcher.ParserTests) ... ok
test_both_formats_and_microseconds (test_camera_watcher.PhoneTsTests) ... ok
test_continuation_and_missing_lines_are_none (test_camera_watcher.PhoneTsTests) ... ok
test_year_rollover_uses_previous_year (test_camera_watcher.PhoneTsTests) ... ok
test_never_ready_times_out_after_90s_with_backoff (test_camera_watcher.ReadyTests) ... ok
test_ready_ms_reported_from_start (test_camera_watcher.ReadyTests) ... ok
test_state_ready_with_multiple_spaces_is_ok (test_camera_watcher.ReadyTests) ... ok
test_b_replay_logD_one_pause_per_session_one_resume_after_grace (test_camera_watcher.ReplayTests) ... ok
test_b_resume_happens_only_after_grace (test_camera_watcher.ReplayTests) ... ok
test_c_disallowed_alone_pauses (test_camera_watcher.ReplayTests) ... ok
test_d_fallback_max_pause_even_with_chatter (test_camera_watcher.ReplayTests) ... ok
test_d_fallback_quiet_without_end (test_camera_watcher.ReplayTests) ... ok
test_e_daemon_not_running_skips_pause_and_later_start (test_camera_watcher.ReplayTests) ... ok
test_f_viewer_not_running_is_not_started_on_resume (test_camera_watcher.ReplayTests) ... ok
test_fallback_quiet_resets_on_camera_lines (test_camera_watcher.ReplayTests) ... ok
test_g_ignored_clients_never_pause (test_camera_watcher.ReplayTests) ... ok
test_h_stream_ended_while_paused_resumes (test_camera_watcher.ReplayTests) ... ok
test_i_sigterm_while_paused_resumes (test_camera_watcher.ReplayTests) ... ok
test_j_overlapping_sessions_resume_after_both_idle (test_camera_watcher.ReplayTests) ... ok
test_sigterm_when_not_paused_issues_no_commands (test_camera_watcher.ReplayTests) ... ok
test_killer_never_sigkill_on_any_pause_path (test_camera_watcher.SpeedTests) ... ok
test_no_daemon_in_stale_cache_skips_pause (test_camera_watcher.SpeedTests) ... ok
test_pause_sends_sigterm_before_any_runner_command (test_camera_watcher.SpeedTests) ... ok
test_service_stop_before_viewer_stop_and_viewer_skipped_when_absent (test_camera_watcher.SpeedTests) ... ok
test_stale_cache_does_one_pgrep_then_sigterm (test_camera_watcher.SpeedTests) ... ok

----------------------------------------------------------------------
Ran 63 tests in 0.063s

OK
```
