#pragma once
// modem73-audio-port: the few things modem73's own files need to know
// about the harness. Included from kiss_tnc.hh and miniaudio_audio.hh.
// Everything is empty, null or false by default, so modem73 behaves as
// stock until the harness fills it.

#include <atomic>
#include <cstdint>
#include <functional>
#include <cstdio>
#include <cstring>
#include <memory>
#include <string>
#include <vector>

namespace audio_port {

class Harness;

// Carried on every TxPacket (TxPacket::job_tag).
struct JobTag {
    uint64_t job = 0;    // 0 = not tracked (beacons, or no audio port)
    uint64_t epoch = 0;  // tx_stop count when queued: older packets are stopped
    std::shared_ptr<const std::vector<float>> raw;  // audio clip: played instead of encoding data
    bool answer = false;  // fast "responder" channel access
};

// Called from modem73's TX thread. quiet/contention are the CSMA gate's
// draws for this packet.
struct TxHooks {
    std::function<void(const JobTag&, int quiet_ms, int contention_ms, bool responder)> waiting;
    std::function<bool(const JobTag&)> cancelled;        // polled during CSMA: true = give up on it
    std::function<void(const JobTag&)> begin;             // about to transmit this packet
    std::function<void(const JobTag&, bool sent, bool last)> end;  // transmit() returned; last = PTT off
};

// While set, MiniAudio::write() drops what's buffered and writes nothing,
// so the transmission in progress ends at once through modem73's normal
// tail and PTT-off path (tx_stop).
inline std::atomic<bool> g_tx_abort{false};

// An audio clip's entry in the TUI's packet list: mode "AUDIO 2.0s", size 0.
// clip_len() gives the "2.0s" part back to the list, so it shows the
// length in place of the byte count (nullptr = not a clip).
inline std::string clip_mode(size_t samples, int sample_rate) {
    char b[32];
    double s = sample_rate > 0 ? (double)samples / sample_rate : 0.0;
    snprintf(b, sizeof b, s < 100 ? "AUDIO %.1fs" : "AUDIO %.0fs", s);
    return b;
}
inline const char* clip_len(const std::string& mode) {
    return mode.compare(0, 6, "AUDIO ") == 0 ? mode.c_str() + 6 : nullptr;
}

}  // namespace audio_port
