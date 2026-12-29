#!/usr/bin/env python3
"""Tests for iphone-camera-watcher.py (fixtures + fakes, no real devices)."""
import importlib.util
import io
import json
import os
import plistlib
import re
import signal
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
MODULE_PATH = os.path.join(HERE, "iphone-camera-watcher.py")
FIXTURES = os.path.join(HERE, "fixtures")

_spec = importlib.util.spec_from_file_location("iphone_camera_watcher", MODULE_PATH)
icw = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(icw)


def read_fixture(name):
    with open(os.path.join(FIXTURES, name), "r", errors="replace") as fh:
        return fh.read().splitlines()


def make_cfg(**overrides):
    cfg = dict(icw.DEFAULTS)
    cfg["iphone_control"] = "/fake/bin/iphone-control"
    cfg["idevicesyslog"] = "/fake/bin/idevicesyslog"
    cfg.update(overrides)
    return cfg


class FakeClock:
    def __init__(self, start=1000.0):
        self.t = float(start)
        self.sleeps = []

    def now(self):
        return self.t

    def sleep(self, seconds):
        if seconds > 0:
            self.sleeps.append(seconds)
            self.t += seconds

    def advance(self, seconds):
        self.t += seconds


class FakeRunner:
    """Fake iphone-control: records argv (without binary) and simulates status."""

    def __init__(self, daemon_running=True, viewer_running=True):
        self.daemon = daemon_running
        self.viewer = viewer_running
        self.ready = True
        self.daemon_pid = 4242 if daemon_running else None
        self.viewer_pid = 4243 if viewer_running else None
        self.commands = []
        self.pgrep_calls = []

    def mutating(self):
        return [c for c in self.commands if c[:1] == ["service"] and c != ["service", "status"]]

    def run(self, argv):
        if argv[:1] == ["pgrep"]:
            self.pgrep_calls.append(list(argv[1:]))
            pat = " ".join(argv[1:])
            if " viewer" in pat:
                pid = self.viewer_pid if self.viewer else None
            else:
                pid = self.daemon_pid if self.daemon else None
            return (0, "%d\n" % pid) if pid else (1, "")
        args = list(argv[1:])
        self.commands.append(args)
        if args == ["service", "status"]:
            lines = ["Daemon    running" if self.daemon else "Daemon    stopped",
                     "Viewer    running" if self.viewer else "Viewer    stopped"]
            return 0, "\n".join(lines) + "\n"
        if args == ["service", "viewer", "stop"]:
            self.viewer = False
            return 0, "viewer stopped\n"
        if args == ["service", "stop"]:
            self.daemon = False
            return 0, "stopped\n"
        if args == ["service", "start"]:
            self.daemon = True
            return 0, "started\n"
        if args == ["service", "viewer", "start"]:
            self.viewer = True
            return 0, "viewer started\n"
        if args == ["status"]:
            if self.daemon and self.ready:
                return 0, "State Ready\nDaemon running\n"
            return 0, "State Not Ready\nDaemon stopped\n"
        return 0, ""


class FakeKiller:
    """Records (pid, sig) calls instead of signalling real processes."""

    def __init__(self, exc=None):
        self.calls = []
        self.exc = exc

    def __call__(self, pid, sig):
        self.calls.append((pid, sig))
        if self.exc is not None:
            raise self.exc

    def signals(self):
        return [sig for _pid, sig in self.calls]


class Harness:
    """Watcher wired to fake clock, fake runner, in-memory log and temp state."""

    def __init__(self, test, **cfg_overrides):
        self.tmp = tempfile.TemporaryDirectory()
        test.addCleanup(self.tmp.cleanup)
        self.state_path = os.path.join(self.tmp.name, "state.json")
        self.cfg = make_cfg(state_file=self.state_path, **cfg_overrides)
        self.clock = FakeClock()
        self.runner = FakeRunner()
        self.killer = FakeKiller()
        self.log_buf = io.StringIO()
        self.log = icw.Logger(self.log_buf)
        self.watcher = icw.Watcher(self.cfg, clock=self.clock, runner=self.runner,
                                   log=self.log, state_path=self.state_path,
                                   killer=self.killer)
        self.sm = self.watcher.sm
        self.ctl = self.watcher.ctl
        test.addCleanup(self.ctl.wait_workers, 5.0)
        self.ctl.wait_workers(5.0)

    def feed(self, line, dt=0.0):
        self.clock.advance(dt)
        return self.watcher.feed_line(line, self.clock.now())

    def advance_to(self, seconds, step=0.25):
        target = self.clock.now() + seconds
        while self.clock.now() < target:
            self.clock.t = min(target, self.clock.now() + step)
            self.ctl.wait_workers(0.02)
            self.watcher.tick(self.clock.now())

    def log_text(self):
        return self.log_buf.getvalue()

    def state(self):
        return icw.read_state(self.state_path)


def line_at(clock, body):
    return "Dec 28 %s %s" % (icw.iso(clock.now())[11:19], body)


TRANS = ("cameracaptured(CMCapture)[73] <Notice>: captureSession_transitionToSessionStatus: "
         "<X[%s][%s]> %s")
DISALLOWED = ("audiomxd(MediaExperience)[141] <Notice>: -MXSessionManagerUtilities- "
              "-[MXSessionManager(Utilities) remoteDeviceControlIsAllowed:]: Remote device "
              "control is disallowed as microphone is in use by client sid:X, Camera(752), 'prim'")


def start_line(pid=769, bundle="com.apple.camera", transition="Starting Running -> Running"):
    return TRANS % (pid, bundle, transition)


def end_line(pid=769, bundle="com.apple.camera", transition="Stopping Running -> Idle"):
    return TRANS % (pid, bundle, transition)


def pending_start_line(ptr="0x77ca69c000", transition="Idle -> Starting Running"):
    """SPEC-SPEED2: cold-start line whose client part is [-1][(null)]."""
    return ("Dec 28 18:36:11.838995 cameracaptured(CMCapture)[73] <Notice>: "
            "<<<< FigCaptureSession >>>> captureSession_transitionToSessionStatus: "
            "<%s[-1][(null)]> %s" % (ptr, transition))


def pending_end_line(ptr="0x77ca69c000", transition="Stopping Running -> Idle"):
    return ("Dec 28 18:36:19.500000 cameracaptured(CMCapture)[73] <Notice>: "
            "<<<< FigCaptureSession >>>> captureSession_transitionToSessionStatus: "
            "<%s[-1][(null)]> %s" % (ptr, transition))


