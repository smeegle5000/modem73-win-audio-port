# Porting the audio port to Windows (MODEM73-WIN)

How to build the audio port into MODEM73-WIN 2.5.0, for station B. Written
2026-11-29 from the working Linux branch `audio-port` of
smeegle5000/modem73-audio-port. If you're a new session, read
`HANDOFF.md` first.

## Starting point

- **Upstream Windows repo:** RFnexus/modem73-win, tag `v2.5.0` (commit
  `cadc35d`, message "parity:dafca1b 2.5.0"). This is the separate Windows
  port of modem73. Its `CLAUDE.md` is worth reading before anything else:
  build, Winsock, PDCurses, `%APPDATA%`, restart, and parity (a 3-way merge
  per file against upstream).
- **Fork it like the Linux one:**

      gh repo fork RFnexus/modem73-win --fork-name modem73-win-audio-port --clone=false
      git clone https://github.com/smeegle5000/modem73-win-audio-port.git
      cd modem73-win-audio-port
      git remote add upstream https://github.com/RFnexus/modem73-win.git
      git fetch upstream --tags
      git checkout -b audio-port v2.5.0

- **Also clone the Linux repo next to it**, since it's the source of
  everything to bring across:

      git clone -b audio-port https://github.com/smeegle5000/modem73-audio-port.git

- Build stock first (`make`, see below) and run it once, before changing
  anything. That way any build problem is known to be the toolchain's.

## Tools on Windows

- **MSYS2** (msys2.org). Use the **MINGW64** shell, not the "MSYS" one:

      pacman -S --needed make git patch mingw-w64-x86_64-gcc mingw-w64-x86_64-python

  `make CXX=g++ CC=gcc` builds `modem73.exe` (see the Windows tree's
  CLAUDE.md). Everything else is vendored in `deps/`.
- **GitHub CLI** (`gh`, for the fork), logged in as smeegle5000.
- **Python 3**, for the tests and examples. MSYS2's
  `mingw-w64-x86_64-python` gives `python3` in that shell. A normal
  Windows Python works too, but the test script calls `python3`.
- Claude Code itself, run from the MINGW64 shell, so `make`, `sh` and
  `python3` are all on PATH.

(If it's done on Linux instead: Fedora has
`mingw64-gcc-c++ mingw64-winpthreads-static wine`, and plain `make`
cross-compiles. `run_tests.sh` can then run `wine modem73.exe`. None of
this was installed on the Linux box as of 2026-11-29.)

## Bringing the hooks across

Every hook line in modem73's own files is marked `// modem73-audio-port`.
In the Linux clone:

    git diff v2.5.0 -- ':!audio-port' > ../hooks.patch
    git grep -n "modem73-audio-port" -- ':!audio-port'     # the list to check against

Then in the Windows clone:

    cp -r ../modem73-audio-port/audio-port .
    patch -p1 < ../hooks.patch       # 4 hunks fail: place them by hand (below)

A dry run on stock Windows 2.5.0 (2026-11-29) applied everything except
these 4 hunks:

| File | Hunk | Why it fails | What to do |
|---|---|---|---|
| `Makefile` | `HDRS += $(wildcard audio-port/*.hh)` | The Windows `HDRS` line is different (it has `serial_ptt.hh cm108_ptt.hh`) and sits after the Hamlib block | Add the same line just after Windows' `HDRS = ...` line. |
| `kiss_tnc.cc` | `help_text()` in `print_help` | The last line says `%APPDATA%\\modem73\\settings` | Put `<< audio_port::help_text()  // modem73-audio-port` just before the `"\nSettings are saved to %APPDATA%..."` line (about line 464). |
| `kiss_tnc_impl.hh` | The members `tx_hooks`, `rx_frame_hook`, `friend` | **Windows has no `rx_tap` and no `external_ptt` member**, so the context lines are missing | See "The extra rx_tap hook" below. |
| `kiss_tnc_impl.hh` | Top of `transmit()`: the `raw` parameter and the `else if (raw)` log line | On Windows, `tx_on_air_ = true;` comes before `int tx_mode`, so the context differs | In `transmit(...)` (about line 1062), add the last parameter `const std::vector<float>* raw = nullptr) {  // modem73-audio-port`. Add `} else if (raw) { ui_log("TX: " + audio_port::clip_mode(raw->size(), config_.sample_rate));  // modem73-audio-port` right after the `ui_log("TX: presence tone");` line. |

Look at `*.rej` files after `patch` to see exactly what each failed hunk
wanted.

### The extra rx_tap hook

Upstream Linux 2.5.0 already has an unused `rx_tap` member, plus a call in
the RX loop, so on Linux the harness needed no hook for it. Windows has
neither, so add both, marked as hooks:

