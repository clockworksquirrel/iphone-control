#!/usr/bin/env python3
"""iphone-camera-watcher: pause iphone-control while the iPhone camera is in use.

Watches the iPhone device log (idevicesyslog, read-only) and stops the
iphone-control daemon + viewer while any app holds the camera, then starts
them again when the camera is released.  Standard library only, Python 3.9+.
"""
import datetime
import json
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time

DEFAULT_CONFIG_PATH = "~/.agents/config/iphone-camera-watcher.json"
DEFAULT_LOG_FILE = "~/Library/Logs/iphone-control/camera-watcher.log"
DEFAULT_STATE_FILE = "~/Library/Application Support/iphone-camera-watcher/state.json"
DISALLOWED_KEY = "disallowed"
IGNORED_SUBSTRINGS = ("continuity", "biometrickit", "pearl")
LOG_MAX_BYTES = 5 * 1024 * 1024
CMD_TIMEOUT = 30.0

DEFAULTS = {
    "udid": "<DEVICE_ID>",
    "idevicesyslog": "/opt/homebrew/bin/idevicesyslog",
    "iphone_control": "/Users/YOUR_USER/.local/bin/iphone-control",
    "start_debounce_s": 0.0,
    "release_grace_s": 2.0,
    "fallback_quiet_s": 600.0,
    "max_pause_s": 1800.0,
    "ignore_clients": [],
    "enabled": True,
    "prearm_interval_s": 5.0,
    "daemon_cmdline": "/Users/YOUR_USER/.local/bin/iphone-control daemon",
    "early_triggers": True,
    "intent_bundles": ["com.apple.camera"],
    "intent_confirm_s": 5.0,
    "resume_ready_timeout_s": 90.0,
}

def iso(ts):
    """ISO 8601 timestamp with milliseconds and UTC offset (or None)."""
    if ts is None:
        return None
    return datetime.datetime.fromtimestamp(ts).astimezone().isoformat(timespec="milliseconds")

