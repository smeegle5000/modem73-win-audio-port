# Audio port (modem73-audio-port)

A TCP port for programs that want modem73's raw audio, to send their own
audio clips, and to see what modem73 is transmitting. Default
`127.0.0.1:8074`, on. If the port can't be opened, modem73 logs why and
runs on without it.

Settings (all take effect when modem73 starts or restarts):

| Where | On/off | Port | Bind address |
|---|---|---|---|
| TUI: CONFIG > NETWORK > AUDIO PORT | `Audio Port` ON/OFF | `Audio Port #` | - |
| Settings file | `audio_port_enabled=1` | `audio_port=8074` | `audio_bind_address=127.0.0.1` |
| Command line | `--audio-port 0` = off | `--audio-port PORT` | `--audio-bind ADDR` |

The command line wins over the settings file, as for modem73's own
settings. The TUI saves to the settings file, including when it is
attached (`--attach`) to a headless modem73. LAN mode in the TUI does not
change the audio port's bind address.

Any number of clients can connect. There is no handshake or registration:
events go to every connection, and a reply goes back to the connection that
sent the request.

Status column: **yes** = built, *planned* = described here but not built yet.

## Framing

Every message, both ways:

```
[length u32, big-endian][type u8][payload]
```

`length` counts the type byte plus the payload. Everything inside a payload
is **little-endian**. Audio is always **mono float32, -1.0 to 1.0, at
modem73's sample rate** (48000; `hello` reports it). A client skips message
types it doesn't know.

| Type | Name | Direction | Payload | Status |
|---|---|---|---|---|
| `0x01` | RX_AUDIO | modem73 -> client | `flags u8`, 3 zero bytes, `sample_index u64`, float32 samples | yes |
| `0x02` | TX_AUDIO | client -> modem73 | `header_len u32`, JSON header, float32 samples | yes |
| `0x03` | DATA_TX | client -> modem73 | `header_len u32`, JSON header, packet bytes | yes |
| `0x04` | DATA_RX | modem73 -> client | `header_len u32`, JSON info, packet bytes | yes |
| `0x05` | MSG | both | one UTF-8 JSON object: a command, reply or event | yes |

## RX audio

Sent as modem73 captures it, in chunks of about 1024 samples (~21 ms).
The samples sit at payload offset 12.

`sample_index` is the number of the chunk's first sample, counted from 0
when modem73 started. It runs on unbroken from chunk to chunk unless the gap
flag is set. TX events give positions on the same count, so a
client can tell which samples were its own transmission. Use it, not the
client's own clock, to line things up.

| Flag | Meaning |
|---|---|
| `0x01` | modem73 is transmitting (its decoders are blanked) |
| `0x02` | channel occupancy is high (over 50%) |
| `0x04` | gap: samples were skipped before this chunk |

A client that doesn't keep up is never waited for. Once it has about 1 s of
audio waiting, modem73 drops that backlog and carries on from the current
audio, setting the gap flag on the next chunk. A new connection starts with
live audio, not a backlog.

## TX audio (`TX_AUDIO`)

Payload: `header_len u32`, then a JSON object of `header_len` bytes, then the
clip as float32 samples. The header may be `{}`.

| Key | Default | Meaning |
|---|---|---|
| `ref` | none | any string; echoed in the reply and in every event for this job |
| `answer` | `false` | the clip answers something just heard: use modem73's fast "responder" channel access (short quiet, small dither) instead of the full backoff. Ignored in ranked sync CSMA, as for modem73's own replies |
| `label` | none | shown in modem73's log only |

The clip goes into modem73's normal TX queue, so it waits for CSMA and is
sent with modem73's own PTT lead and tail and TX level (`--tx-level`), in
order with KISS and control-port packets. Samples are clamped to -1..1;
NaN or infinity become 0.

Reply, on the submitting connection only:

```json
{"reply": "tx", "ok": true, "ref": "abc", "job": 1042, "queue_pos": 0}
```

or `"ok": false` with an `"error"`: bad header, not a whole number of
float32 samples, empty clip, `queue full` (256 packets waiting).

## Data packets (`DATA_TX`, `DATA_RX`)

