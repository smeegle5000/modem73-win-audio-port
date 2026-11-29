#pragma once
// modem73-audio-port: connects the audio port to a running KISSTNC and
// handles what clients send. main() calls audio_port::start(tnc, config)
// and audio_port::tag_control(ctrl_iface).

#include <cmath>
#include <memory>
#include <string>

#include "audio_port.hh"
#include "jobs.hh"

static_assert(__BYTE_ORDER__ == __ORDER_LITTLE_ENDIAN__,
              "the audio port sends float32 as-is and needs a little-endian host");

namespace audio_port {

inline const char* FEATURES[] = {"rx_audio", "subscribe", "tx_audio", "jobs", "data", "channel_busy", "tx_stop", "tx_cancel", "queue"};

constexpr int MAX_LEASE_MS = 2000;

// Marks packets the control port queues as source "control".
inline void tag_control(ControlPort::TNCInterface& ci) {
    auto wrap = [](auto fn) {
        return [fn](auto&&... args) {
            PushCtx ctx;
            ctx.source = "control";
            ScopedPush scope(ctx);
            return fn(std::forward<decltype(args)>(args)...);
        };
    };
    if (ci.tx_data) ci.tx_data = wrap(ci.tx_data);
    if (ci.send_probe) ci.send_probe = wrap(ci.send_probe);
    if (ci.send_beacon) ci.send_beacon = wrap(ci.send_beacon);
}

class Harness {
public:
    Harness(KISSTNC& tnc, const TNCConfig& config)
        : tnc_(tnc), port_(g_opts, config.sample_rate),
          jobs_([this](cJSON* e) { port_.broadcast(e); },
                [this] { return port_.sample_index(); },
                [this] { return tnc_.config_.fragmentation_enabled; }) {}

    ~Harness() {
        // modem73's threads have stopped by now
        tnc_.rx_tap = nullptr;
        tnc_.tx_queue_.on_push = nullptr;
        tnc_.tx_hooks = TxHooks{};
        g_tx_abort = false;
        tnc_.rx_frame_hook = nullptr;
        port_.stop();
    }

    bool start() {
        port_.on_message = [this](AudioPort&, InMsg& m) { handle(m); };
        if (!port_.start()) return false;
        tnc_.rx_tap = [this](const float* samples, int n) {
            tl_push.source = "modem";  // packets queued on the RX thread are modem73's own (probe replies)
            int64_t now = steady_now_ms();
            if (now < lease_until_ms_.load())
                tnc_.last_channel_busy_ms_.store(now);  // so CSMA counts quiet from the lease's end
            uint8_t flags = 0;
            if (tnc_.is_transmitting()) flags |= RX_TX_BLANKING;
            if (tnc_.channel_occupancy() > 50) flags |= RX_CHANNEL_BUSY;
            port_.push_rx_audio(samples, n, flags);
        };
        tnc_.tx_queue_.on_push = [this](TxPacket& p, size_t queued) { jobs_.on_push(p, queued); };
        tnc_.tx_hooks.waiting = [this](const JobTag& t, int q, int c, bool r) { jobs_.waiting(t, q, c, r); };
        tnc_.tx_hooks.cancelled = [this](const JobTag& t) { return jobs_.dead(t); };
        tnc_.tx_hooks.begin = [this](const JobTag& t) {
            std::lock_guard<std::mutex> lk(tx_mu_);
            in_tx_ = true;
            g_tx_abort = !jobs_.begin(t);  // a stopped packet that got this far goes out silent
        };
        tnc_.tx_hooks.end = [this](const JobTag& t, bool sent, bool last) {
            jobs_.end(t, sent);
            if (last) {
                std::lock_guard<std::mutex> lk(tx_mu_);
                in_tx_ = false;
                g_tx_abort = false;
            }
        };
        tnc_.rx_frame_hook = [this](const std::vector<uint8_t>& payload, const RxFrameInfo& info) {
            data_rx(payload, info);
        };
        return true;
    }

private:
    struct Reply {
        cJSON* j;
        explicit Reply(const char* name) : j(cJSON_CreateObject()) {
            cJSON_AddStringToObject(j, "reply", name);
        }
        ~Reply() { cJSON_Delete(j); }
        Reply& ok() {
            cJSON_AddBoolToObject(j, "ok", true);
            return *this;
        }
        Reply& fail(const char* why) {
            cJSON_AddBoolToObject(j, "ok", false);
            cJSON_AddStringToObject(j, "error", why);
            return *this;
        }
    };