_MONTHS = {"Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "May": 5, "Jun": 6,
           "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12}
_PHONE_TS_RE = re.compile(
    r"^(?:([A-Z][a-z]{2})\s+(\d{1,2})\s+)?(\d\d):(\d\d):(\d\d)(?:\.(\d{1,6}))?(?=\s)")

def parse_phone_ts(line, now=None):
    """Phone timestamp at the start of an idevicesyslog line as a POSIX time.

    Accepts 'Dec 28 17:34:10.992137 ...' and '17:34:10.992137 ...' (no date:
    today).  Continuation lines (leading whitespace / no timestamp) -> None.
    """
    if not line or line[0].isspace():
        return None
    m = _PHONE_TS_RE.match(line)
    if not m:
        return None
    mon, day, hh, mm, ss, frac = m.groups()
    now = time.time() if now is None else now
    today = datetime.datetime.fromtimestamp(now)
    if mon:
        month = _MONTHS.get(mon)
        if month is None or day is None:
            return None
        year, day = today.year, int(day)
    else:
        year, month, day = today.year, today.month, today.day
    usec = int((frac or "0").ljust(6, "0")[:6])
    try:
        dt = datetime.datetime(year, month, day, int(hh), int(mm), int(ss), usec)
    except ValueError:
        return None
    if dt.timestamp() - now > 86400.0:
        try:
            dt = dt.replace(year=year - 1)
        except ValueError:
            return None
    return dt.timestamp()

def load_config(path=None):
    cfg = dict(DEFAULTS)
    if path is None:
        path = os.environ.get("IPHONE_CAMERA_WATCHER_CONFIG") or DEFAULT_CONFIG_PATH
    path = os.path.expanduser(path)
    try:
        with open(path, "r") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            for key, value in data.items():
                cfg[key] = value
    except FileNotFoundError:
        pass
    except Exception as exc:  # bad JSON etc: keep defaults
        sys.stderr.write("config error (%s): %r\n" % (path, exc))
    return cfg

class SystemClock:
    def now(self):
        return time.time()

    def sleep(self, seconds):
        if seconds > 0:
            time.sleep(seconds)

class SubprocessRunner:
    """Runs a command with a 30 s timeout; returns (returncode, output)."""

    def __init__(self, timeout=CMD_TIMEOUT):
        self.timeout = timeout

    def run(self, argv):
        try:
            proc = subprocess.run(
                argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                timeout=self.timeout, text=True, errors="replace")
            return proc.returncode, proc.stdout or ""
        except FileNotFoundError as exc:
            return 127, str(exc)
        except subprocess.TimeoutExpired:
            return 124, "timeout after %ss" % self.timeout
        except Exception as exc:  # pragma: no cover - defensive
            return 1, repr(exc)

# ---------------------------------------------------------------- log parsing

_SESSION_RE = re.compile(
    r"captureSession_transitionToSessionStatus:\s*<([^<>\[\]]*)\[(-?\d+)\]\[([^\]]+)\]>\s*(.*?)\s*$")
_PENDING_KEY = "pending:%s"
_DISALLOWED = "Remote device control is disallowed as microphone is in use by client"
_TRANS = "captureSession_transitionToSessionStatus:"
_BLACKEN = "setBlackenFramesForContinuityDisplayConnected"
_MUTED = "IsInputMutedBecauseDeviceIsRemoteControlled(): 1"

START_KINDS = ("start", "disallowed", "intent")
_READY_RE = re.compile(r"^\s*State\s+Ready", re.MULTILINE)
END_KINDS = ("end",)
INFO_KINDS = ("blacken_start", "blacken_stop", "stream_start", "stream_stop", "muted")

def is_ignored(client, cfg):
    low = (client or "").lower()
    for word in IGNORED_SUBSTRINGS:
        if word in low:
            return True
    for word in (cfg or {}).get("ignore_clients") or []:
        if word and str(word).lower() in low:
            return True
    return False

_PROC_RE = re.compile(
    r"^(?:[A-Z][a-z]{2}\s+\d{1,2}\s+\d\d:\d\d:\d\d(?:\.\d+)?\s+"
    r"|\d\d:\d\d:\d\d(?:\.\d+)?\s+)?([^\s\[]+)")

def parse_intent(line, cfg=None):
    """SpringBoard 'open the Camera app' request -> an early `intent` event."""
    if not line or line[0].isspace() or "SpringBoard" not in line:
        return None
    if _TRANS in line or _BLACKEN in line:
        return None
    m = _PROC_RE.match(line)
    if not m or not m.group(1).startswith("SpringBoard"):
        return None
    if not any(s in line for s in ("Received request to open ", "Executing request:")):
        return None
    for bundle in (cfg or {}).get("intent_bundles") or []:
        if not bundle:
            continue
        if ('Received request to open "%s"' % bundle) in line:
            return {"kind": "intent", "key": "intent:%s" % bundle,
                    "client": bundle, "transition": "open-request"}
        if "Executing request:" in line and (
                "OpenApplication(sceneID:%s-default)" % bundle) in line:
            return {"kind": "intent", "key": "intent:%s" % bundle,
                    "client": bundle, "transition": "executing-open"}
    return None

def parse_line(line, cfg=None):
    """Parse one idevicesyslog line into a list of event dicts (cheap checks first)."""
    if not line:
        return []
    if "prewarming:1" in line:
        return []
    if (cfg or {}).get("early_triggers", True):
        intent = parse_intent(line, cfg)
        if intent:
            return [intent]
    if _DISALLOWED in line:
        return [{"kind": "disallowed", "key": DISALLOWED_KEY,
                 "client": "disallowed", "transition": "disallowed"}]
    if _TRANS in line and "cameracaptured" in line:
        m = _SESSION_RE.search(line)
        if not m:
            return []
        ptr, pid, bundle, transition = m.groups()
        transition = transition.strip()
        client = "%s:%s" % (pid, bundle)
        if is_ignored(bundle, cfg):
            return []
        if transition.endswith("-> Starting Running") or transition.endswith("-> Running"):
            kind = "start"
        elif transition.endswith("-> Idle"):
            kind = "end"
        else:
            return []
        pending = (pid == "-1" or bundle == "(null)")
        if pending:
            # SPEC-SPEED2: cold-start first session line names no client yet.
            return [{"kind": kind, "key": _PENDING_KEY % (ptr or "unknown"),
                     "client": bundle, "transition": transition,
                     "pending": True, "session": ptr}]
        return [{"kind": kind, "key": client, "client": bundle,
                 "transition": transition, "session": ptr}]
    if _BLACKEN in line:
        if "Will start blackening frames" in line:
            return [{"kind": "blacken_start", "key": None, "client": None,
                     "transition": "blacken-start"}]
        if "Will stop blackening frames" in line:
            return [{"kind": "blacken_stop", "key": None, "client": None,
                     "transition": "blacken-stop"}]
        return []
    if "dtremotedisplayd" in line:
        if "type=MediaStreamStartActionImplementation" in line:
            return [{"kind": "stream_start", "key": None, "client": None,
                     "transition": "stream-start"}]
        if "type=MediaStreamStopActionImplementation" in line:
            return [{"kind": "stream_stop", "key": None, "client": None,
                     "transition": "stream-stop"}]
        return []
    if _MUTED in line:
        return [{"kind": "muted", "key": None, "client": None,
                 "transition": "input-muted"}]
    return []

# ---------------------------------------------------------------- state file

def read_state(path):
    try:
        with open(os.path.expanduser(path), "r") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return None

def write_state(path, data):
    path = os.path.expanduser(path)
    directory = os.path.dirname(path)
    try:
        os.makedirs(directory, exist_ok=True)
    except Exception:
        pass
    tmp = path + ".tmp.%d" % os.getpid()
    with open(tmp, "w") as fh:
        json.dump(data, fh, indent=2, sort_keys=True)
        fh.write("\n")
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)