def sess_line(ptr, pid, bundle, transition):
    """A session line carrying an explicit session pointer (0x...)."""
    return TRANS.replace("<X[", "<%s[" % ptr) % (pid, bundle, transition)


LATE_INTENT_OPEN = ('Dec 28 18:36:13.820316 SpringBoard(FrontBoard)[37] <Notice>: '
                    '[FBSystemService][0x7f21] Received request to open "com.apple.camera" '
                    'from linkd:188.')
LATE_INTENT_EXEC = ('Dec 28 18:36:13.820534 SpringBoard[37] <Notice>: Executing request: '
                    '<SBMainWorkspaceTransitionRequest: 0x78e37992c0; eventLabel: '
                    'OpenApplication(sceneID:com.apple.camera-default)ForRequester(linkd.188); '
                    'display: Main; source: FBSystemService>')


_TS_RE = re.compile(r"(\d\d):(\d\d):(\d\d)\.(\d{6})")


def fixture_time(line):
    """Seconds-of-day from a fixture timestamp (with or without 'Dec 28')."""
    m = _TS_RE.search(line[:40])
    if not m:
        return None
    h, mi, s, us = (int(x) for x in m.groups())
    return h * 3600 + mi * 60 + s + us / 1e6


def replay(harness, lines, step=0.25):
    """Replay fixture lines using the timestamps embedded in the fixture."""
    base = None
    last = None
    for line in lines:
        tod = fixture_time(line)
        if tod is None:
            continue
        if base is None:
            base = harness.clock.now() - tod
        target = base + tod
        if last is not None and target > last:
            while harness.clock.now() + step < target:
                harness.clock.t += step
                harness.watcher.tick(harness.clock.now())
        harness.clock.t = max(harness.clock.now(), target)
        harness.watcher.tick(harness.clock.now())
        harness.watcher.feed_line(line, harness.clock.now())
        last = target


class SpeedTests(unittest.TestCase):
    """SPEC-SPEED: fast PAUSE path, intent trigger, link-down metric, readiness."""

    def test_pause_sends_sigterm_before_any_runner_command(self):
        h = Harness(self)
        h.ctl.prearm.refresh()
        h.runner.commands[:] = []
        h.runner.pgrep_calls[:] = []
        h.feed(start_line(769))
        h.ctl.wait_workers(5.0)
        self.assertEqual(h.killer.calls, [(4242, signal.SIGTERM)])
        self.assertEqual(h.runner.pgrep_calls, [], "fresh cache: no pgrep before SIGTERM")
        self.assertEqual(h.runner.commands[0], ["service", "stop"])
        self.assertNotIn(["service", "status"], h.runner.commands)

    def test_killer_never_sigkill_on_any_pause_path(self):
        h = Harness(self)
        h.ctl.prearm.refresh()
        h.feed(start_line(769))
        h.advance_to(1.0)
        h.feed(end_line(769))
        h.advance_to(4.0)
        # stale cache path
        h.clock.advance(30.0)
        h.feed(start_line(803))
        h.advance_to(1.0)
        h.ctl.wait_workers(5.0)
        self.assertTrue(h.killer.calls)
        self.assertNotIn(signal.SIGKILL, h.killer.signals())
        self.assertEqual(set(h.killer.signals()), {signal.SIGTERM})

    def test_stale_cache_does_one_pgrep_then_sigterm(self):
        h = Harness(self)
        h.ctl.prearm.refresh()          # cache now stale (clock far behind)
        h.runner.pgrep_calls[:] = []
        h.clock.advance(100.0)
        h.feed(start_line(769))
        h.advance_to(1.0)
        self.assertEqual(len([c for c in h.runner.pgrep_calls
                              if "daemon" in " ".join(c)]), 1)
        self.assertEqual(h.killer.calls, [(4242, signal.SIGTERM)])
        self.assertTrue(h.watcher.paused)

    def test_no_daemon_in_stale_cache_skips_pause(self):
        h = Harness(self)
        h.runner.daemon = False
        h.ctl.prearm.refresh()
        h.runner.pgrep_calls[:] = []
        h.clock.advance(100.0)
        h.feed(start_line(769))
        h.advance_to(1.0)
        self.assertEqual(h.killer.calls, [])
        self.assertIn("SKIP_PAUSE daemon-not-running", h.log_text())
        self.assertEqual(h.runner.mutating(), [])

    def test_service_stop_before_viewer_stop_and_viewer_skipped_when_absent(self):
        h = Harness(self)
        h.ctl.prearm.refresh()
        h.feed(start_line(769))
        h.ctl.wait_workers(5.0)
        self.assertEqual(h.runner.mutating(), [
            ["service", "stop"], ["service", "viewer", "stop"]])
        h2 = Harness(self)
        h2.runner.viewer = False
        h2.ctl.prearm.refresh()
        h2.feed(start_line(769))
        h2.ctl.wait_workers(5.0)
        self.assertEqual(h2.runner.mutating(), [["service", "stop"]])
        self.assertIn("stopped=daemon\n", h2.log_text())


INTENT_OPEN = ('Dec 28 17:34:10.864658 SpringBoard(FrontBoard)[37] <Notice>: '
               '[FBSystemService][0xf133] Received request to open "com.apple.camera" '
               'from dtappserviced:437.')
INTENT_EXEC = ('Dec 28 17:34:10.866841 SpringBoard[37] <Notice>: Executing request: '
               '<SBMainWorkspaceTransitionRequest: 0x78e0665e00; eventLabel: '
               'OpenApplication(sceneID:com.apple.camera-default)ForRequester(dtappserviced.437); '
               'display: Main; source: FBSystemService>')
INTENT_CONT = ('    Request: <SBMainWorkspaceTransitionRequest: 0x78e0665e00; eventLabel: '
               'OpenApplication(sceneID:com.apple.camera-default)ForRequester(dtappserviced.437); '
               'display: Main; source: FBSystemService>')