    void handle(InMsg& m) {
        switch (m.type) {
        case T_MSG: return handle_msg(m);
        case T_TX_AUDIO: return handle_tx_audio(m);
        case T_DATA_TX: return handle_data_tx(m);
        default: return;  // unknown types are skipped
        }
    }

    // [header_len u32][JSON header][body]; header must be an object.
    static cJSON* split_header(const std::string& payload, const char** body, size_t* body_len,
                               const char** err) {
        if (payload.size() < 4) {
            *err = "short message";
            return nullptr;
        }
        uint32_t hl = get_u32le((const uint8_t*)payload.data());
        if (hl > payload.size() - 4) {
            *err = "header_len past end of message";
            return nullptr;
        }
        cJSON* h = cJSON_ParseWithLength(payload.data() + 4, hl);
        if (!h || !cJSON_IsObject(h)) {
            cJSON_Delete(h);
            *err = "header is not a JSON object";
            return nullptr;
        }
        *body = payload.data() + 4 + hl;
        *body_len = payload.size() - 4 - hl;
        return h;
    }

    static void echo_ref(cJSON* reply, const std::string& ref) {
        if (!ref.empty()) cJSON_AddStringToObject(reply, "ref", ref.c_str());
    }

    void handle_tx_audio(InMsg& m) {
        Reply r("tx");
        const char* body;
        size_t body_len;
        const char* err = nullptr;
        cJSON* h = split_header(m.payload, &body, &body_len, &err);
        PushCtx ctx;
        ctx.source = "audio";
        ctx.kind = "audio";
        if (h) {
            read_tx_header(h, ctx);
            cJSON_Delete(h);
        }
        echo_ref(r.j, ctx.ref);
        if (err) return send(m.conn, r.fail(err));
        if (body_len == 0 || body_len % 4) return send(m.conn, r.fail("audio must be a whole number of float32 samples"));
        if (tnc_.tx_queue_.size() >= 256) return send(m.conn, r.fail("queue full"));

        auto pcm = std::make_shared<std::vector<float>>(body_len / 4);
        memcpy(pcm->data(), body, body_len);
        for (float& x : *pcm) x = std::isfinite(x) ? std::max(-1.0f, std::min(1.0f, x)) : 0.0f;
        ctx.audio_ms = pcm->size() * 1000.0 / port_.sample_rate();

        TxPacket p;
        p.job_tag.raw = std::move(pcm);
        uint64_t job;
        size_t pos;
        {
            ScopedPush scope(ctx);
            pos = tnc_.tx_queue_.size();
            tnc_.tx_queue_.push(std::move(p));
            job = tl_push.pushed_job;
        }
#ifdef WITH_UI
        if (g_ui_state) g_ui_state->tx_queue_size = tnc_.tx_queue_.size();
#endif
        if (!job) return send(m.conn, r.fail("queue full"));
        r.ok();
        cJSON_AddNumberToObject(r.j, "job", (double)job);
        cJSON_AddNumberToObject(r.j, "queue_pos", (double)pos);
        send(m.conn, r);
    }

    void send(uint64_t conn, Reply& r) { port_.send_to(conn, r.j); }

    // Header keys shared by TX_AUDIO and DATA_TX.
    static void read_tx_header(cJSON* h, PushCtx& ctx) {
        const char* ref = cJSON_GetStringValue(cJSON_GetObjectItemCaseSensitive(h, "ref"));
        if (ref) ctx.ref = ref;
        ctx.answer = cJSON_IsTrue(cJSON_GetObjectItemCaseSensitive(h, "answer"));
        const char* label = cJSON_GetStringValue(cJSON_GetObjectItemCaseSensitive(h, "label"));
        if (label) ui_log(std::string("Audio port: TX \"") + label + "\"");
    }

