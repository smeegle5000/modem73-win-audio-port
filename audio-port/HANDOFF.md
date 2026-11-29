# Hand-off: start here in a new session

This is for a session starting cold, for example on the Windows machine for
the Windows port. Some notes that guided the work so far live only on the
Linux box (`modem73-fork/CLAUDE.md`, `BACKGROUND.md`, `SPEC_DRAFT.md`,
`reference/`). This file carries what matters from them. Written
2026-11-29.

**Making the Windows release?** Read `WINDOWS_RELEASE.md` after this file.

Read in this order:
1. this file;
2. `WINDOWS_PORT.md`, if doing the Windows port;
3. `NOTES.md`: how it works inside, what testing found, troubleshooting;
4. `AUDIO_PORT.md`: the spec as built;
5. `UPSTREAM.md`: the hooks and rebasing;
6. `examples/README.md`.

## What this is

**modem73** (RFnexus) is a C++ soundcard modem / KISS TNC (OFDM, MFSK and a
Robust HF mode), public domain. MODEM73-WIN (RFnexus/modem73-win) is its
separate Windows port.

The user's own app, **modem73_chat**, also does Bell 103/202, CW and APRS
itself, through a raw-audio TCP port on modem73. That port was never
upstream. The user had their own version of it in modified copies of
modem73, and the stations still run those today. This project redesigns it
as the **audio port**, so the app can:
- tell when something is really on air (job events with
  `sample_index`), so ack timers start at `tx_done`;
- get fast channel access for replies (`answer`);
- stop a transmission (`tx_stop`);
- stop stations keying up over each other's Bell/CW (busy leases).

Repos:
- **smeegle5000/modem73-audio-port**: a fork of RFnexus/modem73, branch
  `audio-port`, on tag `v2.5.0`. The Linux version is done here.
- **smeegle5000/modem73-win-audio-port**: the Windows version, a fork of
  RFnexus/modem73-win, branch `audio-port`, on tag `v2.5.0` (see
  `WINDOWS_PORT.md`).

## Decisions the user has made

- The audio port is redesigned outright, with **no backwards compatibility**.
  Every audio-port client is the user's own.
- **Control port and KISS port stay as they are.** Other software uses KISS.
- modem73 doesn't care what or how many clients connect:
  - events go to every connection;
  - job ids are global;
  - `tx_stop` acts on the radio;
  - no handshake is required.
- **Float32 audio both ways.**
- **Busy leases**, at most 2 s each, renewed while the signal is heard.
- **One fragmented packet = one job.**
- **`tx_stop`** cuts the current transmission and empties the queue. It
  doesn't block anything afterwards.
- **LAN-ready, but local by default:**
  - `--audio-bind` defaults to 127.0.0.1;
  - `TCP_NODELAY`;
  - timing by `sample_index`;
  - `hello` is where an auth token could go later.
- 2.5.0's `-d tcp:` audio doesn't change the plan.
- Linux first; Windows is ported from the working Linux version.
- TUI: on/off and the port number under CONFIG > NETWORK > AUDIO PORT, plus
  settings-file keys. Audio clips show in the packet list as their length
  (`TX 2.0s`, mode `AUDIO 2.0s`).

## Working rules

- **Harness style:**
  - new code goes in `audio-port/`;
  - modem73's own files get as few, and as small, changes as possible;
  - each one is marked `// modem73-audio-port`.

  The user's main concern is keeping up with new modem73 releases.
- **Name things after what they do, never "fork".**
- **Ask before big design choices.** Don't survey options at length; give a
  recommendation.
- The user likes plain, short, human-readable notes.
- **Test on spare ports with PTT none and a throwaway settings file, never
  the default settings**, which hold a station's real PTT:
  - on Linux, `~/.config/modem73/settings`;
  - on Windows, `%APPDATA%\modem73\settings`.

  Station A's live modem73 uses 8001/8073/8074. Find out what station B
  uses before testing there.
- **Ask before anything keys a radio.**
- Don't edit the old modified modem73 folders the stations run today
  (`modem73-master`, `modem73-win-master`). They're reference only.
- Commit or push only as part of the agreed work; end commit messages
  with the Co-Authored-By line the session gives.

## The test bench

There are two stations on real radios:
- **A** is the Linux box. It runs `./modem73` built from the old modified
  Linux copy.
- **B** is a Windows box. It runs a win-master build, and files are copied
  to it by hand.

modem73_chat has its own test harness (`modem73_chat/harness/`, with
`drive.py` scenarios across both stations). One known flaky thing: B→A is
sometimes about 7 dB worse than A→B.

## Where things stand (2026-11-29)

- **Linux is done.** It has every feature in `AUDIO_PORT.md`, and
  `audio-port/test/run_tests.sh` passes 19 of 19 tests against the fake
  sound card. **On the radios (2026-11-29):** a full `examples/bench.py`
  run between A and B passed; see `NOTES.md` > "On-air results".
- The change to modem73's own Linux files is about 50 lines, all marked.
  `git grep -n modem73-audio-port -- ':!audio-port'` lists them.
- **Windows is done too** (2026-11-29), in smeegle5000/modem73-win-audio-port:
  the same tests pass, plus Windows-only checks. `WINDOWS_PORT.md` >
  "Where it stands" has what's left to check on the station.
- **Both releases are out** (2026-11-29), tag `v2.5.0-audio-port` in
  both repos:
  - Linux: https://github.com/smeegle5000/modem73-audio-port/releases/tag/v2.5.0-audio-port
  - Windows: https://github.com/smeegle5000/modem73-win-audio-port/releases/tag/v2.5.0-audio-port

  The Windows exe is built with Hamlib PTT, like upstream's
  (`build-hamlib-win.sh` first; in MSYS2 it needs `x86_64-w64-mingw32-nm`
  etc., so put small wrappers for `nm`, `ar`, `ranlib` and the like on
  PATH). GitHub Actions is **turned off** on the Windows repo, because
  upstream's workflow publishes its own release on any `v*` tag push.
  Turn it back on only if you want that.

  The project is finished apart from step 3 below.
- Next steps, in order:
  1. ~~The Windows port~~ (done, and checked on station B).
  2. ~~Bench test on both stations~~ (done; only `frag` is left, with
     `--frag` on both modem73s).
  3. Move modem73_chat's `ports.py` (its `AudioPort` client) onto the new
     port. That's a change in the modem73_chat project, not here, so say so
     when starting it. Until then, modem73_chat's CW/Bell/APRS can't run
     against these builds.
  4. Later: the `channel` event, which was in the draft spec but not built.