class IntentTests(unittest.TestCase):
    def test_springboard_open_lines_produce_intent(self):
        for line in (INTENT_OPEN, INTENT_EXEC):
            events = icw.parse_line(line, make_cfg())
            self.assertEqual(len(events), 1, line)
            self.assertEqual(events[0]["kind"], "intent")
            self.assertEqual(events[0]["key"], "intent:com.apple.camera")
        self.assertEqual(icw.parse_line(INTENT_CONT, make_cfg()), [])
        self.assertEqual(icw.parse_line("Dec 28 17:34:10.868021 SpringBoard(FrontBoard)[37] "
                                        "<Notice>: [FBWorkspaceEvent] Executing: <FBWorkspaceEvent: "
                                        "0x78eed3fda0; OpenApplication(sceneID:com.apple.camera-default)>",
                                        make_cfg()), [])

    def test_intent_triggers_pause(self):
        for line in (INTENT_OPEN, INTENT_EXEC):
            h = Harness(self)
            h.feed(line)
            self.assertTrue(h.watcher.paused, line)
            self.assertEqual(h.killer.calls, [(4242, signal.SIGTERM)])
            self.assertIn("PAUSE key=intent:com.apple.camera reason=intent",
                          h.log_text())
            self.assertIn("CAMERA_INTENT key=intent:com.apple.camera", h.log_text())

    def test_indented_request_line_does_not_trigger(self):
        h = Harness(self)
        h.feed(INTENT_CONT)
        h.advance_to(1.0)
        self.assertFalse(h.watcher.paused)
        self.assertEqual(h.killer.calls, [])

    def test_intent_without_start_is_dropped_then_resumes(self):
        h = Harness(self, intent_confirm_s=5.0, release_grace_s=2.0)
        h.feed(INTENT_OPEN)
        self.assertTrue(h.watcher.paused)
        h.advance_to(4.5)
        self.assertTrue(h.watcher.paused)
        h.advance_to(1.0)
        self.assertEqual(h.sm.held, set())
        self.assertTrue(h.watcher.paused, "still inside release grace")
        h.advance_to(2.0)
        self.assertFalse(h.watcher.paused)
        self.assertEqual(h.log_text().count(" RESUME ok=true"), 1)

    def test_intent_then_start_keeps_pause_and_drops_intent(self):
        h = Harness(self, intent_confirm_s=5.0, release_grace_s=2.0)
        h.feed(INTENT_OPEN)
        h.feed(start_line(769), dt=0.5)
        self.assertEqual(h.sm.held, {"769:com.apple.camera"})
        self.assertEqual(h.log_text().count(" PAUSE key="), 1)
        h.advance_to(10.0)
        self.assertTrue(h.watcher.paused, "real session key holds")
        self.assertEqual(h.sm.held, {"769:com.apple.camera"})
        self.assertNotIn("intent:com.apple.camera", h.sm.held)

    def test_early_triggers_false_disables_intent(self):
        h = Harness(self, early_triggers=False)
        h.feed(INTENT_OPEN)
        h.feed(INTENT_EXEC, dt=0.1)
        h.advance_to(2.0)
        self.assertFalse(h.watcher.paused)
        self.assertEqual(h.killer.calls, [])
        self.assertNotIn("CAMERA_INTENT", h.log_text())


