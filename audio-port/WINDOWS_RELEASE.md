# Hand-off: the Windows release (v2.5.0-audio-port)

For the session on the Windows machine (MSYS2 + WSL), 2026-11-29. Read
`HANDOFF.md` first if you're starting cold; it has the project, the
user's decisions and the working rules.

## What's done

- The port works on air. A full `examples/bench.py` run passed between
  station A (Linux) and station B (this Windows build); see `NOTES.md` >
  "On-air results".
- **The Linux release is out:**
  https://github.com/smeegle5000/modem73-audio-port/releases/tag/v2.5.0-audio-port
  Match its layout and wording. It has:
  - `modem73_2.5.0-audio-port_fedora-44_x86_64.tar.gz`: the binary, for
    end users. It holds `modem73`, `README.txt`, `AUDIO_PORT.md`,
    `LICENSE`, and `examples/` (the 5 scripts plus their `README.md`).
  - `modem73-audio-port_2.5.0-audio-port_source.zip`: the source, for
    developers (`git archive` of the tag).
  - a `.sha256` and a `.sha512` for each.
  - Release notes covering what the audio port adds, how it was tested,
    and a link to the Windows releases page.
- The user's decisions about the release:
  - the tag is **`v2.5.0-audio-port`**, in both repos;
  - the release is a binary first; the source goes in a separate zip;
  - Windows is built and released here, Linux on the Linux box. WSL is
    not used for the Linux release: the tested Linux binary is the
    Fedora one.

## What to do

All in `smeegle5000/modem73-win-audio-port`, branch `audio-port`, in the
**MINGW64** shell. See `WINDOWS_PORT.md` > "Where it stands" for the
build snags:
- `core.autocrlf false` in both clones;
- `make CXX=g++ CC=gcc WINDRES=windres`;
- run from a real MINGW64 shell, or
  `MSYSTEM=MINGW64 /c/msys64/usr/bin/bash -lc '...'` from Claude Code.

1. **Bring `audio-port/` up to the Linux tag.** Since the Windows port
   was done, the Linux repo has gained:
   - `examples/bench.py`;
   - `test/fake_channel.py`;
   - the README and notes updates;
   - this file.

   The five `.hh` files there haven't changed since the Winsock commit.
   Check them anyway:

       git -C ../modem73-audio-port fetch --tags
       git -C ../modem73-audio-port checkout v2.5.0-audio-port   # or diff against it
       diff -r ../modem73-audio-port/audio-port audio-port        # expect: only docs/examples/test

   If any `.hh` differs, stop and look before copying. Otherwise copy
   the folder across, then build and test, then commit it as "Sync
   audio-port/ with modem73-audio-port v2.5.0-audio-port".
   The Windows-only notes (the `rx_tap` hook section in `UPSTREAM.md`,
   and anything else that's only in this repo) must survive the copy, so
   check `git diff` before committing.

2. **Tag first, then build**, so the version comes from the tag. The
   Makefile takes `VERSION` from an exact git tag, and the Windows
   `VERSIONINFO` resource uses the `2.5.0` part:

       git tag -a v2.5.0-audio-port -m "MODEM73-WIN 2.5.0 with the audio port"
       make clean && make CXX=g++ CC=gcc WINDRES=windres

   The Windows Makefile has no `-march=native` (the Linux one does, and
   the Linux release was built with `ARCHFLAGS=-march=x86-64-v2` to make
   it portable). Check that `CXXFLAGS` still has no `-march`. It links
   `-static`, so the exe needs no DLLs.

3. **Test the exe you're about to ship:**
   - `audio-port/test/run_tests.sh`: 19 of 19.
   - `M73_ARGS=--frag audio-port/test/run_tests.sh fragments`: pass.
   - `./modem73.exe --help` shows the "Audio port (modem73-audio-port)"
     section, and the startup line shows the version
     `2.5.0-audio-port`.
   - In Explorer, the exe's Properties > Details should show 2.5.0.

   Then push the tag (`git push origin v2.5.0-audio-port`) along with
   the sync commit.

4. **Package.** Copy upstream's layout (`modem73_2.5.0_win64.zip` is
   flat: `modem73.exe`, `README.md`, `CONTROL_PORT.md`, `LICENSE`) and
   add ours:

       modem73_2.5.0-audio-port_win64.zip
         modem73.exe
         README.txt           (below)
         AUDIO_PORT.md        (from audio-port/)
         CONTROL_PORT.md
         LICENSE
         examples/            port.py, send_test_tone.py, record_audio_port.py,
                              bell103.py, bench.py, README.md

       modem73-win-audio-port_2.5.0-audio-port_source.zip
         git archive --format=zip --prefix=modem73-win-audio-port-2.5.0-audio-port/ v2.5.0-audio-port

   Make a `.sha256` and a `.sha512` for each zip, holding the bare
   filename like the Linux ones (`sha256sum NAME > NAME.sha256` in
   MSYS2). Make the zips with MSYS2's `zip` (`pacman -S zip`) or with
   PowerShell's `Compress-Archive`.