- In `class KISSTNC`, right after
  `std::function<void(const RxFrameInfo&)> rx_frame_callback;` (about
  line 218):

      std::function<void(const float* samples, int n)> rx_tap;  // modem73-audio-port
      audio_port::TxHooks tx_hooks;  // modem73-audio-port
      std::function<void(const std::vector<uint8_t>&, const RxFrameInfo&)> rx_frame_hook;  // modem73-audio-port
      friend class audio_port::Harness;  // modem73-audio-port

- In the RX loop, right after `int n = audio_->read(buffer.data(), buffer.size());`
  and `if (n > 0) {` (about line 1725):

      if (rx_tap) rx_tap(buffer.data(), n);  // modem73-audio-port

  Put it first in the block, as on Linux. Don't add `external_ptt`; the
  harness doesn't use it.

### Hooks that applied but need a look

- **`kiss_tnc_impl.hh`, the `transmit()` body:**
  - the `else if (raw)` branch should sit just before the encode block
    (`samples = *raw;`);
  - the `if (raw) mname = ...` line should come just before
    `add_packet`;
  - in the burst loop, the `transmit()` call should pass
    `cur.job_tag.raw.get()`, with `begin`/`end` on either side of it.
- **`tnc_ui.hh`:** the hunks apply, with offsets up to 73 lines. Check by
  eye that:
  - the `FIELD_AUDIO_PORT_*` ids come after `FIELD_RESTART`;
  - `config_field_row` rows 10–11 match what `draw_audio_port_section`
    draws under the NETWORK tab's Restart;
  - the 3 `clip_len` lines sit at the 3 places a packet size is printed.

  On PDCurses, **never OR `A_DIM` with a `COLOR_PAIR`** (Windows maps
  `A_DIM` to pair 7).
- **`tnc_ui_state.hh`, `kiss_tnc.cc` `take_setting`:** these apply. The
  settings file is `%APPDATA%\modem73\settings`, with the same keys.
- **`miniaudio_audio.hh`:** this applies (`write()` is at line 168 in both
  trees). Check on the real sound card that a short write during `tx_stop`
  ends cleanly on WASAPI: PTT off, then the tail.
- **Restart:** Windows restarts with `CreateProcess`, and the parent
  *keeps running* until the child exits. `audio_port_server` is a local in
  main's `try` block, so it closes its socket before the relaunch. Keep it
  in that scope. `bInheritHandles` is `FALSE`, so the child can't inherit
  the socket.

## Winsock changes, all in `audio-port/audio_port.hh`

This is the only harness file with OS calls. `jobs.hh`, `hooks.hh`,
`options.hh` and `start.hh` are plain C++. Do it with an `#ifdef _WIN32`
shim in the same file rather than a second copy, so later fixes reach both
platforms. Then copy the file back to the Linux repo and check it still
builds and passes there.

| Linux (now) | Windows |
|---|---|
| `<arpa/inet.h> <netinet/in.h> <netinet/tcp.h> <poll.h> <sys/socket.h> <unistd.h> <fcntl.h>` | `<winsock2.h> <ws2tcpip.h>`. `kiss_tnc_impl.hh` already pulls them in and `#undef`s `IN`/`OUT`. Keep including `../kiss_tnc_impl.hh` first. |
| `int` fds, `-1` | `SOCKET`, `INVALID_SOCKET`. Use a `using sock_t = ...`; `conns_` is keyed by it. |
| `socket(..., SOCK_STREAM \| SOCK_CLOEXEC, 0)` | `socket(AF_INET, SOCK_STREAM, 0)` |
| `SO_REUSEADDR` | `SO_EXCLUSIVEADDRUSE`, as `control_port.hh` does. Windows REUSEADDR lets two processes share a port. |
| `setsockopt(..., &one, ...)` | Needs `(const char*)&one`. |
| `pipe2(wake_, ...)` + `write(wake_[1])` to wake `poll` | Winsock can't poll a pipe. Use a loopback UDP pair: bind one to 127.0.0.1:0, `connect` the other to it, send 1 byte to wake, and drain it on POLLIN. Without this, events wait for the 500 ms poll timeout. |
| `fcntl(fd, F_SETFL, O_NONBLOCK)` | `u_long one = 1; ioctlsocket(fd, FIONBIO, &one);` |
| `accept4(..., SOCK_CLOEXEC \| SOCK_NONBLOCK)` | `accept()`, then FIONBIO. |
| `::send(..., MSG_NOSIGNAL \| MSG_DONTWAIT)` | `::send(fd, (const char*)p, (int)n, 0)` on a non-blocking socket. There's no SIGPIPE. |
| `::recv(..., MSG_DONTWAIT)` | `::recv(fd, (char*)buf, sizeof buf, 0)` |
| `errno == EAGAIN / EWOULDBLOCK / EINTR` | `WSAGetLastError() == WSAEWOULDBLOCK` |
| `poll()`, `pollfd` | `WSAPoll()`, `WSAPOLLFD`, the same flags. A closed peer can show up as `POLLHUP`/`POLLERR` in `revents`. Handle those. |
| `::close(fd)` | `closesocket(fd)` |
| `ssize_t` | `int` |
| `strerror(errno)` (bind failure) | `WSAGetLastError()` |

