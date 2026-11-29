# Keeping up with upstream modem73

Branch `audio-port` is upstream modem73 (`upstream` =
github.com/RFnexus/modem73) plus a short series of commits. Nearly all of
the added code is in `audio-port/`, which upstream never touches. modem73's own files only get
small hooks, each line marked `// modem73-audio-port`.

List them all:

    git grep -n "modem73-audio-port" -- ':!audio-port'

## Moving to a new upstream release

    git fetch upstream --tags
    git rebase --onto vX.Y.Z v2.5.0 audio-port   # v2.5.0 = the release we're on now
    # fix any conflicts (below), then:
    make && audio-port/test/run_tests.sh && M73_ARGS=--frag audio-port/test/run_tests.sh fragments
    git push --force-with-lease origin audio-port

Then update "the release we're on now" here. Before you rebase, read
upstream's changelog for anything that overlaps: an audio port, TX
events, a stop command, or changes to the TX loop or CSMA. If upstream
adds its own version of something, switch to theirs rather than carry both.

A conflict means upstream changed the lines next to a hook. Put the hook
back in the same place in the new code; the hooks hold no logic. Then
check that every hook below is still there (the grep above should list
about 50 lines). The tests catch a hook that is missing or misplaced.

## The hooks, and what breaks without them

| File | Hook | Feature |
|---|---|---|
| `Makefile` | `audio-port/*.hh` in `HDRS` | rebuilds when audio-port files change |
| `kiss_tnc.cc` | include `audio-port/start.hh` | everything |
| | `take_arg` in the argument loop, `help_text` in `--help` | `--audio-port`, `--audio-bind` |
| | `take_setting` in the headless settings parser | settings file (headless) |
| | `tag_control(ctrl_iface)` before the control port starts | `source: "control"` on jobs |
| | `audio_port::start(tnc, config)` after the control port | the port itself |
| `kiss_tnc.hh` | include `audio-port/hooks.hh`; `TxPacket::job_tag` | jobs, raw audio, answer |
| | `PacketQueue::on_push` (member + call in `push`) | job ids, `tx_queued` |
| | `PacketQueue::remove_if` (new method) | `tx_stop`, `tx_cancel` |
| `kiss_tnc_impl.hh` | `tx_hooks`, `rx_frame_hook` members; `friend class audio_port::Harness` | all; the friend gives the harness `tx_queue_`, `set_tx_lockout`, `last_channel_busy_ms_`, `config_` |
| | `answer` -> `gcfg.responder`, just before `CsmaGate gate(...)` | fast replies |
| | `tx_hooks.waiting` just after the gate | `tx_waiting` |
| | `tx_hooks.cancelled` at the top of the CSMA wait loop (beacon-yield exit) | stop/cancel during CSMA |
| | `tx_hooks.begin` / `end` around `transmit()` in the burst loop | `tx_started`, `tx_done`, stop on air |
| | `transmit(..., raw)` parameter + `else if (raw)` before encoding | `TX_AUDIO` |
| | `rx_frame_hook` after the frame goes into `rx_history_` | `DATA_RX` |
| | `transmit()`: `else if (raw)` log line, and `mname` for raw clips before `add_packet` | clips show as `AUDIO 2.0s` in the log and packet list |
| `miniaudio_audio.hh` | include `audio-port/hooks.hh`; `g_tx_abort` check at the top of `write()` | `tx_stop` cutting audio |
| `tnc_ui_state.hh` | include `audio-port/options.hh`; `settings_text()` in the settings writer; `take_setting` in its parser | settings file (TUI, `--attach`) |
| `tnc_ui.hh` | `clip_len` at the 3 places a packet's size is printed (RECENT list, its selected-line detail, the compact list) | clip length instead of `0B` |
| | field ids after `FIELD_RESTART`; `config_tab_of`; enter / click / edit / adjust handlers; `config_field_row` rows 10-11; `draw_audio_port_section` after the NETWORK tab's Restart | TUI CONFIG > NETWORK > AUDIO PORT |

Also used without a hook, through public members or the friend: `rx_tap`
(already upstream, unused there), `is_transmitting()`, `channel_occupancy()`,
`queue_data_ex()`, `add_rx_frame_fields()` (control port), `steady_now_ms()`,
`ui_log()`. If upstream renames one of these, the build fails in `audio-port/`.

The TUI hooks are the most likely to need re-placing, since upstream
changes `tnc_ui.hh` often. If the NETWORK tab is rearranged, keep
`config_field_row` matching what `draw_audio_port_section` draws.

## Windows

The Windows port (MODEM73-WIN) has the same file layout, and the same hooks
go in the same places, plus one extra: Windows 2.5.0 has no `rx_tap`, so it
gets added as a hook. Full steps: `WINDOWS_PORT.md`.

The Windows repo is smeegle5000/modem73-win-audio-port, with `upstream` =
github.com/RFnexus/modem73-win. Rebasing works the same way:

    git fetch upstream --tags
    git rebase --onto vX.Y.Z v2.5.0 audio-port
    make CXX=g++ CC=gcc WINDRES=windres          # in the MSYS2 MINGW64 shell
    audio-port/test/run_tests.sh && M73_ARGS=--frag audio-port/test/run_tests.sh fragments

The extra Windows hook, in `kiss_tnc_impl.hh`:

| Hook | Feature |
|---|---|
| `rx_tap` member, after `rx_frame_callback` | RX audio |
| `if (rx_tap) rx_tap(buffer.data(), n);` first in the RX loop's `if (n > 0)` block | RX audio |

So the grep lists 2 more lines on Windows than on Linux. If MODEM73-WIN
later picks up upstream's own `rx_tap`, drop these two and use theirs.

`audio-port/` is the same in both repos. `audio_port.hh` holds all the
socket code, POSIX and Winsock side by side in `namespace net`. Change it
in one repo, copy it to the other, and build and test both.
