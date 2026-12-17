// Platform-neutral interfaces and key/button validation shared by the native helper backends.
#pragma once

#include <cstdint>
#include <memory>
#include <string>
#include <vector>

#include "json.hpp"

namespace cnl {

struct MonitorInfo {
    int index = 0;
    int left = 0;
    int top = 0;
    int width = 0;
    int height = 0;
    double scale = 1.0;
    bool primary = false;
};

struct WindowInfo {
    bool valid = false;
    std::uint64_t id = 0;
    std::string title;
    std::string app;
    int x = 0;
    int y = 0;
    int width = 0;
    int height = 0;
};

struct GrabResult {
    int width = 0;
    int height = 0;
    std::vector<unsigned char> bgra;
};

class Platform {
public:
    virtual ~Platform() = default;

    virtual std::string name() const = 0;
    virtual std::vector<MonitorInfo> monitors() = 0;
    virtual WindowInfo foreground() = 0;
    virtual std::vector<WindowInfo> windows() = 0;
    virtual bool grab(int monitor_index, GrabResult& out, std::string& err) = 0;
    virtual bool pointer(int& x, int& y, std::string& err) {
        (void)x;
        (void)y;
        err = "pointer position is not provided by the " + name() + " backend";
        return false;
    }
    virtual bool move(int x, int y, std::string& err) = 0;
    virtual bool click(int x, int y, const std::string& button, int clicks, std::string& err) = 0;
    virtual bool hotkey(const std::vector<std::string>& keys, std::string& err) = 0;
    virtual bool type_text(const std::string& text, std::string& err) = 0;
    virtual bool clipboard_set(const std::string& text, std::string& err) = 0;
    virtual bool clipboard_get(std::string& out, std::string& err) = 0;
    virtual bool focus(const std::string& query, WindowInfo& out, std::string& err) = 0;

    // Windows UIA tree as raw nodes; Linux AT-SPI is read from the Python orchestrator.
    virtual bool accessibility_tree(Json& out, std::string& err) {
        (void)out;
        err = "accessibility tree is not provided by the " + name() + " backend";
        return false;
    }

    // Non-blocking event pump (X11 selection serving) and the fd to poll with stdin.
    virtual void pump() {}
    virtual int poll_fd() const { return -1; }
};

std::unique_ptr<Platform> make_platform(std::string& err);

inline std::string lower_ascii(std::string value) {
    for (char& c : value) {
        if (c >= 'A' && c <= 'Z') c = static_cast<char>(c - 'A' + 'a');
    }
    return value;
}

inline std::string normalize_key_name(const std::string& raw) {
    std::string key = lower_ascii(raw);
    if (key == "control" || key == "ctl") return "ctrl";
    if (key == "return") return "enter";
    if (key == "escape") return "esc";
    if (key == "del") return "delete";
    if (key == "cmd" || key == "command" || key == "meta" || key == "win" || key == "windows" || key == "super")
        return "super";
    if (key == "option") return "alt";
    if (key == "pgup" || key == "page_up") return "pageup";
    if (key == "pgdn" || key == "page_down") return "pagedown";
    if (key == "arrowup") return "up";
    if (key == "arrowdown") return "down";
    if (key == "arrowleft") return "left";
    if (key == "arrowright") return "right";
    if (key == "spacebar") return "space";
    return key;
}

inline bool is_named_key(const std::string& key) {
    static const std::vector<std::string> names = {
        "ctrl", "shift", "alt", "super", "enter", "esc", "tab", "space", "backspace", "delete",
        "insert", "home", "end", "pageup", "pagedown", "up", "down", "left", "right",
        "capslock", "numlock", "printscreen", "pause", "menu",
        "f1", "f2", "f3", "f4", "f5", "f6", "f7", "f8", "f9", "f10", "f11", "f12",
    };
    for (const auto& name : names) {
        if (key == name) return true;
    }
    return key.size() == 1;
}

inline bool valid_keys(const Json& keys, std::string& err) {
    if (!keys.is_array() || keys.items().empty() || keys.items().size() > 4) {
        err = "keys must be an array of 1 to 4 key names";
        return false;
    }
    for (const auto& item : keys.items()) {
        if (!item.is_string()) {
            err = "each key must be a string";
            return false;
        }
        std::string key = normalize_key_name(item.as_string());
        if (key.empty() || !is_named_key(key)) {
            err = "unsupported key name: " + item.as_string();
            return false;
        }
    }
    return true;
}

}  // namespace cnl
