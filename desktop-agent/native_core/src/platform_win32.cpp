// Windows backend: DXGI Desktop Duplication capture, SendInput input, Win32 clipboard,
// foreground/EnumWindows focus, and an IUIAutomation accessibility tree.
#ifdef _WIN32

#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#include <d3d11.h>
#include <dxgi1_2.h>
#include <shellapi.h>
#include <uiautomation.h>

#include <algorithm>
#include <chrono>
#include <cstring>
#include <functional>
#include <string>
#include <thread>
#include <vector>

#include "native.hpp"

namespace cnl {
namespace {

std::string wide_to_utf8(const std::wstring& wide) {
    if (wide.empty()) return {};
    int size = WideCharToMultiByte(CP_UTF8, 0, wide.data(), static_cast<int>(wide.size()), nullptr, 0, nullptr, nullptr);
    if (size <= 0) return {};
    std::string out(static_cast<size_t>(size), '\0');
    WideCharToMultiByte(CP_UTF8, 0, wide.data(), static_cast<int>(wide.size()), out.data(), size, nullptr, nullptr);
    return out;
}

std::wstring utf8_to_wide(const std::string& text) {
    if (text.empty()) return {};
    int size = MultiByteToWideChar(CP_UTF8, 0, text.data(), static_cast<int>(text.size()), nullptr, 0);
    if (size <= 0) return {};
    std::wstring out(static_cast<size_t>(size), L'\0');
    MultiByteToWideChar(CP_UTF8, 0, text.data(), static_cast<int>(text.size()), out.data(), size);
    return out;
}

std::wstring window_title(HWND hwnd) {
    int length = GetWindowTextLengthW(hwnd);
    if (length <= 0) return {};
    std::wstring buffer(static_cast<size_t>(length) + 1, L'\0');
    int copied = GetWindowTextW(hwnd, buffer.data(), length + 1);
    buffer.resize(static_cast<size_t>(std::max(copied, 0)));
    return buffer;
}

std::string process_name(HWND hwnd) {
    DWORD pid = 0;
    GetWindowThreadProcessId(hwnd, &pid);
    if (pid == 0) return {};
    HANDLE process = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, FALSE, pid);
    if (process == nullptr) return {};
    wchar_t path[MAX_PATH * 4];
    DWORD size = static_cast<DWORD>(std::size(path));
    std::string name;
    if (QueryFullProcessImageNameW(process, 0, path, &size)) {
        std::wstring full(path, size);
        size_t slash = full.find_last_of(L"\\/");
        std::wstring base = slash == std::wstring::npos ? full : full.substr(slash + 1);
        if (base.size() > 4 && _wcsicmp(base.c_str() + base.size() - 4, L".exe") == 0) base.resize(base.size() - 4);
        name = wide_to_utf8(base);
    }
    CloseHandle(process);
    return name;
}

WindowInfo info_for_window(HWND hwnd) {
    WindowInfo info;
    if (hwnd == nullptr || !IsWindow(hwnd)) return info;
    info.valid = true;
    info.id = reinterpret_cast<std::uint64_t>(hwnd);
    info.title = wide_to_utf8(window_title(hwnd));
    info.app = process_name(hwnd);
    RECT rect{};
    if (GetWindowRect(hwnd, &rect)) {
        info.x = rect.left;
        info.y = rect.top;
        info.width = rect.right - rect.left;
        info.height = rect.bottom - rect.top;
    }
    return info;
}

struct EnumContext {
    std::vector<HWND>* windows = nullptr;
};

BOOL CALLBACK enum_visible(HWND hwnd, LPARAM lparam) {
    auto* ctx = reinterpret_cast<EnumContext*>(lparam);
    if (IsWindowVisible(hwnd) && GetWindow(hwnd, GW_OWNER) == nullptr) {
        if (GetWindowTextLengthW(hwnd) > 0) ctx->windows->push_back(hwnd);
    }
    return TRUE;
}

std::vector<HWND> visible_windows() {
    std::vector<HWND> out;
    EnumContext ctx{&out};
    EnumWindows(enum_visible, reinterpret_cast<LPARAM>(&ctx));
    return out;
}

bool send_mouse(DWORD flags, LONG dx, LONG dy, DWORD data = 0) {
    INPUT input{};
    input.type = INPUT_MOUSE;
    input.mi.dx = dx;
    input.mi.dy = dy;
    input.mi.mouseData = data;
    input.mi.dwFlags = flags;
    input.mi.time = 0;
    return SendInput(1, &input, sizeof(INPUT)) == 1;
}

bool send_key(WORD vk, bool press, bool extended = false) {
    INPUT input{};
    input.type = INPUT_KEYBOARD;
    input.ki.wVk = vk;
    input.ki.wScan = static_cast<WORD>(MapVirtualKeyW(vk, MAPVK_VK_TO_VSC));
    input.ki.dwFlags = (press ? 0 : KEYEVENTF_KEYUP) | (extended ? KEYEVENTF_EXTENDEDKEY : 0);
    input.ki.time = 0;
    return SendInput(1, &input, sizeof(INPUT)) == 1;
}

bool vk_for_key(const std::string& key, WORD& vk, bool& extended) {
    extended = false;
    static const struct {
        const char* name;
        WORD vk;
        bool ext;
    } table[] = {
        {"ctrl", VK_CONTROL, false}, {"shift", VK_SHIFT, false}, {"alt", VK_MENU, false}, {"super", VK_LWIN, true},
        {"enter", VK_RETURN, false}, {"esc", VK_ESCAPE, false}, {"tab", VK_TAB, false}, {"space", VK_SPACE, false},
        {"backspace", VK_BACK, false}, {"delete", VK_DELETE, true}, {"insert", VK_INSERT, true},
        {"home", VK_HOME, true}, {"end", VK_END, true}, {"pageup", VK_PRIOR, true}, {"pagedown", VK_NEXT, true},
        {"up", VK_UP, true}, {"down", VK_DOWN, true}, {"left", VK_LEFT, true}, {"right", VK_RIGHT, true},
        {"capslock", VK_CAPITAL, false}, {"numlock", VK_NUMLOCK, true}, {"printscreen", VK_SNAPSHOT, true},
        {"pause", VK_PAUSE, false}, {"menu", VK_APPS, true},
        {"f1", VK_F1, false}, {"f2", VK_F2, false}, {"f3", VK_F3, false}, {"f4", VK_F4, false},
        {"f5", VK_F5, false}, {"f6", VK_F6, false}, {"f7", VK_F7, false}, {"f8", VK_F8, false},
        {"f9", VK_F9, false}, {"f10", VK_F10, false}, {"f11", VK_F11, false}, {"f12", VK_F12, false},
    };
    for (const auto& item : table) {
        if (key == item.name) {
            vk = item.vk;
            extended = item.ext;
            return true;
        }
    }
    if (key.size() == 1) {
        SHORT result = VkKeyScanW(static_cast<wchar_t>(static_cast<unsigned char>(key[0])));
        if (result != -1) {
            vk = static_cast<WORD>(result & 0xFF);
            return true;
        }
    }
    return false;
}

class DxgiCapturer {
public:
    ~DxgiCapturer() { reset(); }