    // A packet for modem73 to encode, through its own queue_data_ex()
    // (fragmentation, per-packet mode), as the control port's tx does.
    void handle_data_tx(InMsg& m) {
        Reply r("tx");
        const char* body;
        size_t body_len;
        const char* err = nullptr;
        cJSON* h = split_header(m.payload, &body, &body_len, &err);
        PushCtx ctx;
        ctx.source = "audio";
        ctx.kind = "data";
        int oper_mode = -1;
        if (h) {
            read_tx_header(h, ctx);
            cJSON* om = cJSON_GetObjectItemCaseSensitive(h, "oper_mode");
            if (cJSON_IsNumber(om)) oper_mode = om->valueint;
            cJSON_Delete(h);
        }
        echo_ref(r.j, ctx.ref);
        if (err) return send(m.conn, r.fail(err));
        if (body_len == 0) return send(m.conn, r.fail("empty packet"));
        if (tnc_.tx_queue_.size() >= 256) return send(m.conn, r.fail("queue full"));
        uint64_t job;
        size_t pos;
        {
            ScopedPush scope(ctx);
            pos = tnc_.tx_queue_.size();
            tnc_.queue_data_ex(std::vector<uint8_t>(body, body + body_len), oper_mode);
            job = tl_push.pushed_job;
        }
        if (!job) return send(m.conn, r.fail("not queued (queue full, or too large to fragment)"));
        r.ok();
        cJSON_AddNumberToObject(r.j, "job", (double)job);
        cJSON_AddNumberToObject(r.j, "queue_pos", (double)pos);
        send(m.conn, r);
    }

    // RX thread: a decoded frame and its info, as one DATA_RX to everyone.
    void data_rx(const std::vector<uint8_t>& payload, const RxFrameInfo& info) {
        cJSON* j = cJSON_CreateObject();
        add_rx_frame_fields(j, info);  // same fields as the control port's rx_frame
        cJSON_AddNumberToObject(j, "sample_index", (double)port_.sample_index());
        char* txt = cJSON_PrintUnformatted(j);
        cJSON_Delete(j);
        size_t hl = txt ? strlen(txt) : 0;
        std::string s = begin_frame(T_DATA_RX, 4 + hl + payload.size());
        put_u32le(s, (uint32_t)hl);
        if (txt) {
            s.append(txt, hl);
            cJSON_free(txt);
        }
        s.append((const char*)payload.data(), payload.size());
        port_.broadcast(finish_frame(std::move(s)));
    }

    void handle_msg(InMsg& m) {
        cJSON* cmd = cJSON_ParseWithLength(m.payload.data(), m.payload.size());
        if (!cmd || !cJSON_IsObject(cmd)) {
            cJSON_Delete(cmd);
            Reply r("error");
            return send(m.conn, r.fail("bad json"));
        }
        const char* name = cJSON_GetStringValue(cJSON_GetObjectItemCaseSensitive(cmd, "cmd"));
        Reply r(name ? name : "error");
        command(m.conn, name ? name : "", cmd, r);
        cJSON* id = cJSON_GetObjectItemCaseSensitive(cmd, "id");
        if (id) cJSON_AddItemToObject(r.j, "id", cJSON_Duplicate(id, true));
        send(m.conn, r);
        cJSON_Delete(cmd);
    }

