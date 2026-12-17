// Linux/X11 backend: XShm capture, XTest/uinput input, X11 clipboard and EWMH window focus.
#if !defined(_WIN32) && defined(__linux__)

#include <X11/Xatom.h>
#include <X11/Xlib.h>
#include <X11/Xutil.h>
#include <X11/extensions/XShm.h>
#include <X11/keysym.h>

#include <fcntl.h>
#include <linux/input.h>
#include <linux/uinput.h>
#include <poll.h>
#include <sys/ioctl.h>
#include <sys/ipc.h>
#include <sys/shm.h>
#include <unistd.h>

#include <algorithm>
#include <cerrno>
#include <chrono>
#include <cstdlib>
#include <cstring>
#include <dlfcn.h>
#include <optional>
#include <thread>

#include "native.hpp"

namespace cnl {
namespace {

int ignore_x_error(Display*, XErrorEvent*) { return 0; }

using FakeMotionFn = int (*)(Display*, int, int, int, unsigned long);
using FakeButtonFn = int (*)(Display*, unsigned int, Bool, unsigned long);
using FakeKeyFn = int (*)(Display*, unsigned int, Bool, unsigned long);

// Linux evdev key codes for named keys (from <linux/input-event-codes.h>).
std::optional<unsigned short> linux_key_for(const std::string& key) {
    static const struct {
        const char* name;
        unsigned short code;
    } table[] = {
        {"ctrl", KEY_LEFTCTRL}, {"shift", KEY_LEFTSHIFT}, {"alt", KEY_LEFTALT}, {"super", KEY_LEFTMETA},
        {"enter", KEY_ENTER}, {"esc", KEY_ESC}, {"tab", KEY_TAB}, {"space", KEY_SPACE},
        {"backspace", KEY_BACKSPACE}, {"delete", KEY_DELETE}, {"insert", KEY_INSERT},
        {"home", KEY_HOME}, {"end", KEY_END}, {"pageup", KEY_PAGEUP}, {"pagedown", KEY_PAGEDOWN},
        {"up", KEY_UP}, {"down", KEY_DOWN}, {"left", KEY_LEFT}, {"right", KEY_RIGHT},
        {"capslock", KEY_CAPSLOCK}, {"numlock", KEY_NUMLOCK}, {"printscreen", KEY_SYSRQ},
        {"pause", KEY_PAUSE}, {"menu", KEY_COMPOSE},
        {"f1", KEY_F1}, {"f2", KEY_F2}, {"f3", KEY_F3}, {"f4", KEY_F4}, {"f5", KEY_F5}, {"f6", KEY_F6},
        {"f7", KEY_F7}, {"f8", KEY_F8}, {"f9", KEY_F9}, {"f10", KEY_F10}, {"f11", KEY_F11}, {"f12", KEY_F12},
    };
    for (const auto& item : table) {
        if (key == item.name) return item.code;
    }
    if (key.size() == 1) {
        char c = key[0];
        if (c >= 'a' && c <= 'z') return static_cast<unsigned short>(KEY_A + (c - 'a'));
        if (c >= '0' && c <= '9') return static_cast<unsigned short>(KEY_1 + (c - '0'));
        static const struct {
            char ch;
            unsigned short code;
        } punctuation[] = {
            {'-', KEY_MINUS}, {'=', KEY_EQUAL}, {'[', KEY_LEFTBRACE}, {']', KEY_RIGHTBRACE},
            {'\\', KEY_BACKSLASH}, {';', KEY_SEMICOLON}, {'\'', KEY_APOSTROPHE}, {',', KEY_COMMA},
            {'.', KEY_DOT}, {'/', KEY_SLASH}, {'`', KEY_GRAVE},
        };
        for (const auto& item : punctuation) {
            if (c == item.ch) return item.code;
        }
    }
    return std::nullopt;
}

// Returns the evdev key and whether shift is required for an ASCII character.
std::optional<std::pair<unsigned short, bool>> linux_key_for_char(char c) {
    if (c >= 'a' && c <= 'z') return std::make_pair(static_cast<unsigned short>(KEY_A + (c - 'a')), false);
    if (c >= 'A' && c <= 'Z') return std::make_pair(static_cast<unsigned short>(KEY_A + (c - 'A')), true);
    if (c >= '0' && c <= '9') return std::make_pair(static_cast<unsigned short>(KEY_1 + (c - '0')), false);
    static const struct {
        char plain;
        char shifted;
        unsigned short code;
        bool uses_shift;
    } pairs[] = {
        {'1', '!', KEY_1, true}, {'2', '@', KEY_2, true}, {'3', '#', KEY_3, true}, {'4', '$', KEY_4, true},
        {'5', '%', KEY_5, true}, {'6', '^', KEY_6, true}, {'7', '&', KEY_7, true}, {'8', '*', KEY_8, true},
        {'9', '(', KEY_9, true}, {'0', ')', KEY_0, true}, {'-', '_', KEY_MINUS, true}, {'=', '+', KEY_EQUAL, true},
        {'[', '{', KEY_LEFTBRACE, true}, {']', '}', KEY_RIGHTBRACE, true}, {'\\', '|', KEY_BACKSLASH, true},
        {';', ':', KEY_SEMICOLON, true}, {'\'', '"', KEY_APOSTROPHE, true}, {',', '<', KEY_COMMA, true},
        {'.', '>', KEY_DOT, true}, {'/', '?', KEY_SLASH, true}, {'`', '~', KEY_GRAVE, true},
    };
    for (const auto& item : pairs) {
        if (c == item.plain) return std::make_pair(item.code, false);
        if (c == item.shifted) return std::make_pair(item.code, item.uses_shift);
    }
    if (c == ' ') return std::make_pair(static_cast<unsigned short>(KEY_SPACE), false);
    if (c == '\t') return std::make_pair(static_cast<unsigned short>(KEY_TAB), false);
    if (c == '\n') return std::make_pair(static_cast<unsigned short>(KEY_ENTER), false);
    return std::nullopt;
}

class UinputDevice {
public:
    bool open(std::string& err) {
        if (fd_ >= 0) return true;
        fd_ = ::open("/dev/uinput", O_WRONLY | O_NONBLOCK);
        if (fd_ < 0) {
            err = std::string("cannot open /dev/uinput: ") + std::strerror(errno);
            return false;
        }
        ioctl(fd_, UI_SET_EVBIT, EV_KEY);
        ioctl(fd_, UI_SET_EVBIT, EV_REL);
        ioctl(fd_, UI_SET_EVBIT, EV_SYN);
        ioctl(fd_, UI_SET_RELBIT, REL_X);
        ioctl(fd_, UI_SET_RELBIT, REL_Y);
        for (int code : {BTN_LEFT, BTN_RIGHT, BTN_MIDDLE}) ioctl(fd_, UI_SET_KEYBIT, code);
        for (int code = 1; code < KEY_MAX; ++code) ioctl(fd_, UI_SET_KEYBIT, code);
        uinput_setup setup{};
        std::strncpy(setup.name, "cursor-native-virtual-device", UINPUT_MAX_NAME_SIZE - 1);
        setup.id.bustype = BUS_USB;
        setup.id.vendor = 0x1209;
        setup.id.product = 0x0001;
        setup.id.version = 1;
        if (ioctl(fd_, UI_DEV_SETUP, &setup) < 0 || ioctl(fd_, UI_DEV_CREATE) < 0) {
            err = std::string("uinput device setup failed: ") + std::strerror(errno);
            ::close(fd_);
            fd_ = -1;
            return false;
        }
        return true;
    }