    void reset() {
        if (duplication_ != nullptr) { duplication_->Release(); duplication_ = nullptr; }
        if (output1_ != nullptr) { output1_->Release(); output1_ = nullptr; }
        if (staging_ != nullptr) { staging_->Release(); staging_ = nullptr; }
        if (context_ != nullptr) { context_->Release(); context_ = nullptr; }
        if (device_ != nullptr) { device_->Release(); device_ = nullptr; }
        output_index_ = -1;
        staging_width_ = staging_height_ = 0;
    }

    bool ensure(std::string& err) {
        if (duplication_ != nullptr) return true;
        reset();
        D3D_FEATURE_LEVEL level{};
        HRESULT hr = D3D11CreateDevice(nullptr, D3D_DRIVER_TYPE_HARDWARE, nullptr, 0, nullptr, 0, D3D11_SDK_VERSION,
                                       &device_, &level, &context_);
        if (FAILED(hr)) {
            err = "D3D11CreateDevice failed";
            return false;
        }
        IDXGIDevice* dxgi_device = nullptr;
        IDXGIAdapter* adapter = nullptr;
        IDXGIFactory1* factory = nullptr;
        if (FAILED(device_->QueryInterface(__uuidof(IDXGIDevice), reinterpret_cast<void**>(&dxgi_device))) ||
            FAILED(dxgi_device->GetAdapter(&adapter)) ||
            FAILED(adapter->GetParent(__uuidof(IDXGIFactory1), reinterpret_cast<void**>(&factory)))) {
            if (dxgi_device) dxgi_device->Release();
            if (adapter) adapter->Release();
            if (factory) factory->Release();
            err = "DXGI adapter/factory unavailable";
            reset();
            return false;
        }
        int global_index = 0;
        int wanted = target_output_;
        for (UINT a = 0;; ++a) {
            IDXGIAdapter1* adapter1 = nullptr;
            if (factory->EnumAdapters1(a, &adapter1) == DXGI_ERROR_NOT_FOUND) break;
            for (UINT o = 0;; ++o) {
                IDXGIOutput* output = nullptr;
                if (adapter1->EnumOutputs(o, &output) == DXGI_ERROR_NOT_FOUND) break;
                if (global_index == wanted) {
                    HRESULT qhr = output->QueryInterface(__uuidof(IDXGIOutput1), reinterpret_cast<void**>(&output1_));
                    output->Release();
                    if (SUCCEEDED(qhr)) {
                        hr = output1_->DuplicateOutput(device_, &duplication_);
                        if (FAILED(hr)) {
                            output1_->Release();
                            output1_ = nullptr;
                            duplication_ = nullptr;
                        }
                    }
                    adapter1->Release();
                    factory->Release();
                    dxgi_device->Release();
                    adapter->Release();
                    if (duplication_ == nullptr) {
                        err = "IDXGIOutput1::DuplicateOutput failed";
                        reset();
                        return false;
                    }
                    return true;
                }
                output->Release();
                ++global_index;
            }
            adapter1->Release();
        }
        factory->Release();
        adapter->Release();
        dxgi_device->Release();
        err = "no DXGI output for monitor " + std::to_string(wanted);
        reset();
        return false;
    }

