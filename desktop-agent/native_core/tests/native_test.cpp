// Standalone unit tests for the native helper's dependency-free protocol layer.
#include <cassert>
#include <cmath>
#include <iostream>
#include <string>

#include "../src/json.hpp"
#include "../src/native.hpp"

using cnl::Json;

namespace {

void test_json_roundtrip() {
    Json request = Json::parse(R"({"id":7,"cmd":"click","x":-12,"y":34.5,"button":"left","ok":true,"none":null,
                                  "keys":["ctrl","c"],"text":"a\"b\\c\n\u00e9\ud83d\ude00"})");
    assert(request["id"].as_int() == 7);
    assert(request["cmd"].as_string() == "click");
    assert(request["x"].as_int() == -12);
    assert(request["y"].as_double() == 34.5);
    assert(request["ok"].as_bool() == true);
    assert(request["none"].is_null());
    assert(request["keys"].is_array() && request["keys"].items().size() == 2);
    assert(request["text"].as_string().find("a\"b\\c\n") == 0);

    Json response = Json::object();
    response["id"] = 7;
    response["ok"] = true;
    response["binary"] = 1024;
    response["nested"] = Json::array();
    response["nested"].push_back("x");
    response["nested"].push_back(2.5);
    std::string dumped = response.dump();
    Json reparsed = Json::parse(dumped);
    assert(reparsed["binary"].as_int() == 1024);
    assert(reparsed["nested"].items()[0].as_string() == "x");
    assert(std::fabs(reparsed["nested"].items()[1].as_double() - 2.5) < 1e-9);

    bool threw = false;
    try {
        Json::parse("{broken");
    } catch (const std::exception&) {
        threw = true;
    }
    assert(threw);
}

void test_key_normalization() {
    assert(cnl::normalize_key_name("Control") == "ctrl");
    assert(cnl::normalize_key_name("RETURN") == "enter");
    assert(cnl::normalize_key_name("Command") == "super");
    assert(cnl::normalize_key_name("option") == "alt");
    assert(cnl::normalize_key_name("A") == "a");
    assert(cnl::is_named_key("ctrl"));
    assert(cnl::is_named_key("f12"));
    assert(cnl::is_named_key("/"));
    assert(!cnl::is_named_key("nope"));
}

void test_key_validation() {
    std::string err;
    Json keys = Json::parse(R"(["ctrl","shift","t"])");
    assert(cnl::valid_keys(keys, err));
    Json empty = Json::parse("[]");
    assert(!cnl::valid_keys(empty, err));
    Json too_many = Json::parse(R"(["ctrl","shift","alt","t","x"])");
    assert(!cnl::valid_keys(too_many, err));
    Json bad = Json::parse(R"(["ctrl","notakey"])");
    assert(!cnl::valid_keys(bad, err));
    Json not_strings = Json::parse("[1,2]");
    assert(!cnl::valid_keys(not_strings, err));
}

void test_window_json_fields() {
    cnl::WindowInfo win;
    win.valid = true;
    win.id = 12345;
    win.title = "Editor";
    win.app = "code";
    win.width = 800;
    win.height = 600;
    Json out = Json::object();
    out["id"] = static_cast<long long>(win.id);
    out["title"] = win.title;
    out["bounds"] = Json::object();
    out["bounds"]["width"] = win.width;
    assert(Json::parse(out.dump())["bounds"]["width"].as_int() == 800);
}

}  // namespace

int main() {
    test_json_roundtrip();
    test_key_normalization();
    test_key_validation();
    test_window_json_fields();
    std::cout << "native_core tests passed\n";
    return 0;
}