    void close() {
        if (fd_ >= 0) {
            ioctl(fd_, UI_DEV_DESTROY);
            ::close(fd_);
            fd_ = -1;
        }
    }

    bool emit(unsigned short type, unsigned short code, int value) {
        input_event ev{};
        ev.type = type;
        ev.code = code;
        ev.value = value;
        ssize_t written = ::write(fd_, &ev, sizeof(ev));
        return written == static_cast<ssize_t>(sizeof(ev));
    }

    bool sync() { return emit(EV_SYN, SYN_REPORT, 0); }

private:
    int fd_ = -1;
};

}  // namespace

class X11Platform : public Platform {
public:
    ~X11Platform() override {
        uinput_.close();
        if (dpy_ != nullptr) {
            if (clip_window_ != 0) XDestroyWindow(dpy_, clip_window_);
            XCloseDisplay(dpy_);
        }
        if (xtst_handle_ != nullptr) dlclose(xtst_handle_);
    }

    bool initialize(std::string& err) {
        XInitThreads();
        XSetErrorHandler(ignore_x_error);
        dpy_ = XOpenDisplay(nullptr);
        if (dpy_ == nullptr) {
            err = "cannot open X11 display (is DISPLAY set and an X server reachable?)";
            return false;
        }
        screen_ = DefaultScreen(dpy_);
        root_ = RootWindow(dpy_, screen_);
        clip_window_ = XCreateSimpleWindow(dpy_, root_, 0, 0, 1, 1, 0, 0, 0);
        a_clipboard_ = XInternAtom(dpy_, "CLIPBOARD", False);
        a_utf8_ = XInternAtom(dpy_, "UTF8_STRING", False);
        a_targets_ = XInternAtom(dpy_, "TARGETS", False);
        a_text_ = XInternAtom(dpy_, "TEXT", False);
        a_selection_prop_ = XInternAtom(dpy_, "_CURSOR_NATIVE_SELECTION", False);
        a_net_active_ = XInternAtom(dpy_, "_NET_ACTIVE_WINDOW", False);
        a_net_client_list_ = XInternAtom(dpy_, "_NET_CLIENT_LIST", False);
        a_net_client_list_stacking_ = XInternAtom(dpy_, "_NET_CLIENT_LIST_STACKING", False);
        a_net_wm_name_ = XInternAtom(dpy_, "_NET_WM_NAME", False);
        a_net_wm_pid_ = XInternAtom(dpy_, "_NET_WM_PID", False);

        const char* input_mode = std::getenv("CURSOR_NATIVE_INPUT");
        prefer_uinput_ = (input_mode != nullptr && std::string(input_mode) == "uinput");

        xtst_handle_ = dlopen("libXtst.so.6", RTLD_NOW | RTLD_LOCAL);
        if (xtst_handle_ != nullptr) {
            fake_motion_ = reinterpret_cast<FakeMotionFn>(dlsym(xtst_handle_, "XTestFakeMotionEvent"));
            fake_button_ = reinterpret_cast<FakeButtonFn>(dlsym(xtst_handle_, "XTestFakeButtonEvent"));
            fake_key_ = reinterpret_cast<FakeKeyFn>(dlsym(xtst_handle_, "XTestFakeKeyEvent"));
            int event_base = 0, error_base = 0, major = 0, minor = 0;
            if (!XTestQueryExtensionFallback(&event_base, &error_base, &major, &minor)) {
                fake_motion_ = nullptr;
                fake_button_ = nullptr;
                fake_key_ = nullptr;
            }
        }
        input_ready_ = false;
        if (prefer_uinput_ || fake_motion_ == nullptr) {
            std::string uinput_err;
            input_ready_ = uinput_.open(uinput_err);
            if (prefer_uinput_ && !input_ready_) {
                // Requested uinput is unavailable; keep going with XTest or XSendEvent.
                prefer_uinput_ = false;
            }
        }
        return true;
    }

