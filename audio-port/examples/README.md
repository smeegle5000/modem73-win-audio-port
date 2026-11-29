# Audio port example scripts

Small Python clients for modem73's audio port (wire format:
`../AUDIO_PORT.md`), for trying the port by hand on a real station and as
starting points for your own modes. Standard library only (Python 3),
so they run on any station without installing anything.

| Script | For |
|---|---|
| `send_test_tone.py` | Does TX through the port work, and how long does a clip take to get on air? |
| `record_audio_port.py` | What is modem73 hearing? Saves RX audio to a WAV and checks the stream |
| `bell103.py` | A whole mode modem73 knows nothing about (Bell 103), over the port: send, receive with busy leases, loopback |
| `bench.py` | The on-air bench test: two stations, every test case, timing sent over the radio |
| `port.py` | The client the scripts share (not run on its own) |

Each takes the audio port as `host:port`, `host` or `:port`; the default
is `127.0.0.1:8074`. Run them from this folder (they import `port.py`).

> `send_test_tone.py`, `bell103.py send` and `bell103.py loopback`
> **key the radio**. They go through modem73's normal queue and CSMA, so
> they wait for a clear channel like any packet, but they do transmit.
> `record_audio_port.py` and `bell103.py receive` only listen
> (`receive` does mark the channel busy while it hears Bell; that holds
> back modem73's own TX, it doesn't transmit).

---

## send_test_tone.py

Queues one tone as a `TX_AUDIO` clip and follows it until it has been
sent, printing each step with the time since it was queued.

    python3 send_test_tone.py [host:port] [--freq HZ] [--seconds S] [--level L] [--answer]