def log_rotate(log_path, max_bytes=LOG_MAX_BYTES):
    """If the log file is over the limit on startup, rename it to .1 (keep one)."""
    if not log_path:
        return False
    path = os.path.expanduser(log_path)
    try:
        if os.path.getsize(path) > max_bytes:
            os.replace(path, path + ".1")
            return True
    except OSError:
        pass
    return False

class Logger:
    def __init__(self, stream=None):
        self.stream = stream or sys.stdout
        self._lock = threading.Lock()

    def __call__(self, message):
        line = "%s %s" % (iso(time.time()), message)
        with self._lock:
            try:
                self.stream.write(line + "\n")
                self.stream.flush()
            except Exception:
                pass

# ---------------------------------------------------------------- pre-arm cache

class PreArm:
    """Background cache of {daemon_pid, daemon_running, viewer_running, checked_at}."""

    def __init__(self, cfg, clock, runner, log):
        self.cfg = cfg
        self.clock = clock
        self.runner = runner
        self.log = log
        self.lock = threading.Lock()
        self.cache = {"daemon_pid": None, "daemon_running": False,
                      "viewer_running": False, "checked_at": None}
        self._stop = threading.Event()
        self._thread = None

    def _pgrep(self, args):
        rc, out = self.runner.run(["pgrep"] + list(args))
        for line in (out or "").splitlines():
            line = line.strip()
            if line.isdigit():
                return int(line)
        return None

    def refresh(self):
        daemon_pid = self._pgrep(["-fx", self.cfg["daemon_cmdline"]])
        viewer_pid = self._pgrep(["-f", "%s viewer" % self.cfg["iphone_control"]])
        cache = {"daemon_pid": daemon_pid,
                 "daemon_running": daemon_pid is not None,
                 "viewer_running": viewer_pid is not None,
                 "checked_at": self.clock.now()}
        with self.lock:
            self.cache = cache
        return dict(cache)

    def get(self):
        with self.lock:
            return dict(self.cache)

    def set_cache(self, **kw):
        with self.lock:
            self.cache.update(kw)

    def start(self):
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self):
        interval = float(self.cfg.get("prearm_interval_s", 5.0))
        while not self._stop.is_set():
            try:
                self.refresh()
            except Exception as exc:  # pragma: no cover - defensive
                self.log("PREARM_ERROR %r" % (exc,))
            self._stop.wait(max(0.05, interval))

    def stop(self):
        self._stop.set()

# ---------------------------------------------------------------- actions

