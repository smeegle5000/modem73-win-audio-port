# Audio port: how it works inside, and what to look at when testing

These notes are for picking the work up later, or for chasing something
odd in bench testing. The wire format and commands are in `AUDIO_PORT.md`.
`UPSTREAM.md` covers the hooks in modem73's files and rebasing.
`examples/README.md` covers the example scripts and test coverage, and
`WINDOWS_PORT.md` covers the Windows build, and `HANDOFF.md` is the starting point for a new session. Current as of 2026-11-28,
commit `cb26c36` on branch `audio-port`.

## State of things

- Linux is built and pushed to `smeegle5000/modem73-audio-port`, branch
  `audio-port`, on top of upstream tag `v2.5.0`.
- `audio-port/test/run_tests.sh` passes 19/19, plus `fragments` with
  `M73_ARGS=--frag`. All of these ran against `fake_audio.py`.
- **On the radios (2026-11-29):** a full `examples/bench.py` run between
  station A (Linux) and station B (the Windows build) passed. Results are
  under "On-air results" below.
- The Windows build is in `smeegle5000/modem73-win-audio-port`.
- Not done yet:
  - `frag` on air (fragmentation was off on both stations);
  - modem73_chat's `ports.py` moved onto the new port. That's a change in
    the modem73_chat project, so say so when starting it.
  - the `channel` event. It's in `SPEC_DRAFT.md` but not built.
- Until `ports.py` is moved over, modem73_chat's CW, Bell and APRS can't
  run against this build. Its old client speaks the old wire format.

## Files

| File | What it does |
|---|---|
| `options.hh` | `--audio-port` (0 = off) and `--audio-bind`, the settings-file keys, and the `--help` text. Global `g_opts`. CLI flags beat the settings file. |
| `hooks.hh` | The plain types the TNC core sees: `JobTag` on every `TxPacket`, `TxHooks` (4 `std::function`s the TX loop calls), and `g_tx_abort`. With no port running they're all empty, and modem73 behaves as stock. |
| `jobs.hh` | Job ids and the event stream. `PushCtx` is thread-local: whoever pushes a packet sets source, kind, ref and answer first, and `on_push` stamps them onto the packet. `Jobs` tracks which jobs are live and decides when a job is done (the last fragment) or dead (stopped or cancelled). |
| `audio_port.hh` | The TCP server: one thread with `poll`, a wake pipe, and per-connection queues. The only file with OS calls. |
| `start.hh` | `Harness`: joins the server to the TNC. RX tap and flags, TX_AUDIO and DATA_TX in, DATA_RX out, the commands, and leases. `start()` returns the server, and `main` keeps it alive. |

## How the pieces join

- **RX audio:** the RX loop calls `rx_tap(samples, n)` for every block it
  reads from the sound card (about 1024 samples), before blanking.
  `Harness::rx_tap` then:
  - stamps `sample_index`, a running count since start;
  - works out the flags: TX if `is_transmitting()`, busy if
    `channel_occupancy() > 50`;
  - while a lease is active, keeps `last_channel_busy_ms_` fresh;
  - hands the block to the server, which copies it to each subscribed
    connection.

  A connection more than about 1 s behind skips ahead, and the next chunk
  gets the gap flag.
- **TX:** TX_AUDIO, DATA_TX, KISS, control `tx` and the beacon all go
  through the same `PacketQueue`. `on_push` gives each one a job, so
  `tx_queued` covers every source. The TX loop calls:
  - `waiting` once the CSMA gate is drawn, which is `tx_waiting`, with
    `quiet_ms` and `contention_ms`;
  - `cancelled` on every CSMA poll;
  - `begin` and `end` around each `transmit()`. `begin` is `tx_started`,
    unless the job was stopped. `end` on the last fragment is `tx_done`
    with `air_ms`.

  A raw clip is a `TxPacket` with `job_tag.raw` set. `transmit()` plays
  it instead of encoding, with the usual PTT lead and tail and TX drive.
