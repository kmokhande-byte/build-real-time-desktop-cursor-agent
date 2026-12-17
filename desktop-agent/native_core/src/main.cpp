// Long-lived native helper: newline-delimited JSON commands on stdin/stdout.
// A grab response is a JSON header line (with "binary": N) followed by N raw bytes and a newline.
#include <cstdio>
#include <cstring>
#include <iostream>
#include <memory>
#include <string>
#include <vector>

#include "json.hpp"
#include "native.hpp"

#ifndef CURSOR_NATIVE_VERSION
#define CURSOR_NATIVE_VERSION "0.3.0"
#endif

namespace {

using cnl::Json;

void write_all(const void* data, size_t size) {
    const auto* bytes = static_cast<const unsigned char*>(data);
    while (size > 0) {
        size_t written = std::fwrite(bytes, 1, size, stdout);
        if (written == 0) break;
        bytes += written;
        size -= written;
    }
}

void send_json(const Json& response) {
    std::string line = response.dump();
    line.push_back('\n');
    write_all(line.data(), line.size());
    std::fflush(stdout);
}

Json window_to_json(const cnl::WindowInfo& win) {
    Json out = Json::object();
    out["valid"] = win.valid;
    out["id"] = static_cast<long long>(win.id);
    out["title"] = win.title;
    out["app"] = win.app;
    out["bounds"] = Json::object();
    out["bounds"]["x"] = win.x;
    out["bounds"]["y"] = win.y;
    out["bounds"]["width"] = win.width;
    out["bounds"]["height"] = win.height;
    return out;
}

Json error_response(const Json& id, const std::string& code, const std::string& message) {
    Json out = Json::object();
    if (!id.is_null()) out["id"] = id;
    out["ok"] = false;
    out["error"] = Json::object();
    out["error"]["code"] = code;
    out["error"]["message"] = message;
    return out;
}

Json ok_response(const Json& id) {
    Json out = Json::object();
    if (!id.is_null()) out["id"] = id;
    out["ok"] = true;
    return out;
}

int handle_request(cnl::Platform& platform, const Json& request) {
    Json id = request.contains("id") ? request["id"] : Json(nullptr);
    const std::string cmd = request["cmd"].as_string();

    if (cmd == "ping") {
        Json out = ok_response(id);
        out["version"] = CURSOR_NATIVE_VERSION;
        out["backend"] = platform.name();
        send_json(out);
        return 0;
    }
    if (cmd == "quit" || cmd == "shutdown") {
        Json out = ok_response(id);
        out["closing"] = true;
        send_json(out);
        return 1;
    }
    platform.pump();

    if (cmd == "info") {
        Json out = ok_response(id);
        out["backend"] = platform.name();
        out["monitors"] = Json::array();
        for (const auto& m : platform.monitors()) {
            Json item = Json::object();
            item["index"] = m.index;
            item["left"] = m.left;
            item["top"] = m.top;
            item["width"] = m.width;
            item["height"] = m.height;
            item["scale"] = m.scale;
            item["primary"] = m.primary;
            out["monitors"].push_back(item);
        }
        out["foreground"] = window_to_json(platform.foreground());
        send_json(out);
        return 0;
    }
    if (cmd == "foreground") {
        Json out = ok_response(id);
        out["window"] = window_to_json(platform.foreground());
        send_json(out);
        return 0;
    }
    if (cmd == "windows") {
        Json out = ok_response(id);
        out["windows"] = Json::array();
        for (const auto& win : platform.windows()) out["windows"].push_back(window_to_json(win));
        send_json(out);
        return 0;
    }
    if (cmd == "grab") {
        cnl::GrabResult grab;
        std::string err;
        int monitor = request["monitor"].as_int(0);
        if (!platform.grab(monitor, grab, err)) {
            send_json(error_response(id, "grab_failed", err));
            return 0;
        }
        Json header = ok_response(id);
        header["width"] = grab.width;
        header["height"] = grab.height;
        header["format"] = "bgra";
        header["binary"] = static_cast<long long>(grab.bgra.size());
        std::string line = header.dump();
        line.push_back('\n');
        write_all(line.data(), line.size());
        if (!grab.bgra.empty()) write_all(grab.bgra.data(), grab.bgra.size());
        write_all("\n", 1);
        std::fflush(stdout);
        return 0;
    }
    if (cmd == "pointer") {
        int x = 0, y = 0;
        std::string err;
        if (!platform.pointer(x, y, err)) {
            send_json(error_response(id, "pointer_failed", err));
            return 0;
        }
        Json out = ok_response(id);
        out["x"] = x;
        out["y"] = y;
        send_json(out);
        return 0;
    }
    if (cmd == "move") {
        std::string err;
        if (!platform.move(request["x"].as_int(), request["y"].as_int(), err)) {
            send_json(error_response(id, "move_failed", err));
            return 0;
        }
        Json out = ok_response(id);
        out["x"] = request["x"].as_int();
        out["y"] = request["y"].as_int();
        send_json(out);
        return 0;
    }
    if (cmd == "click") {
        std::string err;
        std::string button = request["button"].as_string();
        if (button.empty()) button = "left";
        int clicks = request["clicks"].as_int(1);
        if (!platform.click(request["x"].as_int(), request["y"].as_int(), button, clicks, err)) {
            send_json(error_response(id, "click_failed", err));
            return 0;
        }
        Json out = ok_response(id);
        out["clicked"] = true;
        out["button"] = button;
        out["clicks"] = clicks;
        send_json(out);
        return 0;
    }
    if (cmd == "hotkey" || cmd == "press_hotkey") {
        std::string err;
        if (!cnl::valid_keys(request["keys"], err)) {
            send_json(error_response(id, "invalid_arguments", err));
            return 0;
        }
        std::vector<std::string> keys;
        for (const auto& key : request["keys"].items()) keys.push_back(cnl::normalize_key_name(key.as_string()));
        if (!platform.hotkey(keys, err)) {
            send_json(error_response(id, "hotkey_failed", err));
            return 0;
        }
        Json out = ok_response(id);
        out["pressed"] = request["keys"];
        send_json(out);
        return 0;
    }
    if (cmd == "type") {
        std::string err;
        if (!platform.type_text(request["text"].as_string(), err)) {
            send_json(error_response(id, "type_failed", err));
            return 0;
        }
        Json out = ok_response(id);
        out["typed"] = true;
        send_json(out);
        return 0;
    }
    if (cmd == "clipboard_set") {
        std::string err;
        if (!platform.clipboard_set(request["text"].as_string(), err)) {
            send_json(error_response(id, "clipboard_failed", err));
            return 0;
        }
        send_json(ok_response(id));
        return 0;
    }
    if (cmd == "clipboard_get") {
        std::string text, err;
        if (!platform.clipboard_get(text, err)) {
            send_json(error_response(id, "clipboard_failed", err));
            return 0;
        }
        Json out = ok_response(id);
        out["text"] = text;
        send_json(out);
        return 0;
    }
    if (cmd == "focus") {
        cnl::WindowInfo win;
        std::string err;
        if (!platform.focus(request["query"].as_string(), win, err)) {
            send_json(error_response(id, "focus_failed", err));
            return 0;
        }
        Json out = ok_response(id);
        out["window"] = window_to_json(win);
        send_json(out);
        return 0;
    }
    if (cmd == "tree") {
        Json tree, err;
        std::string message;
        if (!platform.accessibility_tree(tree, message)) {
            send_json(error_response(id, "tree_failed", message));
            return 0;
        }
        Json out = ok_response(id);
        out["tree"] = tree;
        send_json(out);
        return 0;
    }
    send_json(error_response(id, "unknown_command", "unknown command: " + cmd));
    return 0;
}

}  // namespace