class Controller:
    """PAUSE / RESUME actions around the iphone-control CLI."""

    def __init__(self, cfg, runner, clock, log, state_path, killer=None, prearm=None):
        self.cfg = cfg
        self.runner = runner
        self.clock = clock
        self.log = log
        self.state_path = state_path
        self.killer = killer or os.kill
        self.prearm = prearm
        self.stopped = []
        self.paused = False
        self.since = None
        self.last_pause = None
        self.last_event = None
        self.on_resumed = None
        self.on_pause_done = None
        self._link_watch = None
        self._work_lock = threading.Lock()
        self._work_threads = []
        self._state_lock = threading.Lock()
        self.pause_busy = False

    def _ic(self, *args):
        return [self.cfg["iphone_control"]] + list(args)

    def service_status(self):
        rc, out = self.runner.run(self._ic("service", "status"))
        daemon = any("Daemon" in l and "running" in l for l in out.splitlines())
        viewer = any("Viewer" in l and "running" in l for l in out.splitlines())
        return daemon, viewer

    def _spawn(self, target):
        t = threading.Thread(target=target, daemon=True)
        self._work_threads.append(t)
        t.start()
        return t

    def wait_workers(self, timeout=5.0):
        for t in list(self._work_threads):
            t.join(timeout)
        self._work_threads = [t for t in self._work_threads if t.is_alive()]

    def _stop_daemon(self, cache_fresh):
        """SIGTERM the daemon (graceful only, never SIGKILL). Returns (pid, fresh)."""
        cache = self.prearm.get() if self.prearm else {}
        pid = cache.get("daemon_pid")
        if not cache_fresh and self.prearm:
            pid = self.prearm.refresh().get("daemon_pid")
        if pid is not None:
            try:
                self.killer(int(pid), signal.SIGTERM)
            except OSError as exc:
                self.log("SIGTERM_ERROR pid=%s %r" % (pid, exc))
                pid = None
        return pid

    def pause(self, reason, held_keys, event_ts=None, event=None):
        """Fast path: SIGTERM the cached daemon pid, then bootout in a worker."""
        now = self.clock.now()
        event_ts = now if event_ts is None else event_ts
        key = ",".join(sorted(held_keys)) or reason
        cache = self.prearm.get() if self.prearm else {}
        checked = cache.get("checked_at")
        interval = float(self.cfg.get("prearm_interval_s", 5.0))
        fresh = checked is not None and (now - checked) <= 2.0 * interval
        pid = self._stop_daemon(fresh)
        t_sig = self.clock.now()
        if pid is None:
            self.log("SKIP_PAUSE daemon-not-running reason=%s" % reason)
            self.stopped = []
            self.save_state(held_keys, None)
            return False
        viewer = bool(self.prearm.get().get("viewer_running")) if self.prearm else False
        stopped = ["daemon"] + (["viewer"] if viewer else [])
        self.stopped = stopped
        self.paused = True
        self.since = now
        self.last_event = event
        self._start_link_watch(key, event)
        self.save_state(held_keys, reason)
        sigterm_ms = int(max(0.0, t_sig - event_ts) * 1000)

        def work():
            try:
                t0 = self.clock.now()
                self.runner.run(self._ic("service", "stop"))
                bootout_ms = int(max(0.0, self.clock.now() - t0) * 1000)
                viewer_ms = 0
                if viewer:
                    t1 = self.clock.now()
                    self.runner.run(self._ic("service", "viewer", "stop"))
                    viewer_ms = int(max(0.0, self.clock.now() - t1) * 1000)
                if self.prearm:
                    self.prearm.set_cache(daemon_pid=None, daemon_running=False,
                                          viewer_running=False)
                self.log("PAUSE key=%s reason=%s sigterm_ms=%d bootout_ms=%d "
                         "viewer_ms=%d stopped=%s" % (
                             key, reason, sigterm_ms, bootout_ms, viewer_ms,
                             ",".join(stopped)))
                self.save_state(held_keys, reason)
            finally:
                self.pause_busy = False
                if self.on_pause_done:
                    self.on_pause_done()

        self.pause_busy = True
        self._spawn(work)
        return True

    # -- link-down metric (phone clock)
    def _start_link_watch(self, key, event):
        now = self.clock.now()
        self._link_watch = {
            "key": key, "event_kind": (event or {}).get("kind") or "unknown",
            "event_phone_ts": (event or {}).get("phone_ts"),
            "event_recv": (event or {}).get("recv") or now,
            "deadline": now + 10.0, "stream_stop_phone_ts": None,
            "blacken_stop_phone_ts": None}

    def on_line(self, line):
        w = self._link_watch
        if w is None:
            return
        if "MediaStreamStopAction.invoke: asking MediaStreamManager to stop streams" in line \
                or "type=MediaStreamStopActionImplementation" in line:
            if w["stream_stop_phone_ts"] is None:
                w["stream_stop_phone_ts"] = parse_phone_ts(line, self.clock.now())
        elif "Will stop blackening frames" in line:
            if w["blacken_stop_phone_ts"] is None:
                w["blacken_stop_phone_ts"] = parse_phone_ts(line, self.clock.now())

    def tick_link(self, now):
        w = self._link_watch
        if w is None or now < w["deadline"]:
            return
        self._link_watch = None
        ev_ts = w["event_phone_ts"]
        if ev_ts is None or w["stream_stop_phone_ts"] is None:
            self.last_pause = {"event": w["event_kind"], "timeout": True}
            self.log("LINK_DOWN timeout event=%s" % w["event_kind"])
            self.save_state(self._held_keys_snapshot(), self._reason_snapshot())
            return
        stream_ms = int(round((w["stream_stop_phone_ts"] - ev_ts) * 1000))
        blacken_ms = None
        if w["blacken_stop_phone_ts"] is not None:
            blacken_ms = int(round((w["blacken_stop_phone_ts"] - ev_ts) * 1000))
        recv_lag_ms = int(round((w["event_recv"] - ev_ts) * 1000))
        sigterm_ms = None
        if self.since is not None:
            sigterm_ms = int(round((self.since - w["event_recv"]) * 1000))
        self.last_pause = {"event": w["event_kind"], "stream_stop_ms": stream_ms,
                           "blacken_stop_ms": blacken_ms, "recv_lag_ms": recv_lag_ms,
                           "sigterm_ms": sigterm_ms, "timeout": False}
        self.log("LINK_DOWN event=%s stream_stop_ms=%d blacken_stop_ms=%s "
                 "recv_lag_ms=%d sigterm_ms=%s" % (
                     w["event_kind"], stream_ms,
                     "none" if blacken_ms is None else str(blacken_ms),
                     recv_lag_ms, "none" if sigterm_ms is None else str(sigterm_ms)))
        self.save_state(self._held_keys_snapshot(), self._reason_snapshot())

    def reanchor_link_watch(self, event):
        """An intent-triggered pause is measured from the real session `start`."""
        w = self._link_watch
        if w is None or w["event_kind"] != "intent" or event.get("phone_ts") is None:
            return
        w["event_kind"] = event.get("kind") or "start"
        w["event_phone_ts"] = event.get("phone_ts")
        w["event_recv"] = event.get("recv") or self.clock.now()

    def _held_keys_snapshot(self):
        return list(self._held_keys or [])

    def _reason_snapshot(self):
        return self._reason if self.paused else None

    def save_state(self, held_keys, reason, last_event=None):
        data = {
            "paused": self.paused,
            "since": iso(self.since) if self.since else None,
            "reason": reason if self.paused else None,
            "held": sorted(held_keys),
            "stopped": list(self.stopped),
            "last_event": iso(last_event if last_event else self.clock.now()),
            "pid": os.getpid(),
            "last_pause": self.last_pause,
        }
        self._held_keys = sorted(held_keys)
        self._reason = reason
        with self._state_lock:
            try:
                write_state(self.state_path, data)
            except Exception as exc:
                self.log("STATE_WRITE_ERROR %r" % (exc,))

    def resume(self, reason, held_keys=(), last_event=None):
        """Resume whatever PAUSE stopped. Returns True if anything was resumed."""
        if not self.paused and not self.stopped:
            self.log("SKIP_RESUME nothing-paused reason=%s" % reason)
            return False
        if self._link_watch is not None:
            self.tick_link(self._link_watch["deadline"])
        start_ts = self.clock.now()
        stopped = list(self.stopped)
        if "daemon" in stopped:
            self.runner.run(self._ic("service", "start"))
        if "viewer" in stopped:
            self.runner.run(self._ic("service", "viewer", "start"))
        ok, ready_ms = self._wait_ready(start_ts)
        latency_ms = int(max(0.0, self.clock.now() - start_ts) * 1000)
        self.log("RESUME ok=%s ready_ms=%s latency_ms=%d reason=%s started=%s" % (
            "true" if ok else "false",
            "none" if ready_ms is None else str(ready_ms),
            latency_ms, reason, ",".join(stopped)))
        self.paused = False
        self.since = None
        self.stopped = []
        self.save_state(held_keys, None, last_event=last_event)
        if self.prearm:
            try:
                self.prearm.refresh()
            except Exception as exc:  # pragma: no cover - defensive
                self.log("PREARM_ERROR %r" % (exc,))
        if self.on_resumed:
            self.on_resumed()
        return True

    def _wait_ready(self, start_ts):
        """Poll `iphone-control status` until `^\\s*State\\s+Ready` or timeout."""
        timeout = float(self.cfg.get("resume_ready_timeout_s", 90.0))
        deadline = start_ts + timeout
        backoff = [0.5, 1.0, 2.0, 4.0, 5.0]
        attempt = 0
        while True:
            rc, out = self.runner.run(self._ic("status"))
            if _READY_RE.search(out or ""):
                return True, int(max(0.0, self.clock.now() - start_ts) * 1000)
            if self.clock.now() >= deadline:
                return False, None
            delay = backoff[min(attempt, len(backoff) - 1)]
            attempt += 1
            if self.clock.now() + delay > deadline:
                delay = deadline - self.clock.now()
            self.clock.sleep(delay)