    void set_target(int output_index) {
        if (target_output_ != output_index) {
            target_output_ = output_index;
            reset();
        }
    }

    bool grab(GrabResult& out, std::string& err) {
        if (!ensure(err)) return false;
        for (int attempt = 0; attempt < 3; ++attempt) {
            DXGI_OUTDUPL_FRAME_INFO frame_info{};
            IDXGIResource* resource = nullptr;
            HRESULT hr = duplication_->AcquireNextFrame(100, &frame_info, &resource);
            if (hr == DXGI_ERROR_WAIT_TIMEOUT) {
                if (last_width_ > 0 && last_height_ > 0 && !last_bgra_.empty()) {
                    out.width = last_width_;
                    out.height = last_height_;
                    out.bgra = last_bgra_;
                    return true;
                }
                continue;
            }
            if (hr == DXGI_ERROR_ACCESS_LOST) {
                reset();
                if (!ensure(err)) return false;
                continue;
            }
            if (FAILED(hr) || resource == nullptr) {
                err = "AcquireNextFrame failed";
                return false;
            }
            ID3D11Texture2D* texture = nullptr;
            hr = resource->QueryInterface(__uuidof(ID3D11Texture2D), reinterpret_cast<void**>(&texture));
            resource->Release();
            if (FAILED(hr) || texture == nullptr) {
                duplication_->ReleaseFrame();
                err = "frame resource is not a texture";
                return false;
            }
            D3D11_TEXTURE2D_DESC desc{};
            texture->GetDesc(&desc);
            if (staging_ == nullptr || staging_width_ != static_cast<int>(desc.Width) ||
                staging_height_ != static_cast<int>(desc.Height)) {
                if (staging_ != nullptr) { staging_->Release(); staging_ = nullptr; }
                D3D11_TEXTURE2D_DESC staging_desc = desc;
                staging_desc.Usage = D3D11_USAGE_STAGING;
                staging_desc.BindFlags = 0;
                staging_desc.CPUAccessFlags = D3D11_CPU_ACCESS_READ;
                staging_desc.MiscFlags = 0;
                if (FAILED(device_->CreateTexture2D(&staging_desc, nullptr, &staging_))) {
                    texture->Release();
                    duplication_->ReleaseFrame();
                    err = "could not create staging texture";
                    return false;
                }
                staging_width_ = static_cast<int>(desc.Width);
                staging_height_ = static_cast<int>(desc.Height);
            }
            context_->CopyResource(staging_, texture);
            texture->Release();
            D3D11_MAPPED_SUBRESOURCE mapped{};
            hr = context_->Map(staging_, 0, D3D11_MAP_READ, 0, &mapped);
            duplication_->ReleaseFrame();
            if (FAILED(hr)) {
                err = "could not map staging texture";
                return false;
            }
            out.width = static_cast<int>(desc.Width);
            out.height = static_cast<int>(desc.Height);
            out.bgra.resize(static_cast<size_t>(out.width) * static_cast<size_t>(out.height) * 4);
            const auto* src = static_cast<const unsigned char*>(mapped.pData);
            for (int y = 0; y < out.height; ++y) {
                std::memcpy(out.bgra.data() + static_cast<size_t>(y) * out.width * 4,
                            src + static_cast<size_t>(y) * mapped.RowPitch,
                            static_cast<size_t>(out.width) * 4);
                unsigned char* row = out.bgra.data() + static_cast<size_t>(y) * out.width * 4;
                for (int x = 0; x < out.width; ++x) row[x * 4 + 3] = 255;
            }
            context_->Unmap(staging_, 0);
            last_width_ = out.width;
            last_height_ = out.height;
            last_bgra_ = out.bgra;
            return true;
        }
        err = "AcquireNextFrame timed out without a frame";
        return false;
    }

private:
    ID3D11Device* device_ = nullptr;
    ID3D11DeviceContext* context_ = nullptr;
    IDXGIOutput1* output1_ = nullptr;
    IDXGIOutputDuplication* duplication_ = nullptr;
    ID3D11Texture2D* staging_ = nullptr;
    int staging_width_ = 0;
    int staging_height_ = 0;
    int target_output_ = 0;
    int output_index_ = -1;
    int last_width_ = 0;
    int last_height_ = 0;
    std::vector<unsigned char> last_bgra_;
};

std::string control_type_name(CONTROLTYPEID id) {
    switch (id) {
        case 50000: return "button"; case 50002: return "check_box"; case 50003: return "combo_box";
        case 50004: return "edit"; case 50005: return "link"; case 50006: return "image";
        case 50007: return "list_item"; case 50008: return "list"; case 50009: return "menu";
        case 50010: return "menu_bar"; case 50011: return "menu_item"; case 50014: return "radio_button";
        case 50015: return "scroll_bar"; case 50016: return "slider"; case 50017: return "spin_button";
        case 50018: return "tab"; case 50019: return "tab_item"; case 50020: return "text";
        case 50021: return "tool_bar"; case 50023: return "tree"; case 50024: return "tree_item";
        case 50025: return "custom"; case 50026: return "group"; case 50029: return "data_item";
        case 50030: return "document"; case 50032: return "window"; case 50033: return "pane";
        case 50034: return "header"; case 50035: return "header_item"; default: return "unknown";
    }
}

Json node_from_element(IUIAutomationElement* element) {
    Json node = Json::object();
    CONTROLTYPEID type = 0;
    element->get_CurrentControlType(&type);
    node["role"] = control_type_name(type);
    BSTR name = nullptr;
    if (SUCCEEDED(element->get_CurrentName(&name)) && name != nullptr) {
        node["name"] = wide_to_utf8(std::wstring(name, SysStringLen(name)));
        SysFreeString(name);
    } else {
        node["name"] = "";
    }
    RECT rect{};
    if (SUCCEEDED(element->get_CurrentBoundingRectangle(&rect))) {
        node["bounds"] = Json::object();
        node["bounds"]["x"] = static_cast<int>(rect.left);
        node["bounds"]["y"] = static_cast<int>(rect.top);
        node["bounds"]["width"] = static_cast<int>(rect.right - rect.left);
        node["bounds"]["height"] = static_cast<int>(rect.bottom - rect.top);
    }
    BOOL enabled = FALSE;
    element->get_CurrentIsEnabled(&enabled);
    node["enabled"] = enabled != FALSE;
    BOOL focused = FALSE;
    element->get_CurrentHasKeyboardFocus(&focused);
    node["focused"] = focused != FALSE;
    return node;
}

}  // namespace

