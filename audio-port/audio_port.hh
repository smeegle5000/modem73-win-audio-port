#pragma once
// modem73-audio-port: the audio port, as a harness around stock modem73.
// Wire format and commands: audio-port/AUDIO_PORT.md.
//
// Everything here lives outside modem73's own files. It reaches modem73
// through what KISSTNC already offers (rx_tap, public getters) and the
// small hooks in audio-port/hooks.hh.

#include <atomic>
#include <cstdint>
#include <cstring>
#include <deque>
#include <functional>
#include <iostream>
#include <map>
#include <memory>
#include <mutex>
#include <string>
#include <thread>
#include <vector>

// On Windows, kiss_tnc_impl.hh brings in <winsock2.h>/<ws2tcpip.h> (and
// #undefs IN/OUT after them), so it must come before anything else here.
#include "../kiss_tnc_impl.hh"
#include "options.hh"

#ifndef _WIN32
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <netinet/tcp.h>
#include <poll.h>
#include <sys/socket.h>
#include <unistd.h>
#endif

namespace audio_port {

// ---- sockets: the only OS-specific part -------------------------------------

namespace net {
#ifdef _WIN32
using sock_t = SOCKET;
const sock_t BAD = INVALID_SOCKET;
using pollfd_t = WSAPOLLFD;

inline void clear_error() { WSASetLastError(0); }
inline std::string error_text() {
    int e = WSAGetLastError();
    if (!e) return "";
    char buf[256] = "";
    FormatMessageA(FORMAT_MESSAGE_FROM_SYSTEM | FORMAT_MESSAGE_IGNORE_INSERTS, nullptr, (DWORD)e,
                   0, buf, sizeof buf, nullptr);
    std::string s(buf);
    while (!s.empty() && (s.back() == '\r' || s.back() == '\n' || s.back() == ' ' || s.back() == '.'))
        s.pop_back();
    return s + " [" + std::to_string(e) + "]";
}
inline bool would_block() { return WSAGetLastError() == WSAEWOULDBLOCK; }
inline void close(sock_t s) { closesocket(s); }
inline void set_nonblock(sock_t s) {
    u_long one = 1;
    ioctlsocket(s, FIONBIO, &one);
}
// Like SOCK_CLOEXEC: a restarted modem73 must not hold our sockets open.
inline void no_inherit(sock_t s) { SetHandleInformation((HANDLE)s, HANDLE_FLAG_INHERIT, 0); }
inline sock_t tcp_socket() {
    sock_t s = socket(AF_INET, SOCK_STREAM, 0);
    if (s != BAD) no_inherit(s);
    return s;
}
// SO_REUSEADDR on Windows lets two processes share a port; this refuses it.
inline void set_exclusive(sock_t s) {
    int one = 1;
    setsockopt(s, SOL_SOCKET, SO_EXCLUSIVEADDRUSE, (const char*)&one, sizeof one);
}
inline void set_int(sock_t s, int level, int opt, int v) {
    setsockopt(s, level, opt, (const char*)&v, sizeof v);
}
inline sock_t accept_nb(sock_t l, sockaddr_in* a) {
    int al = sizeof *a;
    sock_t s = ::accept(l, (sockaddr*)a, &al);
    if (s == BAD) return s;
    no_inherit(s);
    set_nonblock(s);
    return s;
}
inline long send_nb(sock_t s, const char* p, size_t n) { return ::send(s, p, (int)n, 0); }
inline long recv_nb(sock_t s, char* p, size_t n) { return ::recv(s, p, (int)n, 0); }
inline int poll(pollfd_t* p, size_t n, int ms) { return WSAPoll(p, (ULONG)n, ms); }
inline bool poll_failed(int r) { return r == SOCKET_ERROR; }

// Wakes poll() from another thread. Winsock can't poll a pipe, so this is
// a loopback UDP pair, each end connected to the other: w[1] sends, w[0]
// is polled.
inline bool make_wake(sock_t w[2]) {
    w[0] = socket(AF_INET, SOCK_DGRAM, 0);
    w[1] = socket(AF_INET, SOCK_DGRAM, 0);
    if (w[0] == BAD || w[1] == BAD) return false;
    no_inherit(w[0]);
    no_inherit(w[1]);
    sockaddr_in a{};
    a.sin_family = AF_INET;
    a.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    a.sin_port = 0;
    sockaddr_in b = a;
    int al = sizeof a;
    if (bind(w[0], (sockaddr*)&a, sizeof a) != 0 || getsockname(w[0], (sockaddr*)&a, &al) != 0)
        return false;
    al = sizeof b;
    if (bind(w[1], (sockaddr*)&b, sizeof b) != 0 || getsockname(w[1], (sockaddr*)&b, &al) != 0)
        return false;
    if (connect(w[1], (sockaddr*)&a, sizeof a) != 0 || connect(w[0], (sockaddr*)&b, sizeof b) != 0)
        return false;
    set_nonblock(w[0]);
    set_nonblock(w[1]);
    return true;
}
inline void wake_send(sock_t s) {
    char b = 1;
    ::send(s, &b, 1, 0);  // buffer full = a wake is already pending
}
inline void wake_drain(sock_t s) {
    char drain[256];
    while (::recv(s, drain, sizeof drain, 0) > 0) {}
}
#else
using sock_t = int;
const sock_t BAD = -1;
using pollfd_t = pollfd;

inline void clear_error() { errno = 0; }
inline std::string error_text() { return errno ? std::string(strerror(errno)) : ""; }
inline bool would_block() { return errno == EAGAIN || errno == EWOULDBLOCK || errno == EINTR; }
inline void close(sock_t s) { ::close(s); }
inline void set_nonblock(sock_t s) { fcntl(s, F_SETFL, fcntl(s, F_GETFL, 0) | O_NONBLOCK); }
inline sock_t tcp_socket() { return socket(AF_INET, SOCK_STREAM | SOCK_CLOEXEC, 0); }
inline void set_exclusive(sock_t s) {
    int one = 1;
    setsockopt(s, SOL_SOCKET, SO_REUSEADDR, &one, sizeof one);
}
inline void set_int(sock_t s, int level, int opt, int v) { setsockopt(s, level, opt, &v, sizeof v); }
inline sock_t accept_nb(sock_t l, sockaddr_in* a) {
    socklen_t al = sizeof *a;
    return accept4(l, (sockaddr*)a, &al, SOCK_CLOEXEC | SOCK_NONBLOCK);
}
inline long send_nb(sock_t s, const char* p, size_t n) {
    return ::send(s, p, n, MSG_NOSIGNAL | MSG_DONTWAIT);
}
inline long recv_nb(sock_t s, char* p, size_t n) { return ::recv(s, p, n, MSG_DONTWAIT); }
inline int poll(pollfd_t* p, size_t n, int ms) { return ::poll(p, n, ms); }
inline bool poll_failed(int r) { return r < 0 && errno != EINTR; }

inline bool make_wake(sock_t w[2]) { return pipe2(w, O_CLOEXEC | O_NONBLOCK) == 0; }
inline void wake_send(sock_t s) {
    char b = 1;
    ssize_t r = ::write(s, &b, 1);
    (void)r;  // pipe full = a wake is already pending
}
inline void wake_drain(sock_t s) {
    char drain[256];
    while (::read(s, drain, sizeof drain) > 0) {}
}
#endif
}  // namespace net

constexpr int PORT_VERSION = 1;

// Message types: [length u32 BE][type u8][payload]
constexpr uint8_t T_RX_AUDIO = 0x01;
constexpr uint8_t T_TX_AUDIO = 0x02;
constexpr uint8_t T_DATA_TX = 0x03;
constexpr uint8_t T_DATA_RX = 0x04;
constexpr uint8_t T_MSG = 0x05;

// RX_AUDIO flags
constexpr uint8_t RX_TX_BLANKING = 0x01;
constexpr uint8_t RX_CHANNEL_BUSY = 0x02;
constexpr uint8_t RX_GAP = 0x04;

constexpr size_t RX_HEADER = 12;                       // flags, 3 zero, sample_index u64
constexpr size_t MAX_IN_MESSAGE = 512u << 20;          // sanity bound on a client message
constexpr size_t MAX_MSG_BACKLOG = 8u << 20;           // messages queued for one client
constexpr double AUDIO_BACKLOG_S = 1.0;                // RX audio queued for one client
constexpr int SOCKET_SNDBUF = 256 * 1024;

// ---- framing ----------------------------------------------------------------

using Buf = std::shared_ptr<const std::string>;

inline void put_u32le(std::string& s, uint32_t v) {
    for (int i = 0; i < 4; ++i) s.push_back((char)((v >> (8 * i)) & 0xff));
}
inline void put_u64le(std::string& s, uint64_t v) {
    for (int i = 0; i < 8; ++i) s.push_back((char)((v >> (8 * i)) & 0xff));
}
inline uint32_t get_u32le(const uint8_t* p) {
    return (uint32_t)p[0] | ((uint32_t)p[1] << 8) | ((uint32_t)p[2] << 16) | ((uint32_t)p[3] << 24);
}

// Starts a message: length (filled in by finish_frame) and type.
inline std::string begin_frame(uint8_t type, size_t payload_hint = 0) {
    std::string s;
    s.reserve(5 + payload_hint);
    s.append(4, '\0');
    s.push_back((char)type);
    return s;
}
inline Buf finish_frame(std::string&& s) {
    uint32_t len = (uint32_t)(s.size() - 4);
    s[0] = (char)(len >> 24);
    s[1] = (char)(len >> 16);
    s[2] = (char)(len >> 8);
    s[3] = (char)len;
    return std::make_shared<const std::string>(std::move(s));
}

inline Buf msg_frame(cJSON* obj) {
    char* txt = cJSON_PrintUnformatted(obj);
    std::string s = begin_frame(T_MSG, txt ? strlen(txt) : 0);
    if (txt) {
        s.append(txt);
        cJSON_free(txt);
    }
    return finish_frame(std::move(s));
}

// A message received from a client.
struct InMsg {
    uint64_t conn;
    uint8_t type;
    std::string payload;
};

// ---- the port -----------------------------------------------------------------

class AudioPort {
public:
    AudioPort(const Options& opts, int sample_rate)
        : opts_(opts), sample_rate_(sample_rate),
          audio_backlog_bytes_((size_t)(AUDIO_BACKLOG_S * sample_rate * sizeof(float))) {}