class ColdStartTests(unittest.TestCase):
    """SPEC-SPEED2: cold-start first session line names no client (pending key)."""

    def test_pending_start_pauses_immediately_with_sigterm(self):
        h = Harness(self)
        h.ctl.prearm.refresh()
        h.runner.commands[:] = []
        h.runner.pgrep_calls[:] = []
        h.feed(pending_start_line())
        h.ctl.wait_workers(5.0)
        self.assertTrue(h.watcher.paused)
        self.assertEqual(h.killer.calls, [(4242, signal.SIGTERM)])
        self.assertEqual(h.runner.pgrep_calls, [])
        self.assertEqual(h.runner.commands[0], ["service", "stop"])
        self.assertIn("PAUSE key=pending:0x77ca69c000", h.log_text())

    def test_cold_start_fixture_metric_and_real_key_holds(self):
        h = Harness(self, intent_confirm_s=5.0, release_grace_s=2.0)
        h.clock.t = fixture_epoch()
        h.ctl.prearm.refresh()
        for line in read_fixture("logS_cold_start.txt"):
            ts = icw.parse_phone_ts(line, h.clock.now())
            if ts is not None:
                h.clock.t = ts + 0.01      # fake receive time: 10 ms lag
            h.watcher.tick(h.clock.now())
            h.watcher.feed_line(line, h.clock.now())
        text = h.log_text()
        self.assertEqual(text.count(" PAUSE key="), 1)
        h.advance_to(11.0)
        text = h.log_text()
        self.assertEqual(h.sm.held, {"1261:com.apple.camera"})
        self.assertFalse([k for k in h.sm.held if k.startswith("pending:")])
        m = re.search(r"LINK_DOWN event=start stream_stop_ms=(\d+) blacken_stop_ms=(\d+) ",
                      text)
        self.assertIsNotNone(m, text)
        self.assertAlmostEqual(int(m.group(1)), 879, delta=2)
        self.assertAlmostEqual(int(m.group(2)), 1024, delta=2)
        self.assertEqual(text.count("LINK_DOWN event="), 1)

    def test_pending_without_real_start_stays_held_until_fallback(self):
        """SPEC-SPEED3: replaces the SPEC-SPEED2 intent_confirm_s expiry test."""
        h = Harness(self, intent_confirm_s=5.0, release_grace_s=2.0)
        h.feed(pending_start_line())
        self.assertTrue(h.watcher.paused)
        for total in (5.0, 30.0, 300.0):
            h.advance_to(total, step=1.0)
            self.assertIn("pending:0x77ca69c000", h.sm.held)
            self.assertTrue(h.watcher.paused, "held at %.0f s" % total)
            self.assertEqual(h.log_text().count(" RESUME ok="), 0)
        self.assertEqual(h.log_text().count(" PAUSE key="), 1)
        h.advance_to(301.0, step=5.0)          # past fallback_quiet_s (600 s)
        self.assertFalse(h.watcher.paused)
        text = h.log_text()
        self.assertEqual(text.count(" RESUME ok=true"), 1)
        self.assertIn("FALLBACK_RESUME reason=quiet", text)

    def test_pending_without_real_start_resumes_on_idle_line(self):
        h = Harness(self, intent_confirm_s=5.0, release_grace_s=2.0)
        h.feed(pending_start_line())
        h.advance_to(300.0, step=5.0)
        self.assertIn("pending:0x77ca69c000", h.sm.held)
        self.assertTrue(h.watcher.paused)
        self.assertEqual(h.log_text().count(" RESUME ok="), 0)
        h.feed(pending_end_line(), dt=1.0)
        self.assertEqual(h.sm.held, set())
        h.advance_to(1.0)
        self.assertTrue(h.watcher.paused, "grace not elapsed yet")
        h.advance_to(2.0)
        self.assertFalse(h.watcher.paused)
        self.assertEqual(h.log_text().count(" RESUME ok=true"), 1)

    def test_pending_cleared_by_pending_idle_line(self):
        h = Harness(self, intent_confirm_s=5.0, release_grace_s=2.0)
        h.feed(pending_start_line())
        h.feed(pending_end_line(), dt=1.0)
        self.assertEqual(h.sm.held, set())
        h.advance_to(1.0)
        self.assertTrue(h.watcher.paused, "grace not elapsed yet")
        h.advance_to(2.0)
        self.assertFalse(h.watcher.paused)
        self.assertEqual(h.log_text().count(" RESUME ok=true"), 1)

    def test_pending_idle_clears_real_key_with_same_session(self):
        h = Harness(self, intent_confirm_s=5.0, release_grace_s=2.0)
        h.feed(pending_start_line())
        h.feed(sess_line("0x77ca69c000", 1261, "com.apple.camera",
                         "Starting Running -> Running"), dt=0.4)
        self.assertEqual(h.sm.held, {"1261:com.apple.camera"})
        h.feed(pending_end_line(), dt=1.0)
        self.assertEqual(h.sm.held, set())
        h.advance_to(3.0)
        self.assertFalse(h.watcher.paused)

    def test_late_linkd_intent_while_real_key_held_causes_no_extra_cycle(self):
        h = Harness(self, intent_confirm_s=5.0, release_grace_s=2.0)
        h.feed(pending_start_line())
        h.feed(sess_line("0x77ca69c000", 1261, "com.apple.camera",
                         "Starting Running -> Running"), dt=0.4)
        h.advance_to(1.0)
        h.feed(LATE_INTENT_OPEN, dt=0.2)
        h.feed(LATE_INTENT_EXEC, dt=0.1)
        self.assertIn("intent:com.apple.camera", h.sm.held)
        self.assertIn("intent:com.apple.camera", h.sm.late_intents)
        h.advance_to(10.0)
        text = h.log_text()
        self.assertEqual(text.count(" PAUSE key="), 1)
        self.assertEqual(text.count(" RESUME ok="), 0)
        self.assertEqual(h.sm.held, {"1261:com.apple.camera"})
        self.assertTrue(h.watcher.paused)
        h.feed(sess_line("0x77ca69c000", 1261, "com.apple.camera",
                         "Stopping Running -> Idle"), dt=0.1)
        h.advance_to(3.0)
        self.assertEqual(h.log_text().count(" RESUME ok=true"), 1)
        self.assertFalse(h.watcher.paused)

    def test_prewarming_pending_line_is_ignored(self):
        h = Harness(self)
        line = pending_start_line()[:-1] + " prewarming:1"
        self.assertEqual(icw.parse_line(line, make_cfg()), [])
        h.feed(line)
        h.advance_to(1.0)
        self.assertFalse(h.watcher.paused)
        self.assertEqual(h.killer.calls, [])

    # -- SPEC-SPEED3: a pending key is never timed out while the camera may run

    def test_cold_missing_running_fixture_stays_paused_20s(self):
        h = Harness(self, intent_confirm_s=5.0, release_grace_s=2.0)
        h.clock.t = fixture_epoch()
        h.ctl.prearm.refresh()
        for line in read_fixture("logS_cold_missing_running.txt"):
            ts = icw.parse_phone_ts(line, h.clock.now())
            if ts is not None:
                h.clock.t = ts + 0.01
            h.watcher.tick(h.clock.now())
            h.watcher.feed_line(line, h.clock.now())
        self.assertTrue(h.watcher.paused)
        h.advance_to(20.0, step=1.0)
        text = h.log_text()
        self.assertTrue(h.watcher.paused)
        self.assertEqual(text.count(" PAUSE key="), 1)
        self.assertEqual(text.count(" RESUME ok="), 0)
        self.assertIn("pending:0x77ca6a0f00", h.sm.held)
        self.assertFalse([k for k in h.sm.held if not k.startswith(
            ("pending:", "intent:"))], "no real session key in this fixture")

    def test_pending_then_intent_stays_paused_20s(self):
        h = Harness(self, intent_confirm_s=5.0, release_grace_s=2.0)
        h.feed(pending_start_line())
        h.feed(LATE_INTENT_OPEN, dt=0.5)
        self.assertTrue(h.watcher.paused)
        h.advance_to(20.0, step=1.0)
        text = h.log_text()
        self.assertTrue(h.watcher.paused)
        self.assertEqual(text.count(" PAUSE key="), 1)
        self.assertEqual(text.count(" RESUME ok="), 0)
        self.assertIn("pending:0x77ca69c000", h.sm.held)
        self.assertIn("intent:com.apple.camera", h.sm.held)


class PhoneTsTests(unittest.TestCase):
    def test_both_formats_and_microseconds(self):
        import datetime
        now = datetime.datetime(2026, 12, 28, 18, 0, 0).timestamp()
        a = icw.parse_phone_ts("Dec 28 17:34:10.992137 cameracaptured: x", now)
        b = icw.parse_phone_ts("17:34:10.992137 cameracaptured: x", now)
        self.assertIsNotNone(a)
        self.assertAlmostEqual(a, b, places=3)
        dt = datetime.datetime.fromtimestamp(a)
        self.assertEqual((dt.month, dt.day, dt.hour, dt.minute, dt.second),
                         (12, 28, 17, 34, 10))
        self.assertEqual(dt.microsecond, 992137)
        c = icw.parse_phone_ts("17:34:10.5 x", now)
        self.assertEqual(datetime.datetime.fromtimestamp(c).microsecond, 500000)

    def test_continuation_and_missing_lines_are_none(self):
        now = 1000.0
        for line in (INTENT_CONT, "    Request: whatever", "", "   ", "no timestamp here",
                     "garbage 12:00:00.000000 x"):
            self.assertIsNone(icw.parse_phone_ts(line, now), line)

    def test_year_rollover_uses_previous_year(self):
        import datetime
        now = datetime.datetime(2027, 1, 1, 0, 0, 30).timestamp()
        ts = icw.parse_phone_ts("Dec 31 23:59:59.500000 x", now)
        self.assertIsNotNone(ts)
        dt = datetime.datetime.fromtimestamp(ts)
        self.assertEqual((dt.year, dt.month, dt.day), (2026, 12, 31))
        # bare times never roll over the year
        ts2 = icw.parse_phone_ts("23:59:59.500000 x", now)
        self.assertEqual(datetime.datetime.fromtimestamp(ts2).year, 2027)


def fixture_epoch():
    """Local epoch of Dec 28 17:34:00 of the current year (matches the fixtures)."""
    import datetime
    year = datetime.datetime.now().year
    return datetime.datetime(year, 12, 28, 17, 34, 0).timestamp()