class Win32Platform : public Platform {
public:
    std::string name() const override { return "win32"; }

    std::vector<MonitorInfo> monitors() override {
        std::vector<MonitorInfo> out;
        struct Ctx {
            std::vector<MonitorInfo>* out;
            int index;
        } ctx{&out, 0};
        EnumDisplayMonitors(nullptr, nullptr, [](HMONITOR monitor, HDC, LPRECT, LPARAM lparam) -> BOOL {
            auto* ctx = reinterpret_cast<Ctx*>(lparam);
            MONITORINFO info{};
            info.cbSize = sizeof(info);
            if (GetMonitorInfoW(monitor, &info)) {
                MonitorInfo item;
                item.index = ctx->index++;
                item.left = info.rcMonitor.left;
                item.top = info.rcMonitor.top;
                item.width = info.rcMonitor.right - info.rcMonitor.left;
                item.height = info.rcMonitor.bottom - info.rcMonitor.top;
                item.primary = (info.dwFlags & MONITORINFOF_PRIMARY) != 0;
                UINT dpi_x = 96, dpi_y = 96;
                HDC dc = GetDC(nullptr);
                if (dc != nullptr) {
                    dpi_x = static_cast<UINT>(GetDeviceCaps(dc, LOGPIXELSX));
                    dpi_y = static_cast<UINT>(GetDeviceCaps(dc, LOGPIXELSY));
                    ReleaseDC(nullptr, dc);
                }
                item.scale = dpi_x >= 96 ? static_cast<double>(dpi_x) / 96.0 : 1.0;
                (void)dpi_y;
                ctx->out->push_back(item);
            }
            return TRUE;
        }, reinterpret_cast<LPARAM>(&ctx));
        return out;
    }

