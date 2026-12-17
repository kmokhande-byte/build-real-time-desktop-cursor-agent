// Fallback backend for platforms without an X11 or Win32 implementation.
#if !defined(_WIN32) && !defined(__linux__)

#include "native.hpp"

namespace cnl {

class StubPlatform : public Platform {
public:
    std::string name() const override { return "unsupported"; }
    std::vector<MonitorInfo> monitors() override { return {}; }
    WindowInfo foreground() override { return {}; }
    std::vector<WindowInfo> windows() override { return {}; }
    bool grab(int, GrabResult&, std::string& err) override { err = "capture unsupported on this platform"; return false; }
    bool move(int, int, std::string& err) override { err = "input unsupported on this platform"; return false; }
    bool click(int, int, const std::string&, int, std::string& err) override {
        err = "input unsupported on this platform";
        return false;
    }
    bool hotkey(const std::vector<std::string>&, std::string& err) override {
        err = "input unsupported on this platform";
        return false;
    }
    bool type_text(const std::string&, std::string& err) override {
        err = "input unsupported on this platform";
        return false;
    }
    bool clipboard_set(const std::string&, std::string& err) override {
        err = "clipboard unsupported on this platform";
        return false;
    }
    bool clipboard_get(std::string&, std::string& err) override {
        err = "clipboard unsupported on this platform";
        return false;
    }
    bool focus(const std::string&, WindowInfo&, std::string& err) override {
        err = "window focus unsupported on this platform";
        return false;
    }
};

std::unique_ptr<Platform> make_platform(std::string& err) {
    err = "no native backend for this platform";
    (void)err;
    return std::make_unique<StubPlatform>();
}

}  // namespace cnl

#endif