class LinkDownTests(unittest.TestCase):
    def test_link_down_metric_from_speed_trial_fixture(self):
        h = Harness(self)
        # fake receive clock near the fixture's real date (Dec 28 of this year)
        h.clock.t = fixture_epoch()
        h.ctl.prearm.refresh()
        for line in read_fixture("logS_speed_trial.txt"):
            ts = icw.parse_phone_ts(line, h.clock.now())
            if ts is not None:
                h.clock.t = ts + 0.01      # fake receive time: 10 ms lag
            h.watcher.tick(h.clock.now())
            h.watcher.feed_line(line, h.clock.now())
        h.advance_to(11.0)
        text = h.log_text()
        self.assertNotIn("LINK_DOWN timeout", text)
        m = re.search(r"LINK_DOWN event=start stream_stop_ms=(\d+) blacken_stop_ms=(\d+) "
                      r"recv_lag_ms=(-?\d+) sigterm_ms=", text)
        self.assertIsNotNone(m, text)
        self.assertAlmostEqual(int(m.group(1)), 1072, delta=2)
        self.assertAlmostEqual(int(m.group(2)), 1228, delta=2)
        self.assertEqual(int(m.group(3)), 10)
        self.assertEqual(text.count("LINK_DOWN event="), 1)
        state = h.state()
        self.assertAlmostEqual(state["last_pause"]["stream_stop_ms"], 1072, delta=2)
        self.assertAlmostEqual(state["last_pause"]["blacken_stop_ms"], 1228, delta=2)

    def test_link_down_timeout_after_ten_seconds(self):
        h = Harness(self)
        h.feed(start_line(769))
        h.advance_to(9.0)
        self.assertNotIn("LINK_DOWN", h.log_text())
        h.advance_to(2.0)
        self.assertIn("LINK_DOWN timeout", h.log_text())
        self.assertTrue(h.state()["last_pause"]["timeout"])

    def test_link_down_without_blackening_logs_none(self):
        h = Harness(self)
        h.clock.t = fixture_epoch()
        h.feed("Dec 28 17:34:10.992137 " + start_line(769))
        h.feed("Dec 28 17:34:12.064254 dtremotedisplayd(CoreDeviceUtilities)[499] <Notice>: "
               "MediaStreamStopAction.invoke: asking MediaStreamManager to stop streams, "
               "using: StopRequest(stopAll: true, identifiers: nil).", dt=1.0)
        h.advance_to(11.0)
        self.assertRegex(h.log_text(), r"LINK_DOWN event=start stream_stop_ms=\d+ "
                                       r"blacken_stop_ms=none ")


class ReadyTests(unittest.TestCase):
    def _harness_ready_after(self, attempts):
        h = Harness(self)
        state = {"n": 0}

        def run(argv):
            if argv[:1] == ["pgrep"]:
                return (0, "4242\n") if " viewer" not in " ".join(argv) else (0, "4243\n")
            args = list(argv[1:])
            h.runner.commands.append(args)
            if args == ["status"]:
                state["n"] += 1
                if state["n"] >= attempts:
                    return 0, "State     Ready\n"
                return 0, "State     Not Ready\n"
            if args == ["service", "start"]:
                return 0, "started\n"
            if args == ["service", "viewer", "start"]:
                return 0, "viewer started\n"
            if args == ["service", "stop"]:
                return 0, "stopped\n"
            if args == ["service", "viewer", "stop"]:
                return 0, "viewer stopped\n"
            return 0, ""
        h.runner.run = run
        return h

    def test_state_ready_with_multiple_spaces_is_ok(self):
        h = self._harness_ready_after(1)
        h.feed(start_line(769))
        h.advance_to(1.0)
        h.feed(end_line(769))
        h.advance_to(3.0)
        text = h.log_text()
        self.assertRegex(text, r"RESUME ok=true ready_ms=\d+ latency_ms=\d+ "
                               r"reason=released started=daemon,viewer")
        self.assertFalse(h.watcher.paused)

    def test_never_ready_times_out_after_90s_with_backoff(self):
        h = self._harness_ready_after(10 ** 6)
        h.feed(start_line(769))
        h.advance_to(1.0)
        h.feed(end_line(769))
        h.clock.sleeps[:] = []
        start = h.clock.now()
        h.advance_to(3.0)
        text = h.log_text()
        self.assertIn("RESUME ok=false ready_ms=none", text)
        self.assertGreaterEqual(h.clock.now() - start, 90.0)
        self.assertEqual(h.clock.sleeps[:6], [0.5, 1.0, 2.0, 4.0, 5.0, 5.0])
        self.assertAlmostEqual(sum(h.clock.sleeps), 90.0, delta=0.01)

    def test_ready_ms_reported_from_start(self):
        h = self._harness_ready_after(4)
        h.feed(start_line(769))
        h.advance_to(1.0)
        h.feed(end_line(769))
        h.clock.sleeps[:] = []
        h.advance_to(3.0)
        m = re.search(r"RESUME ok=true ready_ms=(\d+)", h.log_text())
        self.assertIsNotNone(m, h.log_text())
        self.assertEqual(int(m.group(1)), 3500)


class ConcurrencyTests(unittest.TestCase):
    def test_logger_lines_match_iso_millis_format(self):
        buf = io.StringIO()
        log = icw.Logger(buf)
        for i in range(3):
            log("line %d" % i)
        lines = buf.getvalue().splitlines()
        self.assertEqual(len(lines), 3)
        for line in lines:
            self.assertRegex(line, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}[+-]\d\d:\d\d ")
        h = Harness(self)
        h.feed(start_line(769))
        h.ctl.wait_workers(5.0)
        for line in h.log_text().splitlines():
            self.assertRegex(line, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}[+-]\d\d:\d\d ")
        self.assertRegex(h.state()["since"],
                         r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}[+-]\d\d:\d\d$")

    def test_lines_consumed_while_slow_pause_runs(self):
        import threading as _th
        import time as _time
        h = Harness(self)
        h.ctl.prearm.refresh()
        gate = _th.Event()
        orig_run = h.runner.run

        def slow_run(argv):
            if argv[1:] == ["service", "stop"]:
                gate.wait(5.0)
            return orig_run(argv)
        h.runner.run = slow_run
        h.feed(start_line(769))
        self.assertTrue(h.watcher.paused)
        self.assertEqual(h.killer.calls, [(4242, signal.SIGTERM)])
        # the reader keeps consuming lines while the bootout subprocess blocks
        h.feed("Dec 28 12:00:00.000000 SpringBoard[37] <Notice>: unrelated chatter", dt=0.2)
        h.feed(end_line(769), dt=0.2)
        self.assertIn("CAMERA_END key=769:com.apple.camera", h.log_text())
        self.assertTrue(h.ctl.pause_busy, "bootout still running in the worker")
        for _ in range(20):
            h.clock.t += 0.25
            h.watcher.tick(h.clock.now())
        self.assertTrue(h.watcher.paused, "no RESUME until the pause work finished")
        self.assertEqual(h.runner.mutating(), [])
        gate.set()
        h.ctl.wait_workers(5.0)
        h.advance_to(0.5)
        self.assertEqual(h.runner.mutating(), [
            ["service", "stop"], ["service", "viewer", "stop"],
            ["service", "start"], ["service", "viewer", "start"]])
        self.assertFalse(h.watcher.paused)
        self.assertEqual(h.log_text().count(" RESUME ok=true"), 1)