    WindowInfo foreground() override { return info_for_window(GetForegroundWindow()); }

    std::vector<WindowInfo> windows() override {
        std::vector<WindowInfo> out;
        for (HWND hwnd : visible_windows()) out.push_back(info_for_window(hwnd));
        return out;
    }

    bool grab(int monitor_index, GrabResult& out, std::string& err) override {
        capturer_.set_target(monitor_index);
        return capturer_.grab(out, err);
    }

    bool pointer(int& x, int& y, std::string& err) override {
        POINT point{};
        if (!GetCursorPos(&point)) {
            err = "GetCursorPos failed";
            return false;
        }
        x = point.x;
        y = point.y;
        return true;
    }

    bool move(int x, int y, std::string& err) override {
        int width = GetSystemMetrics(SM_CXVIRTUALSCREEN);
        int height = GetSystemMetrics(SM_CYVIRTUALSCREEN);
        int origin_x = GetSystemMetrics(SM_XVIRTUALSCREEN);
        int origin_y = GetSystemMetrics(SM_YVIRTUALSCREEN);
        if (width <= 1 || height <= 1) {
            err = "screen metrics unavailable";
            return false;
        }
        LONG ax = static_cast<LONG>((static_cast<long long>(x - origin_x) * 65535) / (width - 1));
        LONG ay = static_cast<LONG>((static_cast<long long>(y - origin_y) * 65535) / (height - 1));
        if (!send_mouse(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, ax, ay)) {
            err = "SendInput move failed";
            return false;
        }
        return true;
    }