    ~AudioPort() { stop(); }

    bool start() {
        net::clear_error();
        if (opts_.port > 65535) return fail("port out of range");
        listen_fd_ = net::tcp_socket();
        if (listen_fd_ == net::BAD) return fail("socket");
        net::set_exclusive(listen_fd_);
        sockaddr_in a{};
        a.sin_family = AF_INET;
        a.sin_port = htons((uint16_t)opts_.port);
        if (inet_pton(AF_INET, opts_.bind.c_str(), &a.sin_addr) != 1) return fail("bad bind address");
        if (bind(listen_fd_, (sockaddr*)&a, sizeof a) < 0) return fail("bind");
        if (listen(listen_fd_, 8) < 0) return fail("listen");
        net::set_nonblock(listen_fd_);
        if (!net::make_wake(wake_)) return fail("wake socket");
        running_ = true;
        thread_ = std::thread(&AudioPort::io_loop, this);
        ui_log("Audio port listening on " + opts_.bind + ":" + std::to_string(opts_.port));
        return true;
    }

    void stop() {
        if (running_.exchange(false)) {
            wake();
            if (thread_.joinable()) thread_.join();
        }
        std::lock_guard<std::mutex> lk(mu_);
        for (auto& kv : conns_) net::close(kv.second.fd);
        conns_.clear();
        for (net::sock_t* fd : {&listen_fd_, &wake_[0], &wake_[1]}) {
            if (*fd != net::BAD) net::close(*fd);
            *fd = net::BAD;
        }
    }