class ParserTests(unittest.TestCase):
    def test_logD_exact_sequence_for_clients(self):
        lines = read_fixture("logD_trials.txt")
        events = []
        for line in lines:
            for ev in icw.parse_line(line, make_cfg()):
                events.append((ev["kind"], ev["key"], ev["transition"]))
        starts = [e for e in events if e[0] == "start"]
        ends = [e for e in events if e[0] == "end"]
        # 752 only shows the tail of a session (Stopping -> Idle) in this fixture
        self.assertEqual([e for e in events if e[1] == "752:com.apple.camera"],
                         [("end", "752:com.apple.camera", "Stopping Running -> Idle")])
        # the exact start/end order for the three clients the spec calls out
        three = [e for e in events
                 if e[0] in ("start", "end") and e[1].split(":")[0] in ("752", "769", "803")]
        self.assertEqual(three, [
            ("end", "752:com.apple.camera", "Stopping Running -> Idle"),
            ("start", "769:com.apple.camera", "Starting Running -> Running"),
            ("end", "769:com.apple.camera", "Stopping Running -> Idle"),
            ("start", "803:com.apple.camera", "Idle -> Starting Running"),
            ("start", "803:com.apple.camera", "Starting Running -> Running"),
            ("end", "803:com.apple.camera", "Stopping Running -> Idle")])
        # every camera session in the fixture is closed again
        self.assertEqual(len([e for e in events if e[0] == "end"]), 6)
        info_kinds = set(e[0] for e in events if e[1] is None)
        self.assertTrue(info_kinds <= {"blacken_start", "blacken_stop",
                                       "stream_start", "stream_stop", "muted"})
        self.assertIn("blacken_stop", info_kinds)
        self.assertIn("muted", info_kinds)

    def test_date_prefixed_and_bare_lines_parse(self):
        bare = start_line(769)
        dated = "Dec 28 " + bare
        a = icw.parse_line(bare, make_cfg())
        b = icw.parse_line(dated, make_cfg())
        self.assertEqual(a, b)
        self.assertEqual(a[0]["kind"], "start")

    def test_logA_session_start_parses(self):
        kinds = []
        for line in read_fixture("logA_session.txt"):
            for ev in icw.parse_line(line, make_cfg()):
                kinds.append((ev["kind"], ev["key"]))
        self.assertIn(("start", "597:com.apple.camera"), kinds)

    def test_disallowed_line_parses(self):
        events = icw.parse_line(DISALLOWED, make_cfg())
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["kind"], "disallowed")
        self.assertEqual(events[0]["key"], icw.DISALLOWED_KEY)

    def test_informational_lines(self):
        lines = read_fixture("logC_conflict.txt")
        kinds = set()
        for line in lines:
            for ev in icw.parse_line(line, make_cfg()):
                kinds.add(ev["kind"])
        self.assertIn("stream_start", kinds)
        self.assertIn("stream_stop", kinds)
        self.assertIn("disallowed", kinds)

    def test_prewarming_and_ignored_clients(self):
        self.assertEqual(icw.parse_line(start_line(transition="Idle -> Starting Running") +
                                        " prewarming:1", make_cfg()), [])
        self.assertEqual(icw.parse_line(start_line(700, "com.apple.BiometricKit"), make_cfg()), [])
        self.assertEqual(icw.parse_line(start_line(701, "com.apple.pearl"), make_cfg()), [])
        self.assertEqual(icw.parse_line(start_line(702, "com.apple.continuity"), make_cfg()), [])
        cfg = make_cfg(ignore_clients=["zoom"])
        self.assertEqual(icw.parse_line(start_line(703, "us.zoom.xos"), cfg), [])
        self.assertTrue(icw.parse_line(start_line(704, "us.zoom.xos"), make_cfg()))