# ---------------------------------------------------------------- state machine

class StateMachine:
    """Turns parsed camera events + clock into PAUSE / RESUME decisions."""

    def __init__(self, cfg, controller, clock, log):
        self.cfg = cfg
        self.ctl = controller
        self.clock = clock
        self.log = log
        self.held = set()
        self.paused = False
        self.pause_started = None
        self.last_camera_ts = None
        self.pending_pause_at = None   # debounce
        self.resume_at = None          # release grace
        self.intent_keys = {}          # key -> confirm deadline
        self.pending_keys = {}         # pending:<ptr> -> {"session": ptr}; no timer
        self.key_sessions = {}         # real key -> session pointer
        self.late_intents = set()      # intent keys seen while a real key was held
        self.lock = threading.RLock()

    def _is_real(self, key):
        return (not key.startswith("intent:") and not key.startswith("pending:")
                and key != DISALLOWED_KEY)

    def _real_held(self):
        return any(self._is_real(k) for k in self.held)

    def _drop_pending(self, session=None):
        """Drop pending:<ptr> key(s): same session pointer, or all when unknown."""
        for key, info in list(self.pending_keys.items()):
            if session is None or info.get("session") == session:
                self.pending_keys.pop(key, None)
                self.held.discard(key)

    # -- helpers
    def _log_event(self, ev):
        if ev["kind"] in INFO_KINDS:
            self.log("INFO kind=%s %s" % (ev["kind"], ev["transition"]))
        elif ev["kind"] == "start":
            self.log("CAMERA_START key=%s transition=%s" % (ev["key"], ev["transition"]))
        elif ev["kind"] == "end":
            self.log("CAMERA_END key=%s transition=%s" % (ev["key"], ev["transition"]))
        elif ev["kind"] == "disallowed":
            self.log("CAMERA_START key=%s transition=disallowed" % ev["key"])
        elif ev["kind"] == "intent":
            self.log("CAMERA_INTENT key=%s transition=%s" % (ev["key"], ev["transition"]))

    def handle(self, ev, now=None):
        with self.lock:
            self._handle(ev, now)

    def _handle(self, ev, now=None):
        now = self.clock.now() if now is None else now
        self._log_event(ev)
        if ev["kind"] in START_KINDS + END_KINDS + INFO_KINDS:
            self.last_camera_ts = now
        kind = ev["kind"]
        if kind == "start":
            if ev.get("pending"):
                key = ev["key"]
                if key not in self.held:
                    self.held.add(key)
                    # SPEC-SPEED3: a pending key has NO timer. It is dropped
                    # only by a real start for the same pointer, a `-> Idle`
                    # line for the same pointer, or the fallback.
                    self.pending_keys[key] = {"session": ev.get("session")}
                    self.resume_at = None
                    self._maybe_schedule_pause(now, ev)
            else:
                self._drop_intents(ev.get("client"))
                self._drop_pending(ev.get("session"))
                self.ctl.reanchor_link_watch(ev)
                key = ev["key"]
                self.key_sessions[key] = ev.get("session")
                if key not in self.held:
                    self.held.add(key)
                    self.resume_at = None
                    self._maybe_schedule_pause(now, ev)
        elif kind == "intent":
            key = ev["key"]
            if key not in self.held:
                self.held.add(key)
                self.intent_keys[key] = now + float(self.cfg.get("intent_confirm_s", 5.0))
                self.resume_at = None
                if self._real_held():
                    # late intent: a real session already holds the pause
                    self.late_intents.add(key)
                else:
                    self._maybe_schedule_pause(now, ev)
        elif kind == "disallowed":
            if DISALLOWED_KEY not in self.held:
                self.held.add(DISALLOWED_KEY)
                self.resume_at = None
                self._maybe_schedule_pause(now, ev)
        elif kind == "end":
            key = ev["key"]
            if key in self.held:
                self.held.discard(key)
            if ev.get("pending"):
                # [-1][(null)] ... -> Idle: clear the pending key and any real
                # key that shares the same session pointer
                self.pending_keys.pop(key, None)
                for rkey, ptr in list(self.key_sessions.items()):
                    if ptr and ptr == ev.get("session"):
                        self.key_sessions.pop(rkey, None)
                        self.held.discard(rkey)
            elif DISALLOWED_KEY in self.held:
                # a real camera session going Idle clears the synthetic key
                self.held.discard(DISALLOWED_KEY)
            if not self.held:
                if self.pending_pause_at is not None:
                    self.pending_pause_at = None
                if self.paused:
                    self.resume_at = now + float(self.cfg["release_grace_s"])
        self.tick(now)

    def _drop_intents(self, client=None):
        """A real `start` confirms: drop the intent key(s) it stands for."""
        for key in list(self.intent_keys):
            bundle = key.split(":", 1)[1] if ":" in key else ""
            if client is None or not bundle or bundle == client:
                self.intent_keys.pop(key, None)
                self.late_intents.discard(key)
                self.held.discard(key)

    def _maybe_schedule_pause(self, now, ev):
        if self.paused or self.pending_pause_at is not None or not self.held:
            return
        debounce = float(self.cfg["start_debounce_s"])
        if debounce <= 0:
            self._do_pause(now, ev)
        else:
            self.pending_pause_at = now + debounce

    def _enabled(self):
        return bool(self.cfg.get("enabled", True))

    def _do_pause(self, now, ev):
        self.pending_pause_at = None
        if not self._enabled():
            self.log("DISABLED would-PAUSE key=%s" % (
                ",".join(sorted(self.held)) or ev.get("key")))
            self.paused = True
            self.pause_started = now
            return
        if self.ctl.pause(self._reason(), set(self.held), event_ts=now, event=ev):
            self.paused = True
            self.pause_started = now

    def _reason(self):
        if self.held - {DISALLOWED_KEY} - set(self.intent_keys) - set(self.pending_keys):
            return "camera"
        if self.held & set(self.intent_keys):
            return "intent"
        if self.held & set(self.pending_keys):
            return "camera"
        return "disallowed"

    def _do_resume(self, now, reason):
        self.resume_at = None
        self.pending_pause_at = None
        if not self._enabled():
            self.log("DISABLED would-RESUME reason=%s" % reason)
            self.paused = False
            self.pause_started = None
            return
        self.ctl.resume(reason, set(self.held), last_event=now)
        self.paused = False
        self.pause_started = None

    def tick(self, now=None):
        now = self.clock.now() if now is None else now
        with self.lock:
            self._tick(now)

    def _tick(self, now):
        # SPEC-SPEED3 rule 2: an intent key keeps its timer, but is not dropped
        # by it while a pending key or any real session key is held.
        for key in list(self.intent_keys):
            if now < self.intent_keys[key]:
                continue
            # A pending key holds the intent key (SPEC-SPEED3 rule 2); a late
            # intent (real key already held) may still add and drop its key.
            if self.pending_keys:
                continue
            if self._real_held() and key not in self.late_intents:
                continue
            self.intent_keys.pop(key, None)
            self.late_intents.discard(key)
            if key in self.held:
                self.held.discard(key)
                if not self.held and self.paused:
                    self.resume_at = now + float(self.cfg["release_grace_s"])
        # SPEC-SPEED3 rule 1: pending keys have no timer (rule 2c removed).
        if self.pending_pause_at is not None and now >= self.pending_pause_at:
            if self.held:
                self._do_pause(now, {"key": ",".join(sorted(self.held))})
            else:
                self.pending_pause_at = None
        if self.resume_at is not None and now >= self.resume_at:
            if not self.held and self.paused:
                if not self.ctl.pause_busy:
                    self._do_resume(now, "released")
            else:
                self.resume_at = None
        if self.paused:
            reason = self._fallback_reason(now)
            if reason:
                self.log("FALLBACK_RESUME reason=%s paused_s=%.1f held=%s" % (
                    reason, max(0.0, now - (self.pause_started or now)),
                    ",".join(sorted(self.held))))
                self.held.clear()
                self.intent_keys.clear()
                self.pending_keys.clear()
                self.late_intents.clear()
                self._do_resume(now, "fallback-" + reason)
        self.ctl.tick_link(now)

    def _fallback_reason(self, now):
        quiet = float(self.cfg["fallback_quiet_s"])
        max_pause = float(self.cfg["max_pause_s"])
        if quiet > 0 and self.last_camera_ts is not None:
            if now - self.last_camera_ts >= quiet:
                return "quiet"
        if max_pause > 0 and self.pause_started is not None:
            if now - self.pause_started >= max_pause:
                return "max_pause"
        return None

    def force_resume(self, reason, now=None):
        now = self.clock.now() if now is None else now
        self.resume_at = None
        if self.paused:
            self.log("FORCE_RESUME reason=%s" % reason)
            self._do_resume(now, reason)
            return True
        return False