`DATA_TX` sends a packet for modem73 to encode, the way a KISS frame or the
control port's `tx` does (same queue, same fragmentation with `--frag`),
but as a job with events. Payload: `header_len u32`, JSON header, packet
bytes. Header: as `TX_AUDIO` (`ref`, `answer`, `label`) plus `oper_mode`
(per-packet mode, as the control port's `tx`; default -1 = current mode).
Reply: the same `{"reply": "tx", ...}` as `TX_AUDIO`.

`DATA_RX` goes to every connection for every frame modem73 decodes, with
the frame's info and its bytes together. Payload: `header_len u32`, JSON
info, packet bytes. The info has the same fields as the control port's
`rx_frame` (`seq`, `time`, `snr`, `ber_pct`, `level_db`, `size`,
`reassembled`, `modem`, `mode`, `oper_mode`/`robust_mode`/`mfsk_mode`,
`callsign`, `callsign_source`, probe fields), plus `sample_index`: the RX
audio position when modem73 finished decoding it (just after the frame
ended on air).

```json
{"seq": 812, "time": 1794731240.03, "snr": 14.9, "ber_pct": 0.0, "level_db": -31.2, "size": 26,
 "reassembled": false, "modem": "ofdm", "mode": "QPSK 1/2 N", "oper_mode": 9,
 "callsign": "VK6SME", "callsign_source": "phy", "sample_index": 89400000}
```

The KISS port still gets the same frames for KISS clients. A `DATA_RX`
also arrives for frames KISS doesn't get (modem73's probes and probe
replies, flagged `probe` / `probe_reply`).

## Jobs and events

Everything in modem73's TX queue is a **job** with an id that is unique
for this modem73 run: audio clips, and also KISS and control-port packets.
A packet that modem73 splits into fragments (`--frag`) is one job. Beacons
(presence tones) are not jobs.

Events go to **every** connection, as MSGs with an `"event"` key:

```json
{"event": "tx_queued",  "job": 1042, "ref": "abc", "source": "audio", "kind": "audio", "queue_pos": 0, "audio_ms": 1000}
{"event": "tx_waiting", "job": 1042, "ref": "abc", "quiet_ms": 250, "contention_ms": 600, "responder": false}
{"event": "tx_started", "job": 1042, "ref": "abc", "t": 1794731234.512, "sample_index": 89123456}
{"event": "tx_done",    "job": 1042, "ref": "abc", "t": 1794731237.701, "sample_index": 89276576, "air_ms": 3189}
{"event": "tx_dropped", "job": 1042, "ref": "abc", "reason": "error"}
```

- `ref` only appears when the submitter gave one.
- `source`: `audio` (this port: `TX_AUDIO` or `DATA_TX`), `kiss`, `control` (control port), `modem`
  (modem73's own, e.g. probe replies). `kind`: `audio` (a clip) or `data`
  (a packet modem73 encodes).
- `queue_pos`: packets ahead of it when it was queued. `audio_ms`: clip
  length (audio jobs only).
- `tx_waiting`: CSMA has started on the job, with the quiet time and
  random wait it drew. A fragmented job can wait more than once. Without
  CSMA there is none.
- `tx_started`: modem73 starts sending the job (PTT on, or continuing a
  burst). `tx_done`: its last audio has been written out; when it ends a
  burst, after the tail and PTT off. `t` is modem73's wall clock (Unix
  seconds); `sample_index` is the RX audio position at that moment.
  `air_ms` is `tx_done` minus `tx_started`; for a fragmented job that went
  out in several bursts it includes the waits between them.