class ReplayTests(unittest.TestCase):
    def test_b_replay_logD_one_pause_per_session_one_resume_after_grace(self):
        h = Harness(self)
        replay(h, read_fixture("logD_trials.txt"))
        h.advance_to(10.0)
        text = h.log_text()
        # logD holds six camera sessions (769, 803, 824, 832, 834, 837);
        # the last one (837) never logs an Idle, so it resumes by fallback.
        self.assertEqual(text.count(" PAUSE key="), 6, text)
        self.assertEqual(text.count(" RESUME ok=true"), 5, text)
        self.assertTrue(h.watcher.paused)
        h.advance_to(700.0)
        self.assertFalse(h.watcher.paused)
        self.assertEqual(h.log_text().count("FALLBACK_RESUME reason=quiet"), 1)
        self.assertEqual(h.log_text().count(" RESUME ok=true"), 6)
        mut = h.runner.mutating()
        expected = []
        for _ in range(6):
            expected += [["service", "stop"], ["service", "viewer", "stop"],
                         ["service", "start"], ["service", "viewer", "start"]]
        self.assertEqual(mut, expected)
        self.assertFalse(h.state()["paused"])
        self.assertEqual(h.state()["stopped"], [])

    def test_b_resume_happens_only_after_grace(self):
        h = Harness(self, release_grace_s=5.0)
        h.feed(start_line(769))
        h.advance_to(1.0)
        self.assertTrue(h.watcher.paused)
        h.feed(end_line(769))
        h.advance_to(3.0)
        self.assertTrue(h.watcher.paused, "must still be paused inside grace period")
        h.advance_to(3.0)
        self.assertFalse(h.watcher.paused)
        self.assertEqual(h.log_text().count(" RESUME ok=true"), 1)

    def test_c_disallowed_alone_pauses(self):
        h = Harness(self)
        replay(h, read_fixture("logC_conflict.txt"))
        h.advance_to(3.0)
        text = h.log_text()
        self.assertEqual(text.count(" PAUSE key="), 1, text)
        self.assertEqual(text.count("FALLBACK_RESUME"), 0, text)
        self.assertEqual(h.runner.mutating(), [
            ["service", "stop"], ["service", "viewer", "stop"]])
        # no camera session Idle in logC: the synthetic key holds until an Idle
        self.assertTrue(h.watcher.paused)
        h.feed(end_line(752))
        h.advance_to(3.0)
        self.assertFalse(h.watcher.paused)
        self.assertEqual(h.runner.mutating(), [
            ["service", "stop"], ["service", "viewer", "stop"],
            ["service", "start"], ["service", "viewer", "start"]])
        self.assertEqual(h.log_text().count(" RESUME ok=true"), 1)

    def test_j_overlapping_sessions_resume_after_both_idle(self):
        h = Harness(self, release_grace_s=2.0)
        h.feed(start_line(769))
        h.feed(start_line(803), dt=1.0)
        h.advance_to(1.0)
        self.assertEqual(h.log_text().count(" PAUSE key="), 1)
        h.feed(end_line(769), dt=1.0)
        h.advance_to(4.0)
        self.assertTrue(h.watcher.paused, "803 still holds the camera")
        self.assertEqual(h.log_text().count(" RESUME ok="), 0)
        h.feed(end_line(803))
        h.advance_to(1.0)
        self.assertTrue(h.watcher.paused, "grace not elapsed yet")
        h.advance_to(2.0)
        self.assertFalse(h.watcher.paused)
        self.assertEqual(h.log_text().count(" RESUME ok=true"), 1)

    def test_g_ignored_clients_never_pause(self):
        h = Harness(self)
        h.feed(start_line(900, "com.apple.continuity"))
        h.feed(start_line(901, "com.apple.BiometricKit"), dt=0.5)
        h.feed(start_line(902, "com.apple.pearl"), dt=0.5)
        h.advance_to(5.0)
        self.assertFalse(h.watcher.paused)
        self.assertEqual(h.runner.commands, [])
        self.assertEqual(h.log_text().count(" PAUSE key="), 0)

    def test_d_fallback_quiet_without_end(self):
        h = Harness(self, fallback_quiet_s=60.0, max_pause_s=3600.0)
        h.feed(start_line(769))
        h.advance_to(1.0)
        self.assertTrue(h.watcher.paused)
        h.advance_to(50.0)
        self.assertTrue(h.watcher.paused)
        h.advance_to(20.0)
        self.assertFalse(h.watcher.paused)
        text = h.log_text()
        self.assertIn("FALLBACK_RESUME reason=quiet", text)
        self.assertEqual(text.count(" RESUME ok="), 1)
        self.assertEqual(h.runner.mutating(), [
            ["service", "stop"], ["service", "viewer", "stop"],
            ["service", "start"], ["service", "viewer", "start"]])

    def test_d_fallback_max_pause_even_with_chatter(self):
        h = Harness(self, fallback_quiet_s=600.0, max_pause_s=30.0)
        h.feed(start_line(769))
        h.advance_to(1.0)
        self.assertTrue(h.watcher.paused)
        for _ in range(10):
            h.feed("Dec 28 12:00:00.000000 SpringBoard[37] <Notice>: unrelated chatter", dt=2.0)
        self.assertTrue(h.watcher.paused)
        h.advance_to(20.0)
        self.assertFalse(h.watcher.paused)
        self.assertIn("FALLBACK_RESUME reason=max_pause", h.log_text())
        self.assertEqual(h.log_text().count(" RESUME ok="), 1)

    def test_fallback_quiet_resets_on_camera_lines(self):
        h = Harness(self, fallback_quiet_s=10.0, max_pause_s=3600.0)
        h.feed(start_line(769))
        h.advance_to(8.0)
        h.feed(DISALLOWED)
        h.advance_to(8.0)
        self.assertTrue(h.watcher.paused, "camera line resets the quiet timer")
        h.advance_to(4.0)
        self.assertFalse(h.watcher.paused)

    def test_e_daemon_not_running_skips_pause_and_later_start(self):
        h = Harness(self)
        h.runner.daemon = False
        h.feed(start_line(769))
        h.advance_to(2.0)
        self.assertFalse(h.watcher.paused)
        h.feed(end_line(769))
        h.advance_to(5.0)
        text = h.log_text()
        self.assertIn("SKIP_PAUSE daemon-not-running", text)
        self.assertEqual(h.runner.mutating(), [])
        self.assertNotIn("RESUME ok=", text)
        self.assertEqual(h.state()["stopped"], [])

    def test_f_viewer_not_running_is_not_started_on_resume(self):
        h = Harness(self)
        h.runner.viewer = False
        h.feed(start_line(769))
        h.advance_to(1.0)
        self.assertTrue(h.watcher.paused)
        h.feed(end_line(769))
        h.advance_to(3.0)
        self.assertFalse(h.watcher.paused)
        self.assertEqual(h.runner.mutating(), [
            ["service", "stop"], ["service", "start"]])
        self.assertIn("stopped=daemon", h.log_text())
        self.assertNotIn(["service", "viewer", "start"], h.runner.commands)

    def test_h_stream_ended_while_paused_resumes(self):
        h = Harness(self)
        h.feed(start_line(769))
        h.advance_to(1.0)
        self.assertTrue(h.watcher.paused)
        h.watcher.stream_ended(h.clock.now())
        self.assertFalse(h.watcher.paused)
        self.assertEqual(h.runner.mutating(), [
            ["service", "stop"], ["service", "viewer", "stop"],
            ["service", "start"], ["service", "viewer", "start"]])
        self.assertIn("STREAM_ENDED", h.log_text())

    def test_i_sigterm_while_paused_resumes(self):
        h = Harness(self)
        h.feed(start_line(769))
        h.advance_to(1.0)
        self.assertTrue(h.watcher.paused)
        calls = []

        def handler(signum, _frame):
            calls.append(signum)
            h.watcher.shutdown("SIGTERM")

        old = signal.getsignal(signal.SIGTERM)
        try:
            signal.signal(signal.SIGTERM, handler)
            os.kill(os.getpid(), signal.SIGTERM)
        finally:
            signal.signal(signal.SIGTERM, old)
        self.assertEqual(calls, [signal.SIGTERM])
        self.assertFalse(h.watcher.paused)
        self.assertIn("FORCE_RESUME reason=SIGTERM", h.log_text())
        self.assertEqual(h.runner.mutating(), [
            ["service", "stop"], ["service", "viewer", "stop"],
            ["service", "start"], ["service", "viewer", "start"]])

    def test_sigterm_when_not_paused_issues_no_commands(self):
        h = Harness(self)
        self.assertFalse(h.watcher.shutdown("SIGTERM"))
        self.assertEqual(h.runner.commands, [])


