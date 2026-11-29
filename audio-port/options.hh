#pragma once
// modem73-audio-port: the audio port's settings - command line, settings
// file and TUI (CONFIG > NETWORK > AUDIO PORT). Standalone, so modem73's
// UI files can include it without the rest of the harness.
//
// Settings file keys: audio_port_enabled, audio_port, audio_bind_address.
// The command line wins over the file, as for modem73's own settings.
// Changes take effect when modem73 (re)starts.

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>

namespace audio_port {

struct Options {
    bool enabled = true;
    int port = 8074;
    std::string bind = "127.0.0.1";
    // set on the command line: the settings file doesn't override these
    bool cli_enabled = false, cli_port = false, cli_bind = false;
};
inline Options g_opts;

inline bool valid_port(int p) { return p >= 1 && p <= 65535; }

// From modem73's argument loop; true if the argument was ours.
inline bool take_arg(const std::string& arg, int& i, int argc, char** argv) {
    if (arg == "--audio-port" && i + 1 < argc) {
        int p = std::atoi(argv[++i]);
        g_opts.enabled = p > 0;
        if (p > 0) {
            g_opts.port = p;
            g_opts.cli_port = true;
        }
        g_opts.cli_enabled = true;
        return true;
    }
    if (arg == "--audio-bind" && i + 1 < argc) {
        g_opts.bind = argv[++i];
        g_opts.cli_bind = true;
        return true;
    }
    return false;
}

inline const char* help_text() {
    return "\nAudio port (modem73-audio-port):\n"
           "      --audio-port PORT   Audio port (default: 8074, 0 to disable)\n"
           "      --audio-bind ADDR   Audio port bind address (default: 127.0.0.1)\n";
}

// From a settings-file parser: true if the key was ours.
inline bool take_setting(const char* key, const char* value) {
    if (!strcmp(key, "audio_port_enabled")) {
        if (!g_opts.cli_enabled) g_opts.enabled = std::atoi(value) != 0;
        return true;
    }
    if (!strcmp(key, "audio_port")) {
        int p = std::atoi(value);
        if (!g_opts.cli_port && valid_port(p)) g_opts.port = p;
        return true;
    }
    if (!strcmp(key, "audio_bind_address")) {
        if (!g_opts.cli_bind && *value) g_opts.bind = value;
        return true;
    }
    return false;
}

// Lines for the settings file.
inline std::string settings_text() {
    char b[160];
    snprintf(b, sizeof b, "audio_port_enabled=%d\naudio_port=%d\naudio_bind_address=%s\n",
             g_opts.enabled ? 1 : 0, g_opts.port, g_opts.bind.c_str());
    return b;
}

}  // namespace audio_port