    std::string name() const override { return "x11"; }

    std::vector<MonitorInfo> monitors() override {
        MonitorInfo info;
        info.index = 0;
        info.left = 0;
        info.top = 0;
        info.width = DisplayWidth(dpy_, screen_);
        info.height = DisplayHeight(dpy_, screen_);
        info.primary = true;
        int width_mm = DisplayWidthMM(dpy_, screen_);
        if (width_mm > 0 && info.width > 0) {
            double dpi = info.width * 25.4 / static_cast<double>(width_mm);
            double scale = std::round((dpi / 96.0) * 4.0) / 4.0;
            if (scale > 1.0 && scale <= 4.0) info.scale = scale;
        }
        return {info};
    }

    WindowInfo foreground() override { return window_info(active_window()); }

    std::vector<WindowInfo> windows() override {
        std::vector<WindowInfo> out;
        for (Window win : client_windows()) out.push_back(window_info(win));
        return out;
    }

    bool grab(int monitor_index, GrabResult& out, std::string& err) override {
        if (monitor_index != 0) {
            err = "only monitor 0 is available on the X11 backend";
            return false;
        }
        const int w = DisplayWidth(dpy_, screen_);
        const int h = DisplayHeight(dpy_, screen_);
        XImage* image = nullptr;
        XShmSegmentInfo shminfo{};
        bool using_shm = false;
        if (XShmQueryExtension(dpy_)) {
            image = XShmCreateImage(dpy_, DefaultVisual(dpy_, screen_), static_cast<unsigned int>(DefaultDepth(dpy_, screen_)),
                                    ZPixmap, nullptr, &shminfo, static_cast<unsigned int>(w), static_cast<unsigned int>(h));
            if (image != nullptr) {
                shminfo.shmid = shmget(IPC_PRIVATE, static_cast<size_t>(image->bytes_per_line) * image->height, IPC_CREAT | 0600);
                if (shminfo.shmid >= 0) {
                    void* addr = shmat(shminfo.shmid, nullptr, 0);
                    if (addr != reinterpret_cast<void*>(-1)) {
                        shminfo.shmaddr = image->data = static_cast<char*>(addr);
                        shminfo.readOnly = False;
                        if (XShmAttach(dpy_, &shminfo) && XSync(dpy_, False) == 0) {
                            using_shm = true;
                        } else {
                            shmdt(shminfo.shmaddr);
                        }
                    }
                    if (!using_shm) shmctl(shminfo.shmid, IPC_RMID, nullptr);
                }
                if (!using_shm) {
                    XDestroyImage(image);
                    image = nullptr;
                }
            }
        }
        if (!using_shm) {
            image = XGetImage(dpy_, root_, 0, 0, static_cast<unsigned int>(w), static_cast<unsigned int>(h), AllPlanes, ZPixmap);
            if (image == nullptr) {
                err = "XGetImage failed";
                return false;
            }
        }
        convert_image(image, out);
        if (using_shm) {
            XShmDetach(dpy_, &shminfo);
            XDestroyImage(image);
            shmdt(shminfo.shmaddr);
            shmctl(shminfo.shmid, IPC_RMID, nullptr);
        } else {
            XDestroyImage(image);
        }
        return true;
    }

    bool pointer(int& x, int& y, std::string& err) override {
        Window root_ret = 0, child_ret = 0;
        int win_x = 0, win_y = 0;
        unsigned int mask = 0;
        if (!XQueryPointer(dpy_, root_, &root_ret, &child_ret, &x, &y, &win_x, &win_y, &mask)) {
            err = "XQueryPointer failed";
            return false;
        }
        return true;
    }