    // RX thread: one chunk of captured audio.
    void push_rx_audio(const float* samples, int n, uint8_t flags) {
        uint64_t index = sample_index_.fetch_add((uint64_t)n);
        size_t bytes = (size_t)n * sizeof(float);
        std::string s = begin_frame(T_RX_AUDIO, RX_HEADER + bytes);
        s.push_back((char)flags);
        s.append(3, '\0');
        put_u64le(s, index);
        s.append((const char*)samples, bytes);  // float32, host order (LE on x86/ARM)
        Buf frame = finish_frame(std::move(s));
        const size_t flag_pos = 5;  // after length and type

        bool any = false;
        {
            std::lock_guard<std::mutex> lk(mu_);
            for (auto& kv : conns_) {
                Conn& c = kv.second;
                if (!c.rx_audio || c.dead) continue;
                if (c.audio_bytes + frame->size() > audio_backlog_bytes_) {
                    c.audio.clear();  // fell behind: skip ahead to now
                    c.audio_bytes = 0;
                    c.gap = true;
                }
                if (c.gap) {
                    std::string copy = *frame;
                    copy[flag_pos] = (char)(flags | RX_GAP);
                    c.audio.push_back(std::make_shared<const std::string>(std::move(copy)));
                    c.gap = false;
                } else {
                    c.audio.push_back(frame);
                }
                c.audio_bytes += frame->size();
                any = true;
            }
        }
        if (any) wake();
    }