    void command(uint64_t conn, const std::string& name, cJSON* cmd, Reply& r) {
        if (name == "hello") {
            r.ok();
            cJSON_AddNumberToObject(r.j, "port_version", PORT_VERSION);
            cJSON_AddNumberToObject(r.j, "sample_rate", port_.sample_rate());
            cJSON_AddNumberToObject(r.j, "sample_index", (double)port_.sample_index());
            cJSON* f = cJSON_AddArrayToObject(r.j, "features");
            for (const char* s : FEATURES) cJSON_AddItemToArray(f, cJSON_CreateString(s));
        } else if (name == "subscribe") {
            cJSON* ra = cJSON_GetObjectItemCaseSensitive(cmd, "rx_audio");
            if (ra && !cJSON_IsBool(ra)) {
                r.fail("rx_audio must be true or false");
                return;
            }
            if (ra) port_.set_rx_audio(conn, cJSON_IsTrue(ra));
            r.ok();
        } else if (name == "channel_busy") {
            cJSON* ms = cJSON_GetObjectItemCaseSensitive(cmd, "ms");
            if (!cJSON_IsNumber(ms)) {
                r.fail("ms must be a number");
                return;
            }
            int granted = (int)std::max(0.0, std::min((double)MAX_LEASE_MS, ms->valuedouble));
            int64_t until = steady_now_ms() + granted;
            int64_t prev = lease_until_ms_.load();
            while (until > prev && !lease_until_ms_.compare_exchange_weak(prev, until)) {}
            if (granted > 0) tnc_.set_tx_lockout(granted / 1000.0f);  // CSMA treats lockout as busy
            r.ok();
            cJSON_AddNumberToObject(r.j, "ms", granted);
            cJSON* ref = cJSON_GetObjectItemCaseSensitive(cmd, "ref");
            if (cJSON_IsString(ref)) cJSON_AddStringToObject(r.j, "ref", ref->valuestring);
        } else if (name == "tx_stop") {
            bool cut;
            uint64_t ep;
            {
                std::lock_guard<std::mutex> lk(tx_mu_);
                ep = ++jobs_.epoch;
                cut = in_tx_;
                if (cut) g_tx_abort = true;  // ends the transmission in progress
            }
            tnc_.tx_queue_.remove_if([](const TxPacket&) { return true; });
#ifdef WITH_UI
            if (g_ui_state) g_ui_state->tx_queue_size = tnc_.tx_queue_.size();
#endif
            auto ids = jobs_.drop_older(ep, "stopped");
            ui_log("Audio port: TX stopped" + std::string(cut ? " (cut transmission)" : "") + ", " +
                   std::to_string(ids.size()) + " job(s) dropped");
            r.ok();
            cJSON_AddBoolToObject(r.j, "cut", cut);
            cJSON* d = cJSON_AddArrayToObject(r.j, "dropped");
            for (uint64_t id : ids) cJSON_AddItemToArray(d, cJSON_CreateNumber((double)id));
        } else if (name == "tx_cancel") {
            cJSON* job = cJSON_GetObjectItemCaseSensitive(cmd, "job");
            if (!cJSON_IsNumber(job)) {
                r.fail("job must be a number");
                return;
            }
            uint64_t id = (uint64_t)job->valuedouble;
            cJSON_AddNumberToObject(r.j, "job", (double)id);
            if (const char* err = jobs_.cancel(id)) {
                r.fail(err);
                return;
            }
            tnc_.tx_queue_.remove_if([id](const TxPacket& p) { return p.job_tag.job == id; });
#ifdef WITH_UI
            if (g_ui_state) g_ui_state->tx_queue_size = tnc_.tx_queue_.size();
#endif
            r.ok();
        } else if (name == "queue") {
            r.ok();
            cJSON_AddItemToObject(r.j, "jobs", jobs_.waiting_list());
        } else {
            cJSON_SetValuestring(cJSON_GetObjectItemCaseSensitive(r.j, "reply"), "error");
            r.fail(name.empty() ? "no cmd" : "unknown command");
        }
    }

    KISSTNC& tnc_;
    std::atomic<int64_t> lease_until_ms_{0};
    std::mutex tx_mu_;    // in_tx_ and g_tx_abort against tx_stop
    bool in_tx_ = false;  // between begin and the end of a burst
    AudioPort port_;
    Jobs jobs_;
};

// Starts the audio port unless --audio-port 0. If it can't start, modem73
// runs on without it (the reason is logged).
inline std::unique_ptr<Harness> start(KISSTNC& tnc, const TNCConfig& config) {
    if (!g_opts.enabled) {
        ui_log("Audio port: off");
        return nullptr;
    }
    auto h = std::make_unique<Harness>(tnc, config);
    if (!h->start()) return nullptr;
    return h;
}

}  // namespace audio_port