    bool move(int x, int y, std::string& err) override {
        if (uinput_ready()) return uinput_move(x, y, err);
        if (fake_motion_ != nullptr) {
            fake_motion_(dpy_, -1, x, y, CurrentTime);
            XSync(dpy_, False);
            return true;
        }
        XWarpPointer(dpy_, None, root_, 0, 0, 0, 0, x, y);
        XSync(dpy_, False);
        return true;
    }

    bool click(int x, int y, const std::string& button, int clicks, std::string& err) override {
        unsigned int number = 0;
        if (button == "left") number = Button1;
        else if (button == "middle") number = Button2;
        else if (button == "right") number = Button3;
        else {
            err = "button must be left, middle, or right";
            return false;
        }
        if (clicks < 1 || clicks > 2) {
            err = "clicks must be 1 or 2";
            return false;
        }
        if (!move(x, y, err)) return false;
        if (uinput_ready()) {
            unsigned short code = number == Button1 ? BTN_LEFT : (number == Button2 ? BTN_MIDDLE : BTN_RIGHT);
            for (int i = 0; i < clicks; ++i) {
                uinput_.emit(EV_KEY, code, 1);
                uinput_.sync();
                uinput_.emit(EV_KEY, code, 0);
                uinput_.sync();
            }
            return true;
        }
        if (fake_button_ != nullptr) {
            for (int i = 0; i < clicks; ++i) {
                fake_button_(dpy_, number, True, CurrentTime);
                fake_button_(dpy_, number, False, CurrentTime);
            }
            XSync(dpy_, False);
            return true;
        }
        return send_button_events(number, clicks, err);
    }

    bool hotkey(const std::vector<std::string>& keys, std::string& err) override {
        if (uinput_ready()) {
            std::vector<unsigned short> codes;
            for (const auto& key : keys) {
                auto code = linux_key_for(key);
                if (!code) {
                    err = "unsupported key name: " + key;
                    return false;
                }
                codes.push_back(*code);
            }
            for (unsigned short code : codes) uinput_.emit(EV_KEY, code, 1);
            uinput_.sync();
            for (auto it = codes.rbegin(); it != codes.rend(); ++it) uinput_.emit(EV_KEY, *it, 0);
            uinput_.sync();
            return true;
        }
        std::vector<KeyCode> codes;
        for (const auto& key : keys) {
            KeyCode code = 0;
            if (!keycode_for(key, code)) {
                err = "unsupported key name: " + key;
                return false;
            }
            codes.push_back(code);
        }
        if (fake_key_ != nullptr) {
            for (KeyCode code : codes) fake_key_(dpy_, code, True, CurrentTime);
            XSync(dpy_, False);
            for (auto it = codes.rbegin(); it != codes.rend(); ++it) fake_key_(dpy_, *it, False, CurrentTime);
            XSync(dpy_, False);
            return true;
        }
        for (KeyCode code : codes) send_key_event(code, True);
        for (auto it = codes.rbegin(); it != codes.rend(); ++it) send_key_event(*it, False);
        XSync(dpy_, False);
        return true;
    }

    bool type_text(const std::string& text, std::string& err) override {
        for (unsigned char ch : text) {
            if (ch >= 0x80) {
                err = "type_text supports ASCII only; use clipboard_paste for unicode text";
                return false;
            }
            auto mapped = linux_key_for_char(static_cast<char>(ch));
            if (!mapped) {
                err = std::string("unsupported character: ") + static_cast<char>(ch);
                return false;
            }
            if (uinput_ready()) {
                if (mapped->second) uinput_.emit(EV_KEY, KEY_LEFTSHIFT, 1);
                uinput_.emit(EV_KEY, mapped->first, 1);
                uinput_.sync();
                uinput_.emit(EV_KEY, mapped->first, 0);
                if (mapped->second) uinput_.emit(EV_KEY, KEY_LEFTSHIFT, 0);
                uinput_.sync();
                continue;
            }
            KeyCode code = 0;
            if (!keycode_for_char(static_cast<char>(ch), code, mapped->second)) {
                err = std::string("unsupported character: ") + static_cast<char>(ch);
                return false;
            }
            if (mapped->second) send_key_event(shift_keycode(), True);
            if (fake_key_ != nullptr) {
                fake_key_(dpy_, code, True, CurrentTime);
                fake_key_(dpy_, code, False, CurrentTime);
            } else {
                send_key_event(code, True);
                send_key_event(code, False);
            }
            if (mapped->second) {
                if (fake_key_ != nullptr) fake_key_(dpy_, shift_keycode(), False, CurrentTime);
                else send_key_event(shift_keycode(), False);
            }
            XSync(dpy_, False);
        }
        return true;
    }

    bool clipboard_set(const std::string& text, std::string& err) override {
        clip_text_ = text;
        XSetSelectionOwner(dpy_, a_clipboard_, clip_window_, CurrentTime);
        XSync(dpy_, False);
        if (XGetSelectionOwner(dpy_, a_clipboard_) != clip_window_) {
            err = "could not claim the CLIPBOARD selection";
            return false;
        }
        return true;
    }