    // Any thread: an event to every connection.
    void broadcast(cJSON* obj) { broadcast(msg_frame(obj)); }
    void broadcast(Buf b) {
        {
            std::lock_guard<std::mutex> lk(mu_);
            for (auto& kv : conns_) queue_msg(kv.second, b);
        }
        wake();
    }

    // Any thread: a message to one connection.
    void send_to(uint64_t conn, Buf b) {
        {
            std::lock_guard<std::mutex> lk(mu_);
            auto it = conns_.find(conn);
            if (it == conns_.end()) return;
            queue_msg(it->second, b);
        }
        wake();
    }
    void send_to(uint64_t conn, cJSON* obj) { send_to(conn, msg_frame(obj)); }

    uint64_t sample_index() const { return sample_index_.load(); }
    int sample_rate() const { return sample_rate_; }

    // Handles a message from a client, on the port's thread, with no lock
    // held. Set by whoever wires the port into modem73 (audio-port/start.hh).
    std::function<void(AudioPort&, InMsg&)> on_message;

    // Per-connection RX audio on/off ("subscribe").
    void set_rx_audio(uint64_t conn, bool on) {
        std::lock_guard<std::mutex> lk(mu_);
        auto it = conns_.find(conn);
        if (it == conns_.end()) return;
        Conn& c = it->second;
        if (on && !c.rx_audio) c.gap = true;  // the stream restarts somewhere new
        if (!on) {
            c.audio.clear();
            c.audio_bytes = 0;
        }
        c.rx_audio = on;
    }

private:
    struct Conn {
        net::sock_t fd = net::BAD;
        std::string peer;
        std::deque<Buf> msgs, audio;
        size_t msg_bytes = 0, audio_bytes = 0;
        Buf cur;          // item being written
        size_t cur_off = 0;
        bool cur_is_msg = false;
        std::string in;   // bytes read, not yet a whole message
        bool rx_audio = true;
        bool gap = false;
        bool dead = false;
        bool pending() const { return cur || !msgs.empty() || !audio.empty(); }
    };

    bool fail(const char* what) {
        std::string err = net::error_text();
        ui_log(std::string("(!) Audio port: ") + what + " failed on " + opts_.bind + ":" +
               std::to_string(opts_.port) + (err.empty() ? "" : " (" + err + ")"));
        for (net::sock_t* fd : {&listen_fd_, &wake_[0], &wake_[1]}) {
            if (*fd != net::BAD) net::close(*fd);
            *fd = net::BAD;
        }
        return false;
    }

    void wake() {
        if (wake_[1] != net::BAD) net::wake_send(wake_[1]);
    }

    // mu_ held
    void queue_msg(Conn& c, const Buf& b) {
        if (c.dead) return;
        c.msgs.push_back(b);
        c.msg_bytes += b->size();
        if (c.msg_bytes > MAX_MSG_BACKLOG) {
            c.dead = true;  // never drop a message; a client this far behind is broken
            ui_log("(!) Audio port: " + c.peer + " is not reading, disconnecting");
        }
    }

    void accept_all() {
        while (true) {
            sockaddr_in a{};
            net::sock_t fd = net::accept_nb(listen_fd_, &a);
            if (fd == net::BAD) return;
            net::set_int(fd, IPPROTO_TCP, TCP_NODELAY, 1);
            // Keep the kernel's share of a slow client's backlog small, so
            // falling behind shows up here (skip ahead) instead of as latency.
            net::set_int(fd, SOL_SOCKET, SO_SNDBUF, SOCKET_SNDBUF);
            char ip[INET_ADDRSTRLEN] = "?";
            inet_ntop(AF_INET, &a.sin_addr, ip, sizeof ip);
            std::lock_guard<std::mutex> lk(mu_);
            Conn& c = conns_[next_id_++];
            c.fd = fd;
            c.peer = std::string(ip) + ":" + std::to_string(ntohs(a.sin_port));
            ui_log("Audio port: client " + c.peer + " connected");
        }
    }