    bool click(int x, int y, const std::string& button, int clicks, std::string& err) override {
        DWORD down_flag = 0, up_flag = 0;
        if (button == "left") { down_flag = MOUSEEVENTF_LEFTDOWN; up_flag = MOUSEEVENTF_LEFTUP; }
        else if (button == "right") { down_flag = MOUSEEVENTF_RIGHTDOWN; up_flag = MOUSEEVENTF_RIGHTUP; }
        else if (button == "middle") { down_flag = MOUSEEVENTF_MIDDLEDOWN; up_flag = MOUSEEVENTF_MIDDLEUP; }
        else {
            err = "button must be left, middle, or right";
            return false;
        }
        if (clicks < 1 || clicks > 2) {
            err = "clicks must be 1 or 2";
            return false;
        }
        if (!move(x, y, err)) return false;
        for (int i = 0; i < clicks; ++i) {
            if (!send_mouse(down_flag, 0, 0) || !send_mouse(up_flag, 0, 0)) {
                err = "SendInput click failed";
                return false;
            }
        }
        return true;
    }

    bool hotkey(const std::vector<std::string>& keys, std::string& err) override {
        std::vector<std::pair<WORD, bool>> codes;
        for (const auto& key : keys) {
            WORD vk = 0;
            bool extended = false;
            if (!vk_for_key(key, vk, extended)) {
                err = "unsupported key name: " + key;
                return false;
            }
            codes.emplace_back(vk, extended);
        }
        for (const auto& [vk, extended] : codes) send_key(vk, true, extended);
        for (auto it = codes.rbegin(); it != codes.rend(); ++it) send_key(it->first, false, it->second);
        return true;
    }

    bool type_text(const std::string& text, std::string& err) override {
        std::wstring wide = utf8_to_wide(text);
        if (wide.empty() && !text.empty()) {
            err = "text is not valid UTF-8";
            return false;
        }
        for (wchar_t ch : wide) {
            INPUT inputs[2]{};
            for (int i = 0; i < 2; ++i) {
                inputs[i].type = INPUT_KEYBOARD;
                inputs[i].ki.wVk = 0;
                inputs[i].ki.wScan = ch;
                inputs[i].ki.dwFlags = KEYEVENTF_UNICODE | (i == 1 ? KEYEVENTF_KEYUP : 0);
            }
            if (SendInput(2, inputs, sizeof(INPUT)) != 2) {
                err = "SendInput unicode failed";
                return false;
            }
        }
        return true;
    }

    bool clipboard_set(const std::string& text, std::string& err) override {
        std::wstring wide = utf8_to_wide(text);
        for (int attempt = 0; attempt < 10; ++attempt) {
            if (OpenClipboard(nullptr)) {
                EmptyClipboard();
                size_t bytes = (wide.size() + 1) * sizeof(wchar_t);
                HGLOBAL memory = GlobalAlloc(GMEM_MOVEABLE, bytes);
                if (memory == nullptr) {
                    CloseClipboard();
                    err = "GlobalAlloc failed";
                    return false;
                }
                void* target = GlobalLock(memory);
                std::memcpy(target, wide.c_str(), bytes);
                GlobalUnlock(memory);
                if (SetClipboardData(CF_UNICODETEXT, memory) == nullptr) {
                    GlobalFree(memory);
                    CloseClipboard();
                    err = "SetClipboardData failed";
                    return false;
                }
                CloseClipboard();
                return true;
            }
            std::this_thread::sleep_for(std::chrono::milliseconds(10));
        }
        err = "could not open clipboard";
        return false;
    }