    bool clipboard_get(std::string& out, std::string& err) override {
        out.clear();
        XDeleteProperty(dpy_, clip_window_, a_selection_prop_);
        XConvertSelection(dpy_, a_clipboard_, a_utf8_, a_selection_prop_, clip_window_, CurrentTime);
        XFlush(dpy_);
        const auto deadline = std::chrono::steady_clock::now() + std::chrono::milliseconds(750);
        while (std::chrono::steady_clock::now() < deadline) {
            while (XPending(dpy_) > 0) {
                XEvent event{};
                XNextEvent(dpy_, &event);
                if (event.type == SelectionNotify && event.xselection.requestor == clip_window_ &&
                    event.xselection.selection == a_clipboard_) {
                    if (event.xselection.property == None) {
                        out.clear();
                        return true;
                    }
                    return read_selection_property(out, err);
                }
                handle_event(event);
            }
            pollfd pfd{};
            pfd.fd = ConnectionNumber(dpy_);
            pfd.events = POLLIN;
            if (poll(&pfd, 1, 10) < 0 && errno != EINTR) break;
        }
        err = "clipboard read timed out";
        return false;
    }

    bool focus(const std::string& query, WindowInfo& out, std::string& err) override {
        const std::string needle = lower_ascii(query);
        if (needle.empty()) {
            err = "query must not be empty";
            return false;
        }
        std::vector<Window> candidates = client_windows();
        Window best = 0;
        int best_score = 0;
        for (Window win : candidates) {
            WindowInfo info = window_info(win);
            std::string app = lower_ascii(info.app);
            std::string title = lower_ascii(info.title);
            int score = 0;
            if (app == needle) score = 4;
            else if (title == needle) score = 3;
            else if (app.find(needle) != std::string::npos) score = 2;
            else if (title.find(needle) != std::string::npos) score = 1;
            if (score > best_score) {
                best_score = score;
                best = win;
            }
        }
        if (best == 0) {
            err = "no window matches: " + query;
            return false;
        }
        XEvent message{};
        message.xclient.type = ClientMessage;
        message.xclient.display = dpy_;
        message.xclient.window = best;
        message.xclient.message_type = a_net_active_;
        message.xclient.format = 32;
        message.xclient.data.l[0] = 2;
        message.xclient.data.l[1] = CurrentTime;
        message.xclient.data.l[2] = 0;
        XSendEvent(dpy_, root_, False, SubstructureRedirectMask | SubstructureNotifyMask, &message);
        XRaiseWindow(dpy_, best);
        XSetInputFocus(dpy_, best, RevertToParent, CurrentTime);
        XSync(dpy_, False);
        out = window_info(best);
        return true;
    }

    void pump() override {
        while (dpy_ != nullptr && XPending(dpy_) > 0) {
            XEvent event{};
            XNextEvent(dpy_, &event);
            handle_event(event);
        }
    }

    int poll_fd() const override { return dpy_ != nullptr ? ConnectionNumber(dpy_) : -1; }

private:
    Display* dpy_ = nullptr;
    int screen_ = 0;
    Window root_ = 0;
    Window clip_window_ = 0;
    Atom a_clipboard_ = 0;
    Atom a_utf8_ = 0;
    Atom a_targets_ = 0;
    Atom a_text_ = 0;
    Atom a_selection_prop_ = 0;
    Atom a_net_active_ = 0;
    Atom a_net_client_list_ = 0;
    Atom a_net_client_list_stacking_ = 0;
    Atom a_net_wm_name_ = 0;
    Atom a_net_wm_pid_ = 0;
    std::string clip_text_;

    void* xtst_handle_ = nullptr;
    FakeMotionFn fake_motion_ = nullptr;
    FakeButtonFn fake_button_ = nullptr;
    FakeKeyFn fake_key_ = nullptr;
    bool prefer_uinput_ = false;
    UinputDevice uinput_;
    bool input_ready_ = false;

    bool uinput_ready() const { return input_ready_; }

    bool XTestQueryExtensionFallback(int* event_base, int* error_base, int* major, int* minor) {
        // XTestQueryExtension lives in libXtst, not libX11; probe through a local declaration.
        using QueryFn = Bool (*)(Display*, int*, int*, int*, int*);
        static QueryFn query = nullptr;
        if (xtst_handle_ == nullptr) return False;
        query = reinterpret_cast<QueryFn>(dlsym(xtst_handle_, "XTestQueryExtension"));
        return query != nullptr && query(dpy_, event_base, error_base, major, minor);
    }

    bool uinput_move(int x, int y, std::string& err) {
        Window root_ret, child_ret;
        int root_x = 0, root_y = 0, win_x = 0, win_y = 0;
        unsigned int mask = 0;
        XQueryPointer(dpy_, root_, &root_ret, &child_ret, &root_x, &root_y, &win_x, &win_y, &mask);
        const int dx = x - root_x;
        const int dy = y - root_y;
        if (dx != 0) uinput_.emit(EV_REL, REL_X, dx);
        if (dy != 0) uinput_.emit(EV_REL, REL_Y, dy);
        if (dx != 0 || dy != 0) uinput_.sync();
        (void)err;
        return true;
    }

    // --- key mapping -----------------------------------------------------------------------