- **Stopping:**
  - `tx_stop` bumps the epoch. Every packet carrying an older epoch is now
    dead, so `remove_if` takes the queued ones out (each gets `tx_dropped`
    with reason `stopped`).
  - It sets `g_tx_abort`. `MiniAudio::write()` then empties its ring
    buffer and returns 0, so the transmit loop stops early and runs its
    normal PTT-off path.
  - A packet still in CSMA leaves through the `cancelled` hook, using the
    beacon-yield exit that was already there.
  - Nothing is blocked afterwards; a new TX can be queued straight away.
  - `tx_cancel` does the same for one waiting job.
- **Leases:** `channel_busy {ms}` (capped at 2000) calls
  `set_tx_lockout(ms)`. The CSMA gate already treats lockout as busy,
  even with `csma_sync_only`, and it counts towards BUSY_OVERRIDE. While
  the lease lasts, `rx_tap` keeps `last_channel_busy_ms_` at "now", so
  CSMA's quiet time is counted from the lease's end, not its start.
- **DATA_RX:** `rx_frame_hook(payload, info)` is called right after a
  decoded frame goes into `rx_history_`. The harness sends the same info
  as the control port's `rx_frame`, using `add_rx_frame_fields`, plus
  `sample_index`.
- **`answer`:** sets `gcfg.responder` for that packet, giving modem73's
  fast reply access. It isn't applied in ranked + sync_only CSMA, where
  the responder rule doesn't fit.

## On-air results (2026-11-29, bench.py, A Linux <-> B Windows)

The link was BPSK 1/4 N. A->B ran at about 14.7 dB. B->A ran at 3.7-4.0
dB with 4-5% BER, which is the known B->A weakness and wider than the
~7 dB noted before. Log: `examples/bench-s-20261129-133940.jsonl` on A.

| Test | Result |
|---|---|
| timing | Tones heard within 5 ms of the clip, both ways. modem73 adds about 1.0 s per transmission (signature lead, PTT lead/tail). |
| data | A->B 4/5: one lost, and another of the ones received came in at 2.6 dB / 12% BER, so it was the link. B->A 5/5. |
| answer | With `answer`, the reply keyed up 1.6-2.0 s after the prompt ended; without, 7.1-9.1 s. |
| lease | **Leases on:** the queued tone waited for the Bell, both ways, and the Bell decoded 100%. It keyed up 2.5 s (A->B) and 6.5 s (B->A) after the Bell ended. **Leases off:** it keyed over the Bell, 7.7 s and 2.1 s before the end, and only 53% / 91% of the Bell text decoded. So leases are needed on these stations' CSMA settings. |
| stop | Both stations, B on WASAPI too: TX flag off 107 ms (A) / 149 ms (B) after `tx_stop`; operators saw the radios unkey; the next tone went out normally. `tx_cancel` fine both ways. |
| kiss | Jobs with `source: "kiss"`, received both ways. |
| tui | OK on both stations, the PDCurses TUI on B included. |
| soak | 3 min: no false Bell locks, no gap flags, no `sample_index` breaks on either station. |

Worth knowing:
- **RX audio levels are low** on both stations: tone peaks of
  0.021-0.034 against 0.5 sent, at the edge of bench.py's "very low"
  warning (0.02). More RX audio would give Bell and tone detection more
  margin.