- `tx_dropped` `reason`: `stopped` (`tx_stop`), `cancelled` (`tx_cancel`),
  `error` (modem73 couldn't encode it, e.g. too big for the mode).

## Commands

A command is a MSG with a `"cmd"` key. It may carry `"id"` (any JSON value),
which the reply echoes. Every reply has `"reply"` (the command's name) and
`"ok"`. A failure has `"ok": false` and an `"error"` string.

| Command | Does | Reply | Status |
|---|---|---|---|
| `{"cmd": "hello"}` | optional; nothing depends on it | `port_version`, `sample_rate`, `sample_index` (now), `features` (list) | yes |
| `{"cmd": "subscribe", "rx_audio": false}` | this connection stops (`true`: restarts) getting RX audio. Replies, events and data always come | `ok` | yes |

| `{"cmd": "channel_busy", "ms": 800, "ref": "bell"}` | **busy lease**: the channel counts as busy for `ms` from now (at most 2000). Send again to extend | `ms` (granted, after the 2000 cap), `ref` echoed | yes |
| `{"cmd": "tx_stop"}` | **stops the radio**: cuts the transmission in progress and empties the whole TX queue, whoever queued it (KISS and control-port packets too). New jobs are accepted straight away | `cut` (was something on air), `dropped` (job ids) | yes |
| `{"cmd": "tx_cancel", "job": 1042}` | removes one job that hasn't started. Any client may cancel any job | `job`; fails if it's unknown, finished or already started | yes |
| `{"cmd": "queue"}` | lists jobs not started yet, oldest first | `jobs`: `[{"job", "ref", "source", "kind", "queued_t"}]` | yes |

### Stopping

`tx_stop` sends `tx_dropped` with `reason` `"stopped"` for every job it
drops, including the one it cut. Audio already buffered for the sound card
is thrown away too, so the transmission ends within modem73's PTT tail
(tens of ms), through its normal PTT-off path. A job waiting in CSMA gives
up its wait. A beacon in progress or waiting is stopped too.

`tx_cancel` sends `tx_dropped` with `reason` `"cancelled"`. To stop a job
already on air, use `tx_stop`.

One narrow case: with CSMA off, a packet modem73 has just taken off the
queue when the stop arrives can still key PTT for its lead and tail,
without sending any audio.

### Busy leases

For a client that hears something modem73 can't decode (Bell, CW, voice):
while it hears it, it keeps the channel marked busy so modem73 doesn't
transmit over it. It works in every CSMA mode, including sync-only.

It's a lease, not an on/off switch: "busy for the next `ms`". To keep the
channel busy, send it again before it runs out (every few hundred ms);
when you stop, it expires by itself. There is no "busy off". Leases from
all clients combine (the latest end wins). The 2 s cap means a client
that dies mid-lease, or asks for an hour, blocks TX for 2 s at most.

modem73 treats a lease like its own receive lockout: a queued job waits,
and once the lease ends it needs CSMA's full quiet time plus its random
wait, as after any busy channel. A client stuck renewing forever is
caught by modem73's existing override, which transmits anyway after the
channel has been busy for about 30 s (twice that if it was already
waiting when the lease began). While a lease runs, the control port's
`get_status` reports `channel_state` `"rx"`.

Example for a Bell decoder: on the first sign of a frame, lease what's
left of it plus a margin, renew every few hundred ms while decoding, stop
when the frame ends. For CW: on each key-down, lease ~1500 ms (covers the
gaps between words).

Errors: invalid JSON gets `{"reply": "error", "ok": false, "error": "bad json"}`,
and an unknown command gets the same with `"unknown command"`.

Messages (replies, events, data) are never dropped. A client that lets
8 MB of them pile up unread is disconnected.

## Example (Python, stdlib)

```python
import array, json, socket, struct

s = socket.create_connection(("127.0.0.1", 8074))

def send(mtype, payload):
    body = bytes([mtype]) + payload
    s.sendall(struct.pack(">I", len(body)) + body)

def recv_exact(n):
    buf = b""
    while len(buf) < n:
        chunk = s.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("closed")
        buf += chunk
    return buf

def read():
    (length,) = struct.unpack(">I", recv_exact(4))
    body = recv_exact(length)
    return body[0], body[1:]

send(0x05, json.dumps({"cmd": "hello"}).encode())
while True:
    mtype, p = read()
    if mtype == 0x01:
        flags = p[0]
        (index,) = struct.unpack_from("<Q", p, 4)
        samples = array.array("f", p[12:])   # or numpy.frombuffer(p, "<f4", offset=12)
    elif mtype == 0x05:
        print(json.loads(p))
```

Examples: `audio-port/examples/` - a test tone, an RX recorder, and a
Bell 103 modem (send / receive with busy leases / loopback). See its README.

Tests: `audio-port/test/run_tests.sh` starts a throwaway modem73 (spare ports,
`--ptt none`, `audio-port/test/fake_audio.py --echo` as its sound card) and runs
`audio-port/test/port_client.py` against it, including the examples.