    KeySym keysym_for_char(char ch) const {
        if (ch >= 'a' && ch <= 'z') return static_cast<KeySym>(XK_a + (ch - 'a'));
        if (ch >= 'A' && ch <= 'Z') return static_cast<KeySym>(XK_A + (ch - 'A'));
        if (ch >= '0' && ch <= '9') return static_cast<KeySym>(XK_0 + (ch - '0'));
        switch (ch) {
            case ' ': return XK_space;
            case '-': return XK_minus; case '_': return XK_underscore;
            case '=': return XK_equal; case '+': return XK_plus;
            case '[': return XK_bracketleft; case '{': return XK_braceleft;
            case ']': return XK_bracketright; case '}': return XK_braceright;
            case '\\': return XK_backslash; case '|': return XK_bar;
            case ';': return XK_semicolon; case ':': return XK_colon;
            case '\'': return XK_apostrophe; case '"': return XK_quotedbl;
            case ',': return XK_comma; case '<': return XK_less;
            case '.': return XK_period; case '>': return XK_greater;
            case '/': return XK_slash; case '?': return XK_question;
            case '`': return XK_grave; case '~': return XK_asciitilde;
            case '!': return XK_exclam; case '@': return XK_at;
            case '#': return XK_numbersign; case '$': return XK_dollar;
            case '%': return XK_percent; case '^': return XK_asciicircum;
            case '&': return XK_ampersand; case '*': return XK_asterisk;
            case '(': return XK_parenleft; case ')': return XK_parenright;
            case '\n': return XK_Return; case '\t': return XK_Tab;
            default: return NoSymbol;
        }
    }

    bool keycode_for(const std::string& key, KeyCode& out) const {
        static const struct {
            const char* name;
            KeySym sym;
        } table[] = {
            {"ctrl", XK_Control_L}, {"shift", XK_Shift_L}, {"alt", XK_Alt_L}, {"super", XK_Super_L},
            {"enter", XK_Return}, {"esc", XK_Escape}, {"tab", XK_Tab}, {"space", XK_space},
            {"backspace", XK_BackSpace}, {"delete", XK_Delete}, {"insert", XK_Insert},
            {"home", XK_Home}, {"end", XK_End}, {"pageup", XK_Page_Up}, {"pagedown", XK_Page_Down},
            {"up", XK_Up}, {"down", XK_Down}, {"left", XK_Left}, {"right", XK_Right},
            {"capslock", XK_Caps_Lock}, {"numlock", XK_Num_Lock}, {"printscreen", XK_Print},
            {"pause", XK_Pause}, {"menu", XK_Menu},
            {"f1", XK_F1}, {"f2", XK_F2}, {"f3", XK_F3}, {"f4", XK_F4}, {"f5", XK_F5}, {"f6", XK_F6},
            {"f7", XK_F7}, {"f8", XK_F8}, {"f9", XK_F9}, {"f10", XK_F10}, {"f11", XK_F11}, {"f12", XK_F12},
        };
        KeySym sym = NoSymbol;
        for (const auto& item : table) {
            if (key == item.name) {
                sym = item.sym;
                break;
            }
        }
        if (sym == NoSymbol && key.size() == 1) sym = keysym_for_char(key[0]);
        if (sym == NoSymbol) return false;
        out = XKeysymToKeycode(dpy_, sym);
        return out != 0;
    }

    KeyCode shift_keycode() const { return XKeysymToKeycode(dpy_, XK_Shift_L); }

    bool keycode_for_char(char ch, KeyCode& code, bool shifted) const {
        KeySym target = keysym_for_char(ch);
        if (target == NoSymbol) return false;
        int keysyms_per_keycode = 0;
        KeySym* mapping = XGetKeyboardMapping(dpy_, 8, 256 - 8, &keysyms_per_keycode);
        bool found = false;
        if (mapping != nullptr) {
            const int per = keysyms_per_keycode > 0 ? keysyms_per_keycode : 1;
            for (int kc = 8; kc < 256 && !found; ++kc) {
                for (int level = 0; level < per && level < 4; ++level) {
                    if (mapping[(kc - 8) * per + level] == target) {
                        if ((level % 2 == 1) == shifted) {
                            code = static_cast<KeyCode>(kc);
                            found = true;
                            break;
                        }
                    }
                }
            }
            XFree(mapping);
        }
        if (!found) code = XKeysymToKeycode(dpy_, target);
        return code != 0;
    }

    // --- window helpers --------------------------------------------------------------------

    Window active_window() const {
        unsigned long value = 0;
        if (read_property_32(root_, a_net_active_, XA_WINDOW, value) && value != 0) {
            return static_cast<Window>(value);
        }
        Window focus = 0;
        int revert = 0;
        XGetInputFocus(dpy_, &focus, &revert);
        if (focus == PointerRoot || focus == None) return 0;
        return focus;
    }

    bool read_property_32(Window win, Atom property, Atom type, unsigned long& out) const {
        Atom actual_type = None;
        int actual_format = 0;
        unsigned long items = 0, bytes_after = 0;
        unsigned char* data = nullptr;
        if (XGetWindowProperty(dpy_, win, property, 0, 1, False, type, &actual_type, &actual_format, &items,
                               &bytes_after, &data) != Success || data == nullptr) {
            return false;
        }
        bool ok = actual_format == 32 && items >= 1;
        if (ok) out = *reinterpret_cast<unsigned long*>(data);
        XFree(data);
        return ok;
    }