    // mu_ held. Writes as much as the socket takes; messages go before audio.
    void flush(Conn& c) {
        while (!c.dead) {
            if (!c.cur) {
                if (!c.msgs.empty()) {
                    c.cur = std::move(c.msgs.front());
                    c.msgs.pop_front();
                    c.cur_is_msg = true;
                } else if (!c.audio.empty()) {
                    c.cur = std::move(c.audio.front());
                    c.audio.pop_front();
                    c.cur_is_msg = false;
                } else {
                    return;
                }
                c.cur_off = 0;
            }
            long n = net::send_nb(c.fd, c.cur->data() + c.cur_off, c.cur->size() - c.cur_off);
            if (n < 0) {
                if (net::would_block()) return;
                c.dead = true;
                return;
            }
            c.cur_off += (size_t)n;
            if (c.cur_off == c.cur->size()) {
                (c.cur_is_msg ? c.msg_bytes : c.audio_bytes) -= c.cur->size();
                c.cur.reset();
            }
        }
    }

    // mu_ held. Reads what's there; whole messages go to `out`.
    void read_from(uint64_t id, Conn& c, std::vector<InMsg>& out) {
        char buf[65536];
        while (!c.dead) {
            long n = net::recv_nb(c.fd, buf, sizeof buf);
            if (n == 0) {
                c.dead = true;
                break;
            }
            if (n < 0) {
                if (!net::would_block()) c.dead = true;
                break;
            }
            c.in.append(buf, (size_t)n);
        }
        size_t pos = 0;
        while (c.in.size() - pos >= 5) {
            const uint8_t* p = (const uint8_t*)c.in.data() + pos;
            uint32_t len = ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) | ((uint32_t)p[2] << 8) | p[3];
            if (len < 1 || len > MAX_IN_MESSAGE) {
                ui_log("(!) Audio port: " + c.peer + " sent a bad length, disconnecting");
                c.dead = true;
                break;
            }
            if (c.in.size() - pos - 4 < len) break;
            out.push_back(InMsg{id, p[4], c.in.substr(pos + 5, len - 1)});
            pos += 4 + len;
        }
        if (pos) c.in.erase(0, pos);
    }

    void io_loop() {
        std::vector<net::pollfd_t> pfds;
        std::vector<uint64_t> ids;
        std::vector<InMsg> inbox;
        while (running_) {
            pfds.clear();
            ids.clear();
            pfds.push_back({wake_[0], POLLIN, 0});
            pfds.push_back({listen_fd_, POLLIN, 0});
            {
                std::lock_guard<std::mutex> lk(mu_);
                for (auto& kv : conns_) {
                    short ev = POLLIN;
                    if (kv.second.pending()) ev |= POLLOUT;
                    pfds.push_back({kv.second.fd, ev, 0});
                    ids.push_back(kv.first);
                }
            }
            if (net::poll_failed(net::poll(pfds.data(), pfds.size(), 500))) break;
            if (!running_) break;
            if (pfds[0].revents & POLLIN) net::wake_drain(wake_[0]);
            if (pfds[1].revents & POLLIN) accept_all();

            inbox.clear();
            {
                std::lock_guard<std::mutex> lk(mu_);
                for (size_t i = 0; i < ids.size(); ++i) {
                    auto it = conns_.find(ids[i]);
                    if (it == conns_.end()) continue;
                    short re = pfds[i + 2].revents;
                    if (re & (POLLIN | POLLHUP | POLLERR)) read_from(ids[i], it->second, inbox);
                }
                for (auto& kv : conns_) flush(kv.second);  // also catches newly queued items
                for (auto it = conns_.begin(); it != conns_.end();) {
                    if (it->second.dead) {
                        ui_log("Audio port: client " + it->second.peer + " disconnected");
                        net::close(it->second.fd);
                        it = conns_.erase(it);
                    } else {
                        ++it;
                    }
                }
            }
            for (auto& m : inbox)
                if (on_message) on_message(*this, m);
        }
    }

    Options opts_;
    int sample_rate_;
    size_t audio_backlog_bytes_;
    net::sock_t listen_fd_ = net::BAD;
    net::sock_t wake_[2] = {net::BAD, net::BAD};
    std::atomic<bool> running_{false};
    std::thread thread_;
    std::mutex mu_;
    std::map<uint64_t, Conn> conns_;
    uint64_t next_id_ = 1;
    std::atomic<uint64_t> sample_index_{0};
};

}  // namespace audio_port