| Option | Default | Meaning |
|---|---|---|
| `--freq` | 1000 | tone frequency, Hz |
| `--seconds` | 2 | tone length |
| `--level` | 0.5 | amplitude, 0..1 (modem73's TX level is applied on top) |
| `--answer` | off | ask for modem73's fast "responder" channel access, as a reply would |

The tone has a 10 ms fade at each end so it doesn't click.

Example output:

    queued job 1: 1 s of 1000 Hz at 0.5
      0.11s  waiting: quiet 683 ms + random 3891 ms
      4.40s  on air (sample_index 308224)
      6.31s  done, 1909 ms on air incl. PTT lead/tail

- `waiting`: CSMA's draw for this clip, i.e. the quiet time it needs plus
  its random wait (`(responder)` with `--answer`).
- `on air`: PTT on. `sample_index` is the RX audio position at that
  moment (see `record_audio_port.py`).
- `done`: PTT off, with the total time on air including modem73's PTT
  lead and tail.
- `dropped: <reason>` if the clip was stopped, cancelled or failed.

Exit code 0 if it went on air, 1 if not.

Useful for: checking TX audio level and PTT, and seeing the channel-access
delay (run it twice, with and without `--answer`).

---

## record_audio_port.py

Records RX audio from the port to a WAV file and reports what the stream
said on the way.

    python3 record_audio_port.py [host:port] [--seconds S] [--out FILE] [--float]

| Option | Default | Meaning |
|---|---|---|
| `--seconds` | 5 | how much to record |
| `--out` | `rx_capture.wav` | output file |
| `--float` | off | write a 32-bit float WAV (exactly what the port sent) instead of 16-bit |

Example output:

    recording 4 s from :9774 ...
    wrote rx.wav: 4.00 s, 188 chunks, sample_index 353280 .. 545792
    peak 0.801
    9 chunk(s) while modem73 was transmitting

- `sample_index a .. b`: the audio's position in modem73's RX stream
  (samples since modem73 started). TX events use the same count.
- `peak`: the loudest sample; `(CLIPPING)` at full scale. On flat FM audio,
  peak and clipping are what matter (noise is about as loud as a signal).
- `(!) gap flag(s) / break(s)`: this client fell behind and modem73
  skipped it ahead, so the WAV has a jump in it. Normal load shouldn't
  cause this.
- `chunk(s) while modem73 was transmitting`: RX audio flagged as heard
  during our own TX.
- `chunk(s) while channel occupancy was high`: flagged busy.

Exit code 0 if it recorded the full length.

Useful for: listening to what the radio gives modem73, checking input
level, and confirming the RX stream is continuous.

---

## bell103.py

Bell 103: 300 baud FSK, originate tones mark 1270 Hz / space 1070 Hz
(default) or answer tones mark 2225 / space 2025 Hz (`--answer`).
Asynchronous framing: a start bit (space), 8 data bits LSB first, a stop
bit (mark), and mark between bytes; 300 ms of mark lead-in.

    python3 bell103.py send     [host:port] "TEXT" [--answer]
    python3 bell103.py receive  [host:port] [--seconds S] [--answer] [--no-lease] [--hear-own]
    python3 bell103.py loopback [host:port] "TEXT" [--answer]

| Option | Default | Meaning |
|---|---|---|
| `--answer` | off | use the answer tone pair |
| `--seconds` | 30 | `receive`: how long to listen |
| `--no-lease` | off | `receive`: don't mark the channel busy while hearing Bell |
| `--hear-own` | off | `receive`: also decode audio flagged as our own TX |

**send** encodes the text, queues it as a `TX_AUDIO` clip and follows it
to `tx_done`:

    job 2: 24 bytes, 1.20 s of Bell 103 (originate)
      on air
      done (2094 ms)

**receive** decodes RX audio as it arrives and prints the text as it's
decoded. Once it is sure it hears Bell (a carrier with 10 bits of steady
mark, on frequency) it sends a busy lease (`channel_busy`, 1000 ms) every
300 ms, so modem73 won't transmit over it, even in sync-only CSMA, which
can't hear Bell itself. When the carrier goes, it stops renewing and the
channel frees up about a second later. Other tones (modem73's own lead
tone, a test tone) don't count as Bell and get no lease.

    listening 22 s for Bell 103 (originate) on :9774
    [bell] CQ CQ DE VK6SME [end]
    [bell] second over [end]

    2 Bell carrier(s) heard, 2 with text, 6 busy lease(s) sent, 0 framing error(s)

(That run also had a 1000 Hz test tone and modem73's lead tones on the
channel; none of them was taken for Bell.)

It skips audio flagged as our own TX (unless `--hear-own`) and restarts
the decoder after a gap. Exit code 0 if it decoded anything.

**loopback** sends, then decodes the same text back from RX audio on the
same connection, printing what came back. It needs something that plays
the TX back into the receiver: a second station on the same frequency, or
the test kit's `../test/fake_audio.py --echo`.

    decoded back: b'CQ CQ DE VK6SME BELL 103'

How the receiver works, for adapting it: input is decimated to 9600 Hz
(32 samples per bit). A one-bit sliding correlator per tone gives mark and
space power. The carrier is "on" when the two tones carry clearly more
power than two noise reference bins 500 Hz outside the pair (averaged
over about 4 bits, held 2 bits), so loud flat FM noise doesn't fool it.
The UART needs 10 bits of steady mark before it accepts a start bit (and
the mark must beat bins 150 Hz either side of it, so an off-frequency
tone can't pass as mark), times each bit from the start bit's edge, and
drops a byte if the carrier fades mid-byte. The constants are at the top of the file.

Two stations by hand: on B `python3 bell103.py receive :8074 --seconds 60`,
then on A `python3 bell103.py send :8074 "CQ CQ DE VK6SME"`.

---

## bench.py

The on-air bench test. Run it on both stations at once: `-r` on one
(start it first), `-s` on the other. The two scripts talk to each other
over the radio using modem73 data packets in the stations' current mode,
and go through every test in both directions. Each station measures with
its own RX audio and `sample_index` and sends what it measured back over
the air, so the two clocks don't need to agree. When a test needs someone
to watch a radio or a screen, it waits for Enter first, then asks what
was seen and records the answer.

    python3 bench.py -r [--port HOST:PORT] [--kiss HOST:PORT]
    python3 bench.py -s [--port HOST:PORT] [--kiss HOST:PORT] [--soak MIN]
                        [--only timing,data,...] [--one-way] [--level 0..1]

| Option | Default | |
|---|---|---|
| `--port` | `127.0.0.1:8074` | this station's audio port |
| `--kiss` | `127.0.0.1:8001` | this station's KISS port, for the `kiss` test (skipped if nothing is there) |
| `--soak` | `3` | minutes for the `soak` test |
| `--only` | all | comma-separated tests to run |
| `--one-way` | off | only S->R, not R->S as well |
| `--level` | `0.5` | test tone and Bell level |
| `--control` | `127.0.0.1:8073` | this station's control port: `get_config`'s `payload_size` sizes the control packets to fit the mode |
| `--chunk` | `200` | largest control packet. It's lowered to fit the mode, and if modem73 still drops one as too big, the message is sent again in smaller pieces |
| `--auto` | off | answer every prompt "y" (for trying it without radios, below) |
| `--auto-delay` | `1` | with `--auto`: seconds before each answer (a slow operator) |

> It **keys both radios**, repeatedly, for about 25 minutes with the
> default 3-minute soak. Both stations must be on a frequency you may
> use, in the same modem73 mode. Nothing else (modem73_chat, other KISS
> clients) should be using the two modem73s: they'd see the test packets
> as KISS frames.

**The tests:**

| Test | What happens | Passes when |
|---|---|---|
| `timing` | X sends a 2 s tone (843.75 Hz, clear of Bell and of modem73's 1500 Hz lead tone) | Y heard 2000 ms ± 120 ms, no clipping. Also shows CSMA's draw, `air_ms`, the lead/tail overhead and X's own TX flag. |
| `tui` | after `timing`, each station's operator checks the TUI | `TX  2.0s` in RECENT and AUDIO PORT on (answer `s` if there's no TUI) |
| `data` | 5 DATA_TX packets | Y got all 5 as DATA_RX, with SNR, BER and mode shown |
| `frag` | one 3000-byte DATA_TX | one job, received whole (same CRC). Skipped without sending if either station has fragmentation off (read from its control port), or if the sender refuses the packet. |
| `answer` | Y replies to X's 1 s prompt tone, with `answer` and without | with `answer`, `responder` is true. The time to key up is shown for both. |
| `lease` | X sends 12 s of Bell 103; Y's Bell receiver holds busy leases, and Y queues a tone 2 s into the Bell | Y's tone waits until the Bell has ended. Then again with leases off, for comparison (shown as INFO). |
| `stop` | **manual**: X's operator watches X's radio. A 10 s tone, `tx_stop` 4 s after PTT on, then a 1 s tone | the tone was cut, `tx_dropped` `stopped`, the 1 s tone went out, and the operator saw the radio unkey |
| `cancel` | X takes a lease, queues a tone, `tx_cancel`s it | `cancelled`, never keyed, Y heard nothing |
| `kiss` | X sends a frame to its own KISS port | it's a job with `source: "kiss"`, and Y received it |
| `soak` | both listen for `--soak` minutes with Bell leases on, and send some traffic | no false Bell locks, no gap flags, no breaks in `sample_index` |

X is the transmitting station and Y the other one; each test runs S->R,
then R->S.

Output on S, from a run over the fake channel (below):

    == timing S->R ==
      [S] sent 2 s tone: on air 2901 ms
    PASS  timing S->R: heard 2027 ms (+27 ms), peak 0.497; on air 2901 ms for a 2000 ms clip (901 ms of lead tone, PTT lead/tail), CSMA drew 300+1195 ms, TX flag 2901 ms
    ...
    PASS  answer S->R: answer=True: keyed up 1429 ms after the prompt ended (quiet 300 + random 1043 ms, responder True)
    INFO  answer S->R: answer=False: keyed up 3925 ms after the prompt ended (quiet 823 + random 3019 ms, responder False)
    PASS  lease S->R: leases on: 39 leases, decoded 100% of the text; tone keyed up 6635 ms after the Bell ended
    PASS  stop S->R: stopped 4012 ms after PTT on; tone heard 3243 ms; tx_dropped 'stopped' 0 ms after the stop; TX flag off 64 ms after it; next tone heard 1003 ms; operator: 'y'

At the end S prints a summary of every result. Both stations write
everything they measured to `bench-s-<time>.jsonl` / `bench-r-<time>.jsonl`
in the folder they run in.

**Lost packets.** A packet that doesn't decode is normal on air, so
either side's message can go missing at any point, including around
the prompts:
- S sends every request again after 30 s with no answer.
- R answers a repeat of something it has already answered with the same
  answer again (its first answer was lost).
- R answers a repeat of something it's still on (its operator hasn't
  answered yet, or the test is still running) with "busy". S then keeps
  waiting, asking again every 60 s, for as long as R keeps saying busy.
  So an operator at R can take as long as they like.
- After 4 silences in a row, S asks its operator whether to retry, skip
  that test or quit.
- When R finishes its part of a test, it sends its result ("done") at
  once, so S never sits waiting to see something that isn't going to
  happen (a packet R's modem73 dropped, say). If "done" is lost, S asks
  for the result. R holds "done" back when S is the one measuring right
  after R's transmission (the `answer` and `lease` tests), so that packet
  doesn't get in the way.

A test whose own tone or packet was lost shows as FAIL ("heard no
tone"). Run just that test again with `--only`. Ctrl-C on either
station sends `tx_stop` before quitting, so nothing is left keyed.

**Reading the numbers:**
- **"heard" shorter than the clip** means the radio clipped the start
  (PTT or VOX too slow for modem73's lead). Longer means the tone tracker
  hung on, which is unlikely.
- **"lead tone"** is `air_ms` minus the clip: modem73's signature lead,
  gap and tail around every transmission.
- **"keyed up N ms after the Bell ended"** with leases on is what a
  Bell/CW user waits after their frame: the lease runs out, then CSMA's
  full quiet time and random wait. Fake-channel runs gave 4–7 s.
- **leases off, "held it off"** means modem73's own CSMA heard the Bell
  anyway (normal CSMA can; sync-only can't). "keyed up ... BEFORE the
  Bell ended" means it transmitted over it, which is what leases are for.

**Trying it without radios:** `../test/fake_channel.py` joins two
modem73s like two radios on one frequency (half duplex, low noise):

    python3 ../test/fake_channel.py 9800 9810 &
    ../../modem73 -h --config /tmp/a.settings --ptt none --frag -d tcp:127.0.0.1:9800 -p 9801 --control-port 9803 --audio-port 9804 &
    ../../modem73 -h --config /tmp/b.settings --ptt none --frag -d tcp:127.0.0.1:9810 -p 9811 --control-port 9813 --audio-port 9814 &
    python3 bench.py -r --port :9814 --kiss :9811 --auto &
    python3 bench.py -s --port :9804 --kiss :9801 --auto --soak 1

(empty files for the two `--config`s). Every test passed this way on
2026-11-29. `fake_channel.py --drop 0.3` loses 30% of transmissions,
whole. With that, and `--auto-delay 50` on R, a run lost 27
transmissions and got through with 26 re-sends and 3 "busy" answers,
without stalling.

---

## What these scripts use, and what is tested

Every function of the audio port, with:
- **Scripts**: which of the three scripts use it: T = `send_test_tone.py`,
  R = `record_audio_port.py`, B = `bell103.py`. A dash means none of them does.
- **Automated test**: the test in `../test/port_client.py` that checks it
  (run with `../test/run_tests.sh`, against a throwaway modem73 with a fake
  sound card). "not tested" means nothing checks it automatically.

### Messages

| Function | Scripts | Automated test |
|---|---|---|
| RX_AUDIO: float32 samples | R, B | `rx_continuity`, `example_record` |
| RX_AUDIO: `sample_index`, continuous between chunks | R (checks it), T (shown at `tx_started`) | `rx_continuity`, `example_record` |
| RX_AUDIO flag 0x01, our own TX | R (counts it), B (skips it) | not tested |
| RX_AUDIO flag 0x02, channel busy | R (counts it) | not tested |
| RX_AUDIO flag 0x04, gap | R (reports it), B (resets on it) | `slow_client_gap`, `subscribe` |
| TX_AUDIO clip through queue / CSMA / PTT | T, B | `tx_audio` (also checks the audio reached the sound card) |
| TX_AUDIO header `ref` | T, B | `tx_audio` |
| TX_AUDIO header `label` | T, B | not checked (log only) |
| TX_AUDIO header `answer` | T (`--answer`) | `answer` |
| `tx` reply: `job`, `queue_pos` | T, B (`job`) | `tx_audio` (`job`); `queue_pos` not checked |
| `tx` reply errors: bad header, odd length, empty | - | `tx_audio_errors` |
| `tx` reply error: queue full | - | not tested |
| DATA_TX (modem73 encodes the packet) | - | `data_roundtrip` |
| DATA_TX header `oper_mode` | - | not tested |
| DATA_TX errors: empty packet | - | `data_tx_errors` |
| DATA_RX: packet with its info and `sample_index` | - | `data_roundtrip` |
| Unknown message type skipped | - | `errors` |

### Commands

| Function | Scripts | Automated test |
|---|---|---|
| `hello`: `sample_rate`, `features` | T, R, B (`sample_rate`) | `hello` |
| `hello`: `port_version`, `sample_index` | - | not checked (`hello` prints `port_version`) |
| `subscribe` `rx_audio: false` | T, B send | `subscribe` |
| `subscribe` `rx_audio: true` (back on, with gap flag) | - | `subscribe` |
| `channel_busy` lease, renewed | B receive | `busy_lease`, `bell103_lease` |
| `channel_busy` capped at 2000 ms, `ref` echoed | - | `busy_lease` |
| Lease holding TX in sync-only CSMA, which can't hear Bell | B receive | `bell103_lease` (with and without the lease) |
| `tx_stop` on air: cut, PTT off, queue emptied | - | `tx_stop` |
| `tx_stop` while a job waits in CSMA | - | `tx_stop_in_csma` |
| `tx_cancel` (waiting job ok, started job refused, unknown job) | - | `cancel_and_queue` |
| `queue` | - | `cancel_and_queue` |
| `id` echoed in replies | - | `hello`, `errors` |
| Errors: bad JSON, unknown command | - | `errors` |

### Events

| Function | Scripts | Automated test |
|---|---|---|
| `tx_queued`: `source`, `kind`, `ref` | T, B (read, not shown) | `tx_audio`, `other_sources`, `data_roundtrip` |
| `tx_queued`: `queue_pos`, `audio_ms` | - | `tx_audio` (`audio_ms`); `queue_pos` not checked |
| `tx_waiting`: `quiet_ms`, `contention_ms`, `responder` | T | `answer` (`responder`); `tx_audio` sees the event |
| `tx_started`: `t`, `sample_index` | T, B | `tx_audio`, `bell103_lease` (`t`) |
| `tx_done`: `air_ms`, `sample_index` | T, B | `tx_audio` |
| `tx_dropped` reason `stopped` | T, B (would print it) | `tx_stop`, `tx_stop_in_csma` |
| `tx_dropped` reason `cancelled` | T, B (would print it) | `cancel_and_queue` |
| `tx_dropped` reason `error` | T, B (would print it) | not tested |
| Jobs for KISS and control-port packets (`source`) | - | `other_sources` |
| `source: "modem"` (modem73's own probe replies) | - | not tested |
| A fragmented packet is one job | - | `fragments` (needs `M73_ARGS=--frag`) |

### Behaviour and settings

| Function | Scripts | Automated test |
|---|---|---|
| Several clients at once; events go to all of them | B loopback (one), tests use up to three | `other_sources`, `bell103_lease`, `slow_client_gap` |
| Slow client skipped ahead, others unaffected | - | `slow_client_gap` |
| Client with 8 MB of unread messages disconnected | - | not tested |
| `TCP_NODELAY`, small kernel send buffer | - | not tested directly (`slow_client_gap` depends on it) |
| `--audio-port`, `--audio-port 0`, `--audio-bind` | - | `--audio-port` by every test; `0` and port-in-use checked by hand, not automated |
| Settings file keys, TUI ON/OFF and port, `--attach` | - | checked by hand in the TUI, not automated |
| LAN bind (`--audio-bind 0.0.0.0`) | - | not tested |

### Gaps worth closing

Nothing automatic checks the RX flags 0x01 and 0x02, `tx_dropped` with
reason `error`, the queue-full refusal, `oper_mode` on DATA_TX,
`source: "modem"`, the 8 MB disconnect, or the settings and TUI. The
three small scripts don't use DATA_TX / DATA_RX, `tx_stop`, `tx_cancel`
or `queue`. `bench.py` uses all of these except `queue`, and also the TX
flag (0x01); the automated tests are the other example.