- **After a Bell frame, the next TX waits 2.5-6.5 s** (lease runs out,
  then CSMA's full quiet time and random wait), as predicted. That's the
  figure to use when timing modem73_chat's Bell/CW acks.

## Things learned while testing (fake audio)

- **Without leases**, in sync-only CSMA, another client's TX keyed up
  right over a Bell transmission. **With leases** it waited. That's the
  core reason for leases, and `bell103_lease` checks it both ways.
- **After a lease ends, the next CSMA wait can be long.** A fresh gate
  draws its random contention, and 7.3 s was seen once. The window was
  wide there because echoed signature tones in the fake setup kept the
  channel looking busy. Measure this on the bench before tuning anything.
  For acks, use `answer`: responder contention was 1.2–1.6 s.
- modem73's own **signature lead tone** protects the other station for
  1.5–2.5 s by itself, before any lease.
- **Bell false locks.** The Bell receiver in `examples/bell103.py` used to
  take modem73's lead tones, and plain steady tones, for Bell carriers.
  Each one took a lease and held the channel for nothing. Now a carrier
  only counts as Bell once there's 10 bits of steady mark on the right
  frequency (`locked`), and leases happen only while locked. If the bench
  shows stray `[bell]` lines, or leases with nobody sending Bell, look
  there first: `MARK_CHECK`, `CD_ON`/`CD_OFF`, `IDLE_BITS`.
- **Real radios differ from the fake** in ways that matter here:
  - audio level and AGC (carrier-detect thresholds);
  - frequency offset (Bell was tested to ±30 Hz);
  - PTT lead and tail delays (`air_ms` includes them);
  - VOX.

  None of these are tested yet.

## When something looks wrong

| Symptom | Look at |
|---|---|
| Client connects, then gets nothing | Is the port on? Check the TUI (CONFIG > NETWORK > AUDIO PORT), `--audio-port`, and `audio_port_enabled` in the settings file. modem73's log says `Audio port listening on ...` or why it couldn't bind. Station A's live modem73 holds 8074. |
| `sample_index` jumps, or gap flags | The client fell more than 1 s behind. It's reading too slowly, or doing heavy work in the read loop. `record_audio_port.py` counts these. |
| No `tx_started` for a long time | Look at `tx_waiting`: `quiet_ms` + `contention_ms` is what CSMA drew. If it's long, the channel looked busy: occupancy, a lease, or the other station's signature tone. Check `get_status` on the control port. |
| `tx_dropped` reason `stopped` you didn't send | Some client sent `tx_stop`, and it acts on every connection's jobs. `tx_stop` is meant to affect the radio, not one client. |
| TX cut short / PTT stuck | `g_tx_abort` is set by `tx_stop` (or by `begin` for a packet already stopped) and cleared in `end` (`start.hh`). If it ever stayed set, every TX would come out silent. If PTT stays on after `tx_stop`, look at the transmit loop's short-write path in `kiss_tnc_impl.hh` and the PTT watchdog. |
| Events late by up to 0.5 s | The wake pipe isn't waking `poll`; the timeout is 500 ms. Most likely on a Windows build. |
| Client gets disconnected | It stopped reading messages and fell 8 MB behind, which only happens if it reads nothing for a long time. Audio alone never causes a disconnect. |
| TUI fields out of line after an upstream update | `config_field_row` rows 10–11 vs `draw_audio_port_section` (`UPSTREAM.md`). |

Debugging knobs in the test kit:
- `KEEP_LOG=/path run_tests.sh ...` keeps modem73's log.
- `DEBUG_TIMES=1` prints event timings in `port_client.py`.
- `FAKE_ARGS=...` replaces `fake_audio.py`'s options. The default is
  `--echo`; `FAKE_ARGS=` with nothing turns the echo off.
- `M73_ARGS=...` adds modem73 flags.
- `run_tests.sh name ...` runs single tests.

Test runs use ports 9700, 9701, 9773 and 9774, with `--ptt none` and an
empty settings file. If a run gets killed half-way, check that no stray
`modem73` or `fake_audio.py` is left on those ports before the next run.
Use `pgrep -af 'fake_audio|modem73 -h'`, and don't `pkill` from a shell
whose own command line matches the pattern. That killed a test shell
once.

## Bench testing plan

**2026-11-29:** Bell 103 loopback worked both ways on the radios.
`examples/bench.py` (`-r` on one station, `-s` on the other) now runs the
rest automatically, coordinating over the air: timing, data/frag, answer,
leases, stop/cancel, KISS, soak, plus the TUI check. See
`examples/README.md`. The steps below are the plan it covers.

1. Install this build on station A, with spare ports first and then the
   real ones. Station B keeps its current build for now.
2. Run `record_audio_port.py` while B sends. Check level and peak, and
   that the TX and busy flags line up with what's on air.
3. Run `send_test_tone.py` and check that B hears the tone. Compare
   `tx_done` time with what B records.
4. Run `bell103.py send` from A and `receive` on B, using B's old port
   until B has the new build. Then run Bell both ways, with leases.
5. Measure the CSMA waits after a lease ends, and with `answer`.
6. Then move modem73_chat's `ports.py` across and run its harness
   (`drive.py`) scenarios.
