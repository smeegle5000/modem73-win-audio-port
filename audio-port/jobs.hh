#pragma once
// modem73-audio-port: jobs and TX events.
//
// Every packet in modem73's TX queue (except beacons) belongs to a job with
// a global id. A packet modem73 splits into fragments is one job. Events go
// to every audio-port connection.

#include <chrono>
#include <cmath>
#include <cstring>
#include <functional>
#include <map>
#include <mutex>
#include <set>
#include <string>
#include <vector>

#include "../kiss_tnc.hh"

namespace audio_port {

// Who is queueing a packet on this thread. Set around calls into modem73's
// queue functions; anything not set is a KISS client (modem73's own RX
// thread marks itself "modem", the control port is wrapped as "control").
struct PushCtx {
    const char* source = "kiss";
    const char* kind = "data";
    std::string ref;
    bool answer = false;
    double audio_ms = -1;
    uint64_t pushed_job = 0;  // out: the job the last push joined
};
inline thread_local PushCtx tl_push;
inline thread_local uint64_t tl_open_frag_job = 0;  // fragments still to come on this thread

struct ScopedPush {
    PushCtx saved;
    explicit ScopedPush(PushCtx ctx) : saved(tl_push) { tl_push = std::move(ctx); }
    ~ScopedPush() { tl_push = saved; }
};

inline double wall_now() {
    return std::chrono::duration<double>(std::chrono::system_clock::now().time_since_epoch()).count();
}

class Jobs {
public:
    using Emit = std::function<void(cJSON*)>;
    Jobs(Emit emit, std::function<uint64_t()> sample_index, std::function<bool()> frag_enabled)
        : emit_(std::move(emit)), sample_index_(std::move(sample_index)),
          frag_enabled_(std::move(frag_enabled)) {}

    // TX queue push (under modem73's queue lock).
    void on_push(TxPacket& p, size_t queued) {
        p.job_tag.epoch = epoch.load();
        if (p.beacon) return;
        const PushCtx& ctx = tl_push;
        bool frag = frag_enabled_() && p.job_tag.raw == nullptr && p.data.size() >= Frag::HEADER_SIZE &&
                    p.data[0] == Frag::MAGIC;
        uint8_t fflags = frag ? p.data[4] : 0;
        std::lock_guard<std::mutex> lk(mu_);
        uint64_t job = 0;
        if (frag && !(fflags & Frag::FLAG_FIRST_FRAGMENT) && tl_open_frag_job &&
            jobs_.count(tl_open_frag_job))
            job = tl_open_frag_job;
        if (!job) {
            job = next_++;
            Job& j = jobs_[job];
            j.ref = ctx.ref;
            j.source = ctx.source;
            j.kind = ctx.kind;
            j.epoch = p.job_tag.epoch;
            j.queued_wall = wall_now();
            cJSON* e = event("tx_queued", job, j);
            cJSON_AddStringToObject(e, "source", ctx.source);
            cJSON_AddStringToObject(e, "kind", ctx.kind);
            cJSON_AddNumberToObject(e, "queue_pos", (double)queued);
            if (ctx.audio_ms >= 0) cJSON_AddNumberToObject(e, "audio_ms", std::round(ctx.audio_ms));
            send(e);
        }
        Job& j = jobs_[job];
        j.packets++;
        j.last_seen = !frag || !(fflags & Frag::FLAG_MORE_FRAGMENTS);
        if (frag) tl_open_frag_job = j.last_seen ? 0 : job;
        p.job_tag.job = job;
        p.job_tag.answer = ctx.answer;
        tl_push.pushed_job = job;
    }

    // TX thread hooks.
    void waiting(const JobTag& t, int quiet_ms, int contention_ms, bool responder) {
        std::lock_guard<std::mutex> lk(mu_);
        auto it = jobs_.find(t.job);
        if (it == jobs_.end()) return;
        cJSON* e = event("tx_waiting", t.job, it->second);
        cJSON_AddNumberToObject(e, "quiet_ms", quiet_ms);
        cJSON_AddNumberToObject(e, "contention_ms", contention_ms);
        cJSON_AddBoolToObject(e, "responder", responder);
        send(e);
    }

    // False if the packet was stopped or cancelled: don't let it on air.
    bool begin(const JobTag& t) {
        std::lock_guard<std::mutex> lk(mu_);
        if (dead_locked(t)) return false;
        auto it = jobs_.find(t.job);
        if (it == jobs_.end() || it->second.started) return true;
        Job& j = it->second;
        j.started = true;
        j.start_wall = wall_now();
        j.start_steady = std::chrono::steady_clock::now();
        cJSON* e = event("tx_started", t.job, j);
        cJSON_AddNumberToObject(e, "t", j.start_wall);
        cJSON_AddNumberToObject(e, "sample_index", (double)sample_index_());
        send(e);
        return true;
    }