`WSAStartup` already runs at the top of `main()`, before
`audio_port::start`. `SO_SNDBUF`, `TCP_NODELAY` and `inet_pton`/`inet_ntop`
work as they are.

The old Winsock audio port (in our win-master build, the one station B
runs today) shows working Winsock code in this style. That's
`modem73-win-master/audio_port.hh` on whichever machine has it. A copy is
at `modem73-fork/reference/old_audio_port/audio_port.win-master.hh` on the
Linux box. Reference only: its design is the old one.

## Testing

- **The test kit runs on Windows as it is.** The Python scripts use only
  `socket`, `select` on sockets, `struct`, `array` and `wave`.
  `run_tests.sh` is `/bin/sh`, so run it in the MINGW64 shell:

      audio-port/test/run_tests.sh                       # 19 tests
      M73_ARGS=--frag audio-port/test/run_tests.sh fragments

  It starts `modem73` (MSYS2 finds `modem73.exe`) with:
  - `-d tcp:127.0.0.1:9700` (fake_audio.py is the sound card);
  - `--ptt none`;
  - an empty `--config`;
  - ports 9701 / 9773 / 9774.

  No radio is involved. If `mktemp` or `kill` act up, that's the place to
  adapt the script.
- **Safety on the Windows machine:**
  - Never let a test use the default `%APPDATA%\modem73\settings`. It has
    the station's real PTT.
  - If this is station B, find which ports its live modem73 uses
    (`netstat -ano | findstr LISTEN`) and keep tests off them.
  - Ask the user before anything keys a radio.
- **Check on Windows in particular:**
  - events arrive at once, not up to 500 ms late (the wake socket);
  - a client disconnecting mid-audio is handled (WSAPoll HUP);
  - `tx_stop` during TX on WASAPI;
  - restart with the port on;
  - the AUDIO PORT section and the `2.0s` clip entries in the PDCurses TUI;
  - a second modem73 can't bind the same port (`SO_EXCLUSIVEADDRUSE`).

## Where it stands (2026-11-29, done on Windows)

The port is done and passes its tests against the fake sound card:
- `run_tests.sh`: 19 of 19, and `fragments`: 1 of 1;
- the Windows checks above: events 0.5–2 ms (not 500), client reset
  and half-sent clip handled, second modem73 refused (WSA 10048),
  control-port `restart` comes back on the same port;
- the same `audio_port.hh` builds and passes on Linux (run in WSL Ubuntu).

Both checked on station B on 2026-11-29 (`examples/bench.py`): the
PDCurses TUI by eye, and `tx_stop` on WASAPI (TX flag off 149 ms after
the stop, the radio unkeyed, the next TX fine). See `NOTES.md` >
"On-air results".

Build snags found on the way:
- `make` needs `WINDRES=windres` as well:
  `make CXX=g++ CC=gcc WINDRES=windres`. (The Makefile's own comment says
  so; the tree's `CLAUDE.md` leaves it out.)
- Git for Windows defaults to `core.autocrlf=true`, which checks files
  out as CRLF. Then `patch` and MSYS2's git both trip. Set
  `git config core.autocrlf false` in both clones and check them out again.
- Run `make` and the tests from a real MINGW64 shell. Started from
  another bash (Git Bash, or Claude Code's shell tool), MSYS2 programs
  see no environment at all: no `TMP`, no `APPDATA`. gcc then fails with
  "Cannot create temporary file in C:\Windows\", and modem73 writes its
  perf log to `.\modem73\perf.csv`, which then shadows `modem73.exe`.
  From Claude Code, use
  `MSYSTEM=MINGW64 /c/msys64/usr/bin/bash -lc 'cd <repo> && ...'`.

## Afterwards

- In the Windows repo, add an `audio-port/UPSTREAM.md` note for the extra
  `rx_tap` hook. Rebasing onto a new MODEM73-WIN release works the same
  way as on Linux: `git rebase --onto vX.Y.Z v2.5.0 audio-port`.
- Push the Winsock-capable `audio_port.hh` back to the Linux repo too, so
  both repos keep one copy of the harness.