class Watcher:
    """Glue between the log stream and the state machine."""

    def __init__(self, cfg, clock=None, runner=None, log=None, state_path=None,
                 killer=None, prearm=None):
        self.cfg = cfg
        self.clock = clock or SystemClock()
        self.runner = runner or SubprocessRunner()
        self.log = log or Logger()
        self.state_path = state_path or cfg.get("state_file") or DEFAULT_STATE_FILE
        self.prearm = prearm if prearm is not None else PreArm(
            cfg, self.clock, self.runner, self.log)
        self.ctl = Controller(cfg, self.runner, self.clock, self.log, self.state_path,
                              killer=killer, prearm=self.prearm)
        self.sm = StateMachine(cfg, self.ctl, self.clock, self.log)
        self.ctl.on_resumed = self._after_resume
        self.ctl.on_pause_done = self._after_pause_work

    def _after_resume(self):
        with self.sm.lock:
            self.sm.intent_keys.clear()

    def _after_pause_work(self):
        with self.sm.lock:
            self.sm.tick(self.clock.now())

    def feed_line(self, line, now=None):
        now = self.clock.now() if now is None else now
        events = parse_line(line, self.cfg)
        if not events:
            if self.ctl._link_watch is not None:
                self.ctl.on_line(line)
            return events
        phone_ts = parse_phone_ts(line, now)
        for ev in events:
            ev["phone_ts"] = phone_ts
            ev["recv"] = now
        for ev in events:
            self.sm.handle(ev, now)
        if self.ctl._link_watch is not None:
            self.ctl.on_line(line)
        return events

    def tick(self, now=None):
        self.sm.tick(now)

    def stream_ended(self, now=None):
        self.log("STREAM_ENDED paused=%s" % ("true" if self.sm.paused else "false"))
        return self.sm.force_resume("stream_ended", now)

    def shutdown(self, reason="signal"):
        return self.sm.force_resume(reason)

    @property
    def paused(self):
        return self.sm.paused