int main(int argc, char** argv) {
    for (int i = 1; i < argc; ++i) {
        std::string arg = argv[i];
        if (arg == "--version" || arg == "-V") {
            std::printf("cursor-native %s\n", CURSOR_NATIVE_VERSION);
            return 0;
        }
        if (arg == "--help" || arg == "-h") {
            std::printf(
                "cursor-native %s\n"
                "Long-lived JSON-line helper. Commands: ping, info, grab, move, click, hotkey,\n"
                "type, clipboard_set, clipboard_get, foreground, windows, focus, tree, quit.\n",
                CURSOR_NATIVE_VERSION);
            return 0;
        }
    }

    std::string platform_err;
    auto platform = cnl::make_platform(platform_err);
    if (!platform) {
        std::fprintf(stderr, "cursor-native: %s\n", platform_err.c_str());
        return 2;
    }

    std::string line;
    while (std::getline(std::cin, line)) {
        if (line.empty()) continue;
        Json request;
        try {
            request = Json::parse(line);
        } catch (const std::exception& exc) {
            send_json(error_response(Json(nullptr), "invalid_json", exc.what()));
            continue;
        }
        if (!request.is_object()) {
            send_json(error_response(Json(nullptr), "invalid_request", "request must be a JSON object"));
            continue;
        }
        try {
            if (handle_request(*platform, request) != 0) break;
        } catch (const std::exception& exc) {
            send_json(error_response(request.contains("id") ? request["id"] : Json(nullptr), "internal_error", exc.what()));
        }
    }
    return 0;
}