5. **Release:**

       gh release create v2.5.0-audio-port -R smeegle5000/modem73-win-audio-port \
         --title "MODEM73-WIN 2.5.0-audio-port" --notes-file notes.md --verify-tag \
         <the two zips and four checksum files>

   Afterwards:
   - download the assets back and check the checksums;
   - unzip the binary zip into a fresh folder on station B and start it
     once, with a **throwaway `--config` and `--ptt none`**, never B's
     own `%APPDATA%\modem73\settings`. The new audio port line should
     show in the log, and `examples\send_test_tone.py` against it shouldn't
     key anything with PTT none.

6. **Afterwards:**
   - In this repo and the Linux one, update `HANDOFF.md`: both releases
     out, project finished apart from modem73_chat's `ports.py`.
   - Tell the user the URL.

## README.txt for the zip

Adapted from the Linux one:

    MODEM73-WIN 2.5.0-audio-port (Windows, 64-bit)
    ==============================================

    MODEM73-WIN 2.5.0 (github.com/RFnexus/modem73-win) with the audio
    port: a TCP port (default 127.0.0.1:8074) for programs that send and
    receive raw audio through modem73 - Bell 103, CW, APRS and the like -
    with TX events (queued / waiting / on air / done), fast replies, busy
    leases so modem73 doesn't transmit over a mode it can't hear, and
    tx_stop. Everything else is stock MODEM73-WIN 2.5.0, and the KISS and
    control ports are unchanged.

    No install needed: unzip anywhere and run modem73.exe. Settings live
    in %APPDATA%\modem73\.

    Windows 11: turn OFF "Audio Enhancements" for the mic input, or it
    mutes all incoming audio. If Windows Defender flags the file, update
    Defender; if it's still flagged, open an issue.

    Run:

        modem73.exe                     TUI; CONFIG > NETWORK > AUDIO PORT
        modem73.exe -h                  headless
        modem73.exe --audio-port 0      audio port off
        modem73.exe --help              everything else, as stock

    Files:

        modem73.exe      the program
        AUDIO_PORT.md    the audio port's wire format and commands
        CONTROL_PORT.md  the control port (unchanged from upstream)
        examples\        Python 3 clients (standard library only; run as
                         "python" or "py"): a test tone, an RX recorder,
                         Bell 103, and bench.py, the two-station on-air
                         test. See examples\README.md.
        LICENSE          public domain (Unlicense), as upstream

    Source: modem73-win-audio-port_2.5.0-audio-port_source.zip on the
    release page, or github.com/smeegle5000/modem73-win-audio-port, tag
    v2.5.0-audio-port.

## Release notes

Start from the Linux release's notes. Read them with
`gh release view v2.5.0-audio-port -R smeegle5000/modem73-audio-port`.
Change:
- the download line: the zip, "unzip and run `modem73.exe`", no
  packages to install;
- the cross-link: point it to the Linux release,
  https://github.com/smeegle5000/modem73-audio-port/releases/tag/v2.5.0-audio-port;
- add upstream's two Windows notes (Audio Enhancements, Defender).

Keep the "Tested" section; the on-air run had this Windows build as
station B. Add the Windows-only checks from `WINDOWS_PORT.md` >
"Where it stands": events arrive in 0.5–2 ms, a second modem73 is
refused the port, and control-port `restart` comes back on the same
port.

## Careful

- Publishing a release is public. The user has asked for this one, but
  show them the notes and the file list before `gh release create`.
- Station B may be the live station: tests only on spare ports, with
  `--ptt none` and a throwaway settings file, and ask before anything
  keys the radio.