    bool clipboard_get(std::string& out, std::string& err) override {
        out.clear();
        for (int attempt = 0; attempt < 10; ++attempt) {
            if (OpenClipboard(nullptr)) {
                HANDLE data = GetClipboardData(CF_UNICODETEXT);
                if (data != nullptr) {
                    const auto* wide = static_cast<const wchar_t*>(GlobalLock(data));
                    if (wide != nullptr) {
                        out = wide_to_utf8(wide);
                        GlobalUnlock(data);
                    }
                }
                CloseClipboard();
                return true;
            }
            std::this_thread::sleep_for(std::chrono::milliseconds(10));
        }
        err = "could not open clipboard";
        return false;
    }

    bool focus(const std::string& query, WindowInfo& out, std::string& err) override {
        const std::string needle = lower_ascii(query);
        if (needle.empty()) {
            err = "query must not be empty";
            return false;
        }
        HWND best = nullptr;
        int best_score = 0;
        for (HWND hwnd : visible_windows()) {
            std::string app = lower_ascii(process_name(hwnd));
            std::string title = lower_ascii(wide_to_utf8(window_title(hwnd)));
            int score = 0;
            if (app == needle) score = 4;
            else if (title == needle) score = 3;
            else if (app.find(needle) != std::string::npos) score = 2;
            else if (title.find(needle) != std::string::npos) score = 1;
            if (score > best_score) {
                best_score = score;
                best = hwnd;
            }
        }
        if (best == nullptr) {
            err = "no window matches: " + query;
            return false;
        }
        if (IsIconic(best)) ShowWindow(best, SW_RESTORE);
        SetForegroundWindow(best);
        SetFocus(best);
        out = info_for_window(best);
        return true;
    }

    bool accessibility_tree(Json& out, std::string& err) override {
        CoInitializeEx(nullptr, COINIT_MULTITHREADED);
        IUIAutomation* automation = nullptr;
        HRESULT hr = CoCreateInstance(CLSID_CUIAutomation, nullptr, CLSCTX_INPROC_SERVER, IID_IUIAutomation,
                                      reinterpret_cast<void**>(&automation));
        if (FAILED(hr) || automation == nullptr) {
            err = "could not create IUIAutomation";
            return false;
        }
        IUIAutomationElement* root = nullptr;
        automation->GetRootElement(&root);
        IUIAutomationTreeWalker* walker = nullptr;
        automation->get_ControlViewWalker(&walker);
        out = Json::object();
        if (root == nullptr || walker == nullptr) {
            err = "UI Automation root unavailable";
            if (walker) walker->Release();
            if (root) root->Release();
            automation->Release();
            return false;
        }
        int count = 0;
        bool truncated = false;
        const int max_nodes = 150;
        const int max_depth = 8;
        std::function<void(IUIAutomationElement*, Json&, int)> fill =
            [&](IUIAutomationElement* element, Json& node, int depth) {
                node = node_from_element(element);
                if (depth >= max_depth || count >= max_nodes) {
                    truncated = true;
                    return;
                }
                IUIAutomationElement* child = nullptr;
                if (FAILED(walker->GetFirstChildElement(element, &child)) || child == nullptr) return;
                Json children = Json::array();
                IUIAutomationElement* cursor = child;
                while (cursor != nullptr) {
                    if (count >= max_nodes) {
                        truncated = true;
                        cursor->Release();
                        break;
                    }
                    ++count;
                    Json child_node = Json::object();
                    fill(cursor, child_node, depth + 1);
                    children.push_back(std::move(child_node));
                    IUIAutomationElement* next = nullptr;
                    if (FAILED(walker->GetNextSiblingElement(cursor, &next))) next = nullptr;
                    cursor->Release();
                    cursor = next;
                }
                node["children"] = std::move(children);
            };
        Json root_node = Json::object();
        fill(root, root_node, 0);
        out["root"] = std::move(root_node);
        out["truncated"] = truncated;
        walker->Release();
        root->Release();
        automation->Release();
        return true;
    }

private:
    DxgiCapturer capturer_;
};

std::unique_ptr<Platform> make_platform(std::string& err) {
    (void)err;
    return std::make_unique<Win32Platform>();
}

}  // namespace cnl

#endif  // _WIN32