    std::vector<unsigned long> read_property_cardinals(Window win, Atom property) const {
        std::vector<unsigned long> values;
        Atom actual_type = None;
        int actual_format = 0;
        unsigned long items = 0, bytes_after = 0;
        unsigned char* data = nullptr;
        if (XGetWindowProperty(dpy_, win, property, 0, 4096, False, AnyPropertyType, &actual_type, &actual_format,
                               &items, &bytes_after, &data) != Success || data == nullptr) {
            return values;
        }
        if (actual_format == 32 && actual_type == XA_WINDOW) {
            const auto* words = reinterpret_cast<unsigned long*>(data);
            values.assign(words, words + items);
        }
        XFree(data);
        return values;
    }

    std::string read_string_property(Window win, Atom property, Atom type) const {
        Atom actual_type = None;
        int actual_format = 0;
        unsigned long items = 0, bytes_after = 0;
        unsigned char* data = nullptr;
        std::string out;
        if (XGetWindowProperty(dpy_, win, property, 0, 1 << 20, False, type, &actual_type, &actual_format, &items,
                               &bytes_after, &data) == Success && data != nullptr) {
            if (actual_format == 8) out.assign(reinterpret_cast<const char*>(data), items);
            XFree(data);
        }
        return out;
    }

    WindowInfo window_info(Window win) const {
        WindowInfo info;
        if (win == 0 || win == root_) return info;
        info.valid = true;
        info.id = static_cast<unsigned long>(win);
        info.title = read_string_property(win, a_net_wm_name_, a_utf8_);
        if (info.title.empty()) {
            char* legacy = nullptr;
            if (XFetchName(dpy_, win, &legacy) != 0 && legacy != nullptr) {
                info.title = legacy;
                XFree(legacy);
            }
        }
        XClassHint hint{};
        if (XGetClassHint(dpy_, win, &hint) != 0) {
            if (hint.res_class != nullptr) info.app = hint.res_class;
            else if (hint.res_name != nullptr) info.app = hint.res_name;
            if (hint.res_name != nullptr) XFree(hint.res_name);
            if (hint.res_class != nullptr) XFree(hint.res_class);
        }
        XWindowAttributes attrs{};
        if (XGetWindowAttributes(dpy_, win, &attrs) != 0) {
            info.width = attrs.width;
            info.height = attrs.height;
            Window child = 0;
            int abs_x = 0, abs_y = 0;
            if (XTranslateCoordinates(dpy_, win, root_, 0, 0, &abs_x, &abs_y, &child)) {
                info.x = abs_x;
                info.y = abs_y;
            }
        }
        return info;
    }

    std::vector<Window> client_windows() const {
        std::vector<Window> out;
        for (unsigned long value : read_property_cardinals(root_, a_net_client_list_stacking_)) out.push_back(value);
        if (out.empty()) {
            for (unsigned long value : read_property_cardinals(root_, a_net_client_list_)) out.push_back(value);
        }
        return out;
    }

    // --- input fallbacks -------------------------------------------------------------------

    bool send_button_events(unsigned int number, int clicks, std::string& err) {
        (void)err;
        Window root_ret = 0, child = 0;
        int root_x = 0, root_y = 0, win_x = 0, win_y = 0;
        unsigned int mask = 0;
        if (!XQueryPointer(dpy_, root_, &root_ret, &child, &root_x, &root_y, &win_x, &win_y, &mask)) return false;
        Window target = child != 0 ? child : root_;
        XWindowAttributes attrs{};
        if (XGetWindowAttributes(dpy_, target, &attrs) == 0) target = root_;
        for (int i = 0; i < clicks; ++i) {
            for (bool press : {true, false}) {
                XEvent event{};
                event.xbutton.type = press ? ButtonPress : ButtonRelease;
                event.xbutton.display = dpy_;
                event.xbutton.window = target;
                event.xbutton.root = root_;
                event.xbutton.subwindow = None;
                event.xbutton.time = CurrentTime;
                event.xbutton.x = win_x;
                event.xbutton.y = win_y;
                event.xbutton.x_root = root_x;
                event.xbutton.y_root = root_y;
                event.xbutton.state = 0;
                event.xbutton.button = number;
                event.xbutton.same_screen = True;
                XSendEvent(dpy_, target, True,
                           press ? ButtonPressMask : ButtonReleaseMask, &event);
            }
        }
        XSync(dpy_, False);
        return true;
    }

    void send_key_event(KeyCode code, bool press) {
        Window focus = 0;
        int revert = 0;
        XGetInputFocus(dpy_, &focus, &revert);
        Window target = (focus == None || focus == PointerRoot) ? root_ : focus;
        XEvent event{};
        event.xkey.type = press ? KeyPress : KeyRelease;
        event.xkey.display = dpy_;
        event.xkey.window = target;
        event.xkey.root = root_;
        event.xkey.subwindow = None;
        event.xkey.time = CurrentTime;
        event.xkey.x = 0;
        event.xkey.y = 0;
        event.xkey.x_root = 0;
        event.xkey.y_root = 0;
        event.xkey.state = 0;
        event.xkey.keycode = code;
        event.xkey.same_screen = True;
        XSendEvent(dpy_, target, True, press ? KeyPressMask : KeyReleaseMask, &event);
    }