# ---------------------------------------------------------------- log stream

def idevicesyslog_argv(cfg):
    """Unfiltered stream: no -p/--process filter (optional, documented in README)."""
    argv = [cfg["idevicesyslog"], "-u", str(cfg["udid"]), "--no-colors"]
    return argv + [str(a) for a in (cfg.get("idevicesyslog_args") or [])]

class StreamReader:
    """Runs idevicesyslog in a thread, feeding lines into a queue."""

    def __init__(self, cfg, log):
        self.cfg = cfg
        self.log = log
        self.queue = queue.Queue(maxsize=200000)
        self.proc = None
        self.stop_event = threading.Event()

    def start(self):
        argv = idevicesyslog_argv(self.cfg)
        self.log("START_STREAM argv=%s" % " ".join(argv))
        try:
            self.proc = subprocess.Popen(
                argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, errors="replace", bufsize=1)
        except Exception as exc:
            self.log("STREAM_START_ERROR %r" % (exc,))
            self.proc = None
            return False
        t = threading.Thread(target=self._pump, args=(self.proc,), daemon=True)
        t.start()
        return True

    def _pump(self, proc):
        try:
            for line in proc.stdout:
                if self.stop_event.is_set():
                    break
                try:
                    self.queue.put_nowait(line.rstrip("\n"))
                except queue.Full:
                    pass
        except Exception as exc:
            self.log("STREAM_READ_ERROR %r" % (exc,))
        finally:
            self.queue.put(None)  # sentinel: stream ended / disconnected

    def stop(self):
        self.stop_event.set()
        proc = self.proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