    void end(const JobTag& t, bool sent) {
        std::lock_guard<std::mutex> lk(mu_);
        auto it = jobs_.find(t.job);
        if (it == jobs_.end()) return;
        Job& j = it->second;
        if (!sent) {
            drop_locked(it, "error");
            return;
        }
        j.sent++;
        if (!j.last_seen || j.sent < j.packets) return;
        cJSON* e = event("tx_done", t.job, j);
        cJSON_AddNumberToObject(e, "t", wall_now());
        cJSON_AddNumberToObject(e, "sample_index", (double)sample_index_());
        cJSON_AddNumberToObject(e, "air_ms", (double)std::chrono::duration_cast<std::chrono::milliseconds>(
                                                    std::chrono::steady_clock::now() - j.start_steady).count());
        send(e);
        jobs_.erase(it);
    }

    // Stopped (older than the current epoch) or cancelled.
    bool dead(const JobTag& t) {
        std::lock_guard<std::mutex> lk(mu_);
        return dead_locked(t);
    }

    // tx_stop: drops every job queued before the new epoch, started or not.
    std::vector<uint64_t> drop_older(uint64_t ep, const char* reason) {
        std::lock_guard<std::mutex> lk(mu_);
        std::vector<uint64_t> ids;
        for (auto it = jobs_.begin(); it != jobs_.end();) {
            auto next = std::next(it);
            if (it->second.epoch < ep) {
                ids.push_back(it->first);
                drop_locked(it, reason);
            }
            it = next;
        }
        return ids;
    }

    // tx_cancel: only a job that hasn't started. Returns an error, or null.
    const char* cancel(uint64_t job) {
        std::lock_guard<std::mutex> lk(mu_);
        auto it = jobs_.find(job);
        if (it == jobs_.end()) return "no such job waiting (unknown, done or dropped)";
        if (it->second.started) return "already started (use tx_stop)";
        cancelled_.insert(job);
        drop_locked(it, "cancelled");
        return nullptr;
    }

    // Jobs not started yet, oldest first.
    cJSON* waiting_list() {
        std::lock_guard<std::mutex> lk(mu_);
        cJSON* a = cJSON_CreateArray();
        for (auto& kv : jobs_) {
            if (kv.second.started) continue;
            cJSON* o = event("", kv.first, kv.second);
            cJSON_DeleteItemFromObject(o, "event");
            cJSON_AddStringToObject(o, "source", kv.second.source);
            cJSON_AddStringToObject(o, "kind", kv.second.kind);
            cJSON_AddNumberToObject(o, "queued_t", kv.second.queued_wall);
            cJSON_AddItemToArray(a, o);
        }
        return a;
    }

    std::atomic<uint64_t> epoch{0};

private:
    struct Job {
        std::string ref;
        const char* source = "";
        const char* kind = "";
        uint64_t epoch = 0;
        double queued_wall = 0;
        int packets = 0, sent = 0;
        bool last_seen = false, started = false;
        double start_wall = 0;
        std::chrono::steady_clock::time_point start_steady;
    };

    cJSON* event(const char* name, uint64_t job, const Job& j) {
        cJSON* e = cJSON_CreateObject();
        cJSON_AddStringToObject(e, "event", name);
        cJSON_AddNumberToObject(e, "job", (double)job);
        if (!j.ref.empty()) cJSON_AddStringToObject(e, "ref", j.ref.c_str());
        return e;
    }
    void send(cJSON* e) {
        emit_(e);
        cJSON_Delete(e);
    }
    bool dead_locked(const JobTag& t) {
        return t.epoch < epoch.load() || (t.job && cancelled_.count(t.job));
    }

    void drop_locked(std::map<uint64_t, Job>::iterator it, const char* reason) {
        cJSON* e = event("tx_dropped", it->first, it->second);
        cJSON_AddStringToObject(e, "reason", reason);
        send(e);
        jobs_.erase(it);
    }

    Emit emit_;
    std::function<uint64_t()> sample_index_;
    std::function<bool()> frag_enabled_;
    std::mutex mu_;
    std::map<uint64_t, Job> jobs_;
    std::set<uint64_t> cancelled_;  // ids only, never reused; tiny
    uint64_t next_ = 1;
};

}  // namespace audio_port