    // --- clipboard -------------------------------------------------------------------------

    void handle_event(const XEvent& event) {
        if (event.type == SelectionRequest) {
            const XSelectionRequestEvent& req = event.xselectionrequest;
            Atom property = req.property == None ? req.target : req.property;
            bool served = false;
            if (req.target == a_targets_) {
                Atom targets[] = {a_targets_, a_utf8_, a_text_, XA_STRING};
                XChangeProperty(dpy_, req.requestor, property, XA_ATOM, 32, PropModeReplace,
                                reinterpret_cast<const unsigned char*>(targets), 4);
                served = true;
            } else if (req.target == a_utf8_ || req.target == a_text_ || req.target == XA_STRING) {
                XChangeProperty(dpy_, req.requestor, property, req.target, 8, PropModeReplace,
                                reinterpret_cast<const unsigned char*>(clip_text_.data()),
                                static_cast<int>(clip_text_.size()));
                served = true;
            }
            XEvent notify{};
            notify.xselection.type = SelectionNotify;
            notify.xselection.display = dpy_;
            notify.xselection.requestor = req.requestor;
            notify.xselection.selection = req.selection;
            notify.xselection.target = req.target;
            notify.xselection.property = served ? property : None;
            notify.xselection.time = req.time;
            XSendEvent(dpy_, req.requestor, False, NoEventMask, &notify);
            XFlush(dpy_);
        } else if (event.type == SelectionClear) {
            if (event.xselectionclear.selection == a_clipboard_) clip_text_.clear();
        }
    }

    bool read_selection_property(std::string& out, std::string& err) {
        Atom actual_type = None;
        int actual_format = 0;
        unsigned long items = 0, bytes_after = 0;
        unsigned char* data = nullptr;
        if (XGetWindowProperty(dpy_, clip_window_, a_selection_prop_, 0, 1 << 24, True, AnyPropertyType,
                               &actual_type, &actual_format, &items, &bytes_after, &data) != Success) {
            err = "could not read the selection property";
            return false;
        }
        if (data != nullptr) {
            if (actual_format == 8) out.assign(reinterpret_cast<const char*>(data), items);
            XFree(data);
        }
        return true;
    }

    void convert_image(XImage* image, GrabResult& out) const {
        const int w = image->width;
        const int h = image->height;
        out.width = w;
        out.height = h;
        out.bgra.resize(static_cast<size_t>(w) * static_cast<size_t>(h) * 4);
        Visual* visual = DefaultVisual(dpy_, screen_);
        const bool direct_bgrx = image->bits_per_pixel == 32 && image->byte_order == LSBFirst &&
                                 visual->red_mask == 0xFF0000 && visual->green_mask == 0xFF00 &&
                                 visual->blue_mask == 0xFF;
        if (direct_bgrx) {
            for (int y = 0; y < h; ++y) {
                const unsigned char* src = reinterpret_cast<const unsigned char*>(image->data + y * image->bytes_per_line);
                unsigned char* dst = out.bgra.data() + static_cast<size_t>(y) * w * 4;
                for (int x = 0; x < w; ++x) {
                    dst[x * 4 + 0] = src[x * 4 + 0];
                    dst[x * 4 + 1] = src[x * 4 + 1];
                    dst[x * 4 + 2] = src[x * 4 + 2];
                    dst[x * 4 + 3] = 255;
                }
            }
            return;
        }
        auto channel = [](unsigned long pixel, unsigned long mask) -> unsigned char {
            if (mask == 0) return 0;
            int shift = 0;
            unsigned long m = mask;
            while ((m & 1UL) == 0) {
                m >>= 1;
                ++shift;
            }
            unsigned long value = (pixel & mask) >> shift;
            unsigned long max = mask >> shift;
            if (max == 0 || max == 255) return static_cast<unsigned char>(value);
            return static_cast<unsigned char>((value * 255 + max / 2) / max);
        };
        for (int y = 0; y < h; ++y) {
            unsigned char* dst = out.bgra.data() + static_cast<size_t>(y) * w * 4;
            for (int x = 0; x < w; ++x) {
                unsigned long pixel = XGetPixel(image, x, y);
                dst[x * 4 + 0] = channel(pixel, visual->blue_mask);
                dst[x * 4 + 1] = channel(pixel, visual->green_mask);
                dst[x * 4 + 2] = channel(pixel, visual->red_mask);
                dst[x * 4 + 3] = 255;
            }
        }
    }
};

std::unique_ptr<Platform> make_platform(std::string& err) {
    auto platform = std::make_unique<X11Platform>();
    if (!platform->initialize(err)) return nullptr;
    return platform;
}

}  // namespace cnl

#endif  // !_WIN32 && __linux__