class MiscTests(unittest.TestCase):
    def test_state_file_written_atomically_with_fields(self):
        h = Harness(self)
        h.feed(start_line(769))
        h.advance_to(1.0)
        state = h.state()
        self.assertTrue(state["paused"])
        self.assertEqual(state["reason"], "camera")
        self.assertEqual(state["held"], ["769:com.apple.camera"])
        self.assertEqual(state["stopped"], ["daemon", "viewer"])
        self.assertIsInstance(state["pid"], int)
        self.assertIn("T", state["since"])
        self.assertTrue(icw.iso(h.clock.now()).endswith(
            icw.iso(h.clock.now())[-6:]))
        h.feed(end_line(769))
        h.advance_to(3.0)
        state = h.state()
        self.assertFalse(state["paused"])
        self.assertIsNone(state["reason"])
        self.assertEqual(state["stopped"], [])

    def test_pause_log_has_latency(self):
        h = Harness(self)
        h.feed(start_line(769))
        h.advance_to(1.0)
        self.assertRegex(h.log_text(),
                         r"PAUSE key=769:com\.apple\.camera reason=camera "
                         r"sigterm_ms=\d+ bootout_ms=\d+ viewer_ms=\d+ stopped=daemon,viewer")

    def test_once_resume_uses_state_file(self):
        h = Harness(self)
        icw.write_state(h.state_path, {
            "paused": True, "since": icw.iso(h.clock.now()), "reason": "camera",
            "held": ["769:com.apple.camera"], "stopped": ["daemon", "viewer"],
            "last_event": icw.iso(h.clock.now()), "pid": 1})
        log = icw.Logger(io.StringIO())
        rc = icw.once_resume(h.cfg, clock=h.clock, runner=h.runner, log=log,
                             state_path=h.state_path)
        self.assertEqual(rc, 0)
        self.assertEqual(h.runner.mutating(), [
            ["service", "start"], ["service", "viewer", "start"]])
        self.assertFalse(icw.read_state(h.state_path)["paused"])

    def test_status_prints_state(self):
        h = Harness(self)
        icw.write_state(h.state_path, {"paused": False, "held": []})
        out = io.StringIO()
        self.assertEqual(icw.print_status(h.state_path, out), 0)
        self.assertEqual(json.loads(out.getvalue())["paused"], False)

    def test_disabled_config_only_watches(self):
        h = Harness(self, enabled=False)
        h.feed(start_line(769))
        h.advance_to(1.0)
        self.assertEqual(h.runner.commands, [])
        self.assertIn("would-PAUSE", h.log_text())
        h.feed(end_line(769))
        h.advance_to(3.0)
        self.assertEqual(h.runner.commands, [])
        self.assertIn("would-RESUME", h.log_text())

    def test_debounce_delays_pause(self):
        h = Harness(self, start_debounce_s=3.0)
        h.feed(start_line(769))
        h.advance_to(1.0)
        self.assertFalse(h.watcher.paused)
        h.feed(end_line(769))
        h.advance_to(5.0)
        self.assertFalse(h.watcher.paused)
        self.assertEqual(h.runner.commands, [])

    def test_debounce_fires_when_still_held(self):
        h = Harness(self, start_debounce_s=3.0)
        h.feed(start_line(769))
        h.advance_to(2.0)
        self.assertFalse(h.watcher.paused)
        h.advance_to(2.0)
        self.assertTrue(h.watcher.paused)
        self.assertEqual(h.log_text().count(" PAUSE key="), 1)

    def test_log_rotate_keeps_one_old_file(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "camera-watcher.log")
        with open(path, "w") as fh:
            fh.write("x" * (5 * 1024 * 1024 + 10))
        self.assertTrue(icw.log_rotate(path))
        self.assertFalse(os.path.exists(path))
        self.assertTrue(os.path.exists(path + ".1"))
        with open(path, "w") as fh:
            fh.write("x" * (5 * 1024 * 1024 + 10))
        self.assertTrue(icw.log_rotate(path))
        self.assertTrue(os.path.exists(path + ".1"))
        self.assertFalse(os.path.exists(path + ".2"))

    def test_load_config_reads_json_and_defaults(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = os.path.join(tmp.name, "cfg.json")
        with open(path, "w") as fh:
            json.dump({"release_grace_s": 4.5, "ignore_clients": ["zoom"]}, fh)
        cfg = icw.load_config(path)
        self.assertEqual(cfg["release_grace_s"], 4.5)
        self.assertEqual(cfg["ignore_clients"], ["zoom"])
        self.assertEqual(cfg["udid"], "<DEVICE_ID>")
        self.assertEqual(cfg["enabled"], True)
        missing = icw.load_config(os.path.join(tmp.name, "nope.json"))
        self.assertEqual(missing["fallback_quiet_s"], 600.0)

    def test_idevicesyslog_argv(self):
        argv = icw.idevicesyslog_argv(make_cfg())
        self.assertEqual(argv[:2], ["/fake/bin/idevicesyslog", "-u"])
        self.assertIn("--no-colors", argv)

    def test_plist_matches_spec(self):
        with open(os.path.join(HERE, "com.hark.iphone-camera-watcher.plist"), "rb") as fh:
            data = plistlib.load(fh)
        self.assertEqual(data["Label"], "com.hark.iphone-camera-watcher")
        self.assertEqual(data["ProgramArguments"],
                         ["/usr/bin/python3", "/Users/YOUR_USER/.agents/bin/iphone-camera-watcher.py"])
        self.assertIs(data["RunAtLoad"], True)
        self.assertIs(data["KeepAlive"], True)
        self.assertEqual(data["ThrottleInterval"], 10)
        self.assertEqual(data["StandardOutPath"],
                         "/Users/YOUR_USER/Library/Logs/iphone-control/camera-watcher.log")

    def test_logger_iso_time_with_offset(self):
        buf = io.StringIO()
        icw.Logger(buf)("hello")
        line = buf.getvalue().strip()
        self.assertTrue(line.endswith(" hello"))
        stamp = line.split(" ", 1)[0]
        self.assertRegex(stamp, r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}[+-]\d{2}:\d{2}$")


if __name__ == "__main__":
    unittest.main(verbosity=2)
