# camera-watcher (reference only, not proposed for merge)

This folder is the companion script mentioned in issue #510 and PR #512, published so the
maintainers can read exactly what sends the SIGTERM in those measurements. It is not part of
iphone-control and this branch is not meant to be merged.

## Why it exists

I have cerebral palsy and can't use my phone with my hands, so my AI assistant operates my
iPhone for me through iphone-control.

On iOS 27 with native control, the daemon keeps the HID screen media stream open to the phone.
While that stream is open, iOS blackens camera frames and mutes the microphone
(`cameracaptured` logs "The continuity display is connected. Will start blackening frames").
So the Camera app, a video call or a voice recording would capture black video and no sound
whenever the daemon is connected.

## What it does

- Reads the phone's log with `idevicesyslog` (libimobiledevice). It changes nothing on the phone.
- When a camera capture session starts (`captureSession_transitionToSessionStatus: ... -> Starting Running`
  or `-> Running`), when SpringBoard logs a request to open Camera, or when iOS logs "Remote device control is disallowed as microphone is in use",
  it sends SIGTERM to the iphone-control daemon and runs `iphone-control service stop`
  (and `service viewer stop` if the viewer was running), so the stream closes and the camera works.
- When every camera session has gone back to Idle (plus a short grace period), it runs
  `iphone-control service start` again and waits for `State Ready`. A fallback timer resumes
  after a long quiet period if no end line is seen.
- It never uses SIGKILL: as noted in #510, a killed daemon leaves the stream up.

## How it's installed

A per-user launchd agent (`com.hark.iphone-camera-watcher.plist`, RunAtLoad + KeepAlive) runs
`/usr/bin/python3 ~/.agents/bin/iphone-camera-watcher.py`. Python 3.9+ standard library only.
Install steps, configuration keys and the decision rules are in `WATCHER-NOTES.md`.

## Files

| File | What it is |
| --- | --- |
| `iphone-camera-watcher.py` | the watcher |
| `com.hark.iphone-camera-watcher.plist` | the LaunchAgent |
| `test_camera_watcher.py` | unit tests (fakes only, no device): `python3 -m unittest test_camera_watcher` (63 pass) |
| `fixtures/` | short excerpts of the phone log used by the tests |
| `WATCHER-NOTES.md` | the build notes written with the watcher |

These are the files running on my Mac, copied as they are. The only changes are redactions:
the device UDID is `<DEVICE_ID>` (set yours as `udid` in `~/.agents/config/iphone-camera-watcher.json`),
home paths are `/Users/YOUR_USER/`, and device UUIDs and tunnel IPv6 addresses in the fixtures
are replaced with placeholders.

AI disclosure: the watcher and its tests were written by AI coding models (DeepSeek and Qwen)
from a written spec, then reviewed, tested and run on my Mac and iPhone.