# ---------------------------------------------------------------- CLI / main

USAGE = """usage: iphone-camera-watcher.py [--status | --once-resume | --help]"""

def print_status(state_path, out=None):
    out = out or sys.stdout
    state = read_state(state_path)
    out.write(json.dumps(state if state is not None else {"paused": False}, indent=2,
                         sort_keys=True) + "\n")
    return 0

def once_resume(cfg, clock=None, runner=None, log=None, state_path=None):
    clock = clock or SystemClock()
    runner = runner or SubprocessRunner()
    log = log or Logger()
    state_path = state_path or cfg.get("state_file") or DEFAULT_STATE_FILE
    state = read_state(state_path) or {}
    ctl = Controller(cfg, runner, clock, log, state_path)
    stopped = list(state.get("stopped") or [])
    if not state.get("paused") and not stopped:
        log("ONCE_RESUME nothing-to-do")
        return 0
    ctl.paused = True
    ctl.stopped = stopped or ["daemon"]
    ctl.resume("once-resume", list(state.get("held") or []), last_event=clock.now())
    return 0

def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    cfg = load_config()
    state_path = cfg.get("state_file") or DEFAULT_STATE_FILE
    if "--help" in argv or "-h" in argv:
        sys.stdout.write(USAGE + "\n")
        return 0
    if "--status" in argv:
        return print_status(state_path)
    if "--once-resume" in argv:
        return once_resume(cfg, state_path=state_path)

    log_rotate(cfg.get("log_file") or DEFAULT_LOG_FILE)
    log = Logger()
    clock = SystemClock()
    watcher = Watcher(cfg, clock=clock, log=log, state_path=state_path)
    watcher.prearm.start()
    reader = StreamReader(cfg, log)
    backoff = 2.0
    stop = {"flag": False}

    def on_signal(signum, _frame):
        stop["flag"] = True

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, on_signal)
        except Exception:
            pass

    try:
        while not stop["flag"]:
            reader.stop_event.clear()
            if not reader.start():
                clock.sleep(backoff)
                backoff = min(30.0, backoff * 2)
                continue
            backoff = 2.0
            while not stop["flag"]:
                try:
                    line = reader.queue.get(timeout=0.25)
                except queue.Empty:
                    line = ""
                now = clock.now()
                if line is None:
                    break  # idevicesyslog exited / phone disconnected
                if line:
                    watcher.feed_line(line, now)
                watcher.tick(now)
            reader.stop()
            if stop["flag"]:
                break
            watcher.stream_ended(clock.now())
            log("STREAM_RESTART backoff_s=%.1f" % backoff)
            clock.sleep(backoff)
            backoff = min(30.0, backoff * 2)
    finally:
        try:
            watcher.prearm.stop()
        except Exception:
            pass
        try:
            watcher.shutdown("exit")
        except Exception as exc:
            log("SHUTDOWN_ERROR %r" % (exc,))
        reader.stop()
    return 0

if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as exc:  # pragma: no cover
        sys.stderr.write("fatal: %r\n" % (exc,))
        sys.exit(1)
