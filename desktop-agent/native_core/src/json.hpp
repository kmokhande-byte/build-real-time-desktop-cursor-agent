// Minimal dependency-free JSON value, parser, and serializer for the native helper protocol.
#pragma once

#include <cctype>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <map>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>

namespace cnl {

class Json {
public:
    enum class Type { Null, Boolean, Number, String, Array, Object };

    Json() = default;
    Json(std::nullptr_t) : type_(Type::Null) {}
    Json(bool b) : type_(Type::Boolean), bool_(b) {}
    Json(int v) : type_(Type::Number), number_(static_cast<double>(v)) {}
    Json(long v) : type_(Type::Number), number_(static_cast<double>(v)) {}
    Json(long long v) : type_(Type::Number), number_(static_cast<double>(v)) {}
    Json(double v) : type_(Type::Number), number_(v) {}
    Json(const char* s) : type_(Type::String), string_(s) {}
    Json(std::string s) : type_(Type::String), string_(std::move(s)) {}

    static Json array() {
        Json j;
        j.type_ = Type::Array;
        return j;
    }
    static Json object() {
        Json j;
        j.type_ = Type::Object;
        return j;
    }

    Type type() const { return type_; }
    bool is_null() const { return type_ == Type::Null; }
    bool is_bool() const { return type_ == Type::Boolean; }
    bool is_number() const { return type_ == Type::Number; }
    bool is_string() const { return type_ == Type::String; }
    bool is_array() const { return type_ == Type::Array; }
    bool is_object() const { return type_ == Type::Object; }

    bool as_bool(bool fallback = false) const { return type_ == Type::Boolean ? bool_ : fallback; }
    double as_double(double fallback = 0.0) const { return type_ == Type::Number ? number_ : fallback; }
    int as_int(int fallback = 0) const {
        return type_ == Type::Number ? static_cast<int>(std::llround(number_)) : fallback;
    }
    long long as_int64(long long fallback = 0) const {
        return type_ == Type::Number ? static_cast<long long>(std::llround(number_)) : fallback;
    }
    const std::string& as_string() const {
        static const std::string empty;
        return type_ == Type::String ? string_ : empty;
    }

    bool contains(const std::string& key) const {
        return type_ == Type::Object && object_.find(key) != object_.end();
    }
    const Json& operator[](const std::string& key) const {
        static const Json null_value;
        if (type_ != Type::Object) return null_value;
        auto it = object_.find(key);
        return it == object_.end() ? null_value : it->second;
    }
    Json& operator[](const std::string& key) {
        if (type_ != Type::Object) {
            type_ = Type::Object;
            object_.clear();
        }
        return object_[key];
    }

    void push_back(Json value) {
        if (type_ != Type::Array) {
            type_ = Type::Array;
            array_.clear();
        }
        array_.push_back(std::move(value));
    }
    const std::vector<Json>& items() const { return array_; }
    std::vector<Json>& items() { return array_; }
    const std::map<std::string, Json>& members() const { return object_; }

    std::string dump() const {
        std::string out;
        dump_into(out);
        return out;
    }

    static Json parse(const std::string& text) {
        Parser parser(text);
        Json value = parser.parse_value();
        parser.skip_ws();
        if (!parser.at_end()) parser.fail("trailing characters");
        return value;
    }

private:
    Type type_ = Type::Null;
    bool bool_ = false;
    double number_ = 0.0;
    std::string string_;
    std::vector<Json> array_;
    std::map<std::string, Json> object_;

    static void append_escaped(std::string& out, const std::string& value) {
        out.push_back('"');
        for (unsigned char c : value) {
            switch (c) {
                case '"': out += "\\\""; break;
                case '\\': out += "\\\\"; break;
                case '\b': out += "\\b"; break;
                case '\f': out += "\\f"; break;
                case '\n': out += "\\n"; break;
                case '\r': out += "\\r"; break;
                case '\t': out += "\\t"; break;
                default:
                    if (c < 0x20) {
                        char buf[7];
                        std::snprintf(buf, sizeof(buf), "\\u%04x", c);
                        out += buf;
                    } else {
                        out.push_back(static_cast<char>(c));
                    }
            }
        }
        out.push_back('"');
    }

    void dump_into(std::string& out) const {
        switch (type_) {
            case Type::Null: out += "null"; break;
            case Type::Boolean: out += bool_ ? "true" : "false"; break;
            case Type::Number: {
                if (!std::isfinite(number_)) {
                    out += "null";
                } else if (number_ == std::floor(number_) && std::fabs(number_) < 9007199254740992.0) {
                    out += std::to_string(static_cast<long long>(number_));
                } else {
                    char buf[64];
                    std::snprintf(buf, sizeof(buf), "%.6g", number_);
                    out += buf;
                }
                break;
            }
            case Type::String: append_escaped(out, string_); break;
            case Type::Array: {
                out.push_back('[');
                for (size_t i = 0; i < array_.size(); ++i) {
                    if (i) out.push_back(',');
                    array_[i].dump_into(out);
                }
                out.push_back(']');
                break;
            }
            case Type::Object: {
                out.push_back('{');
                bool first = true;
                for (const auto& [key, value] : object_) {
                    if (!first) out.push_back(',');
                    first = false;
                    append_escaped(out, key);
                    out.push_back(':');
                    value.dump_into(out);
                }
                out.push_back('}');
                break;
            }
        }
    }

    class Parser {
    public:
        explicit Parser(const std::string& text) : text_(text) {}

        bool at_end() const { return pos_ >= text_.size(); }
        void skip_ws() {
            while (pos_ < text_.size() &&
                   (text_[pos_] == ' ' || text_[pos_] == '\t' || text_[pos_] == '\n' || text_[pos_] == '\r')) {
                ++pos_;
            }
        }
        [[noreturn]] void fail(const std::string& message) const {
            throw std::runtime_error("json parse error at " + std::to_string(pos_) + ": " + message);
        }

        Json parse_value() {
            skip_ws();
            if (at_end()) fail("unexpected end");
            char c = text_[pos_];
            if (c == '{') return parse_object();
            if (c == '[') return parse_array();
            if (c == '"') return Json(parse_string());
            if (c == 't') return parse_literal("true", Json(true));
            if (c == 'f') return parse_literal("false", Json(false));
            if (c == 'n') return parse_literal("null", Json(nullptr));
            if (c == '-' || std::isdigit(static_cast<unsigned char>(c))) return parse_number();
            fail("unexpected character");
        }

    private:
        const std::string& text_;
        size_t pos_ = 0;

        Json parse_literal(const char* literal, Json value) {
            size_t len = std::char_traits<char>::length(literal);
            if (text_.compare(pos_, len, literal) != 0) fail("invalid literal");
            pos_ += len;
            return value;
        }

        Json parse_object() {
            ++pos_;
            Json object = Json::object();
            skip_ws();
            if (!at_end() && text_[pos_] == '}') {
                ++pos_;
                return object;
            }
            while (true) {
                skip_ws();
                if (at_end() || text_[pos_] != '"') fail("expected object key");
                std::string key = parse_string();
                skip_ws();
                if (at_end() || text_[pos_] != ':') fail("expected ':'");
                ++pos_;
                object[key] = parse_value();
                skip_ws();
                if (at_end()) fail("unterminated object");
                if (text_[pos_] == ',') {
                    ++pos_;
                    continue;
                }
                if (text_[pos_] == '}') {
                    ++pos_;
                    return object;
                }
                fail("expected ',' or '}'");
            }
        }

        Json parse_array() {
            ++pos_;
            Json array = Json::array();
            skip_ws();
            if (!at_end() && text_[pos_] == ']') {
                ++pos_;
                return array;
            }
            while (true) {
                array.push_back(parse_value());
                skip_ws();
                if (at_end()) fail("unterminated array");
                if (text_[pos_] == ',') {
                    ++pos_;
                    continue;
                }
                if (text_[pos_] == ']') {
                    ++pos_;
                    return array;
                }
                fail("expected ',' or ']'");
            }
        }

        static void append_utf8(std::string& out, uint32_t cp) {
            if (cp <= 0x7F) {
                out.push_back(static_cast<char>(cp));
            } else if (cp <= 0x7FF) {
                out.push_back(static_cast<char>(0xC0 | (cp >> 6)));
                out.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
            } else if (cp <= 0xFFFF) {
                out.push_back(static_cast<char>(0xE0 | (cp >> 12)));
                out.push_back(static_cast<char>(0x80 | ((cp >> 6) & 0x3F)));
                out.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
            } else {
                out.push_back(static_cast<char>(0xF0 | (cp >> 18)));
                out.push_back(static_cast<char>(0x80 | ((cp >> 12) & 0x3F)));
                out.push_back(static_cast<char>(0x80 | ((cp >> 6) & 0x3F)));
                out.push_back(static_cast<char>(0x80 | (cp & 0x3F)));
            }
        }

        uint32_t parse_hex4() {
            if (pos_ + 4 > text_.size()) fail("short unicode escape");
            uint32_t value = 0;
            for (int i = 0; i < 4; ++i) {
                char c = text_[pos_++];
                value <<= 4;
                if (c >= '0' && c <= '9') value |= static_cast<uint32_t>(c - '0');
                else if (c >= 'a' && c <= 'f') value |= static_cast<uint32_t>(c - 'a' + 10);
                else if (c >= 'A' && c <= 'F') value |= static_cast<uint32_t>(c - 'A' + 10);
                else fail("invalid unicode escape");
            }
            return value;
        }

        std::string parse_string() {
            ++pos_;
            std::string out;
            while (pos_ < text_.size()) {
                char c = text_[pos_++];
                if (c == '"') return out;
                if (c != '\\') {
                    out.push_back(c);
                    continue;
                }
                if (pos_ >= text_.size()) fail("unterminated escape");
                char e = text_[pos_++];
                switch (e) {
                    case '"': out.push_back('"'); break;
                    case '\\': out.push_back('\\'); break;
                    case '/': out.push_back('/'); break;
                    case 'b': out.push_back('\b'); break;
                    case 'f': out.push_back('\f'); break;
                    case 'n': out.push_back('\n'); break;
                    case 'r': out.push_back('\r'); break;
                    case 't': out.push_back('\t'); break;
                    case 'u': {
                        uint32_t cp = parse_hex4();
                        if (cp >= 0xD800 && cp <= 0xDBFF && pos_ + 2 <= text_.size() && text_[pos_] == '\\' &&
                            text_[pos_ + 1] == 'u') {
                            pos_ += 2;
                            uint32_t low = parse_hex4();
                            if (low >= 0xDC00 && low <= 0xDFFF) {
                                cp = 0x10000 + ((cp - 0xD800) << 10) + (low - 0xDC00);
                            } else {
                                fail("invalid surrogate pair");
                            }
                        }
                        append_utf8(out, cp);
                        break;
                    }
                    default: fail("invalid escape");
                }
            }
            fail("unterminated string");
        }

        Json parse_number() {
            size_t start = pos_;
            if (text_[pos_] == '-') ++pos_;
            bool digits = false;
            while (pos_ < text_.size() && std::isdigit(static_cast<unsigned char>(text_[pos_]))) {
                ++pos_;
                digits = true;
            }
            if (!digits) fail("invalid number");
            if (pos_ < text_.size() && text_[pos_] == '.') {
                ++pos_;
                while (pos_ < text_.size() && std::isdigit(static_cast<unsigned char>(text_[pos_]))) ++pos_;
            }
            if (pos_ < text_.size() && (text_[pos_] == 'e' || text_[pos_] == 'E')) {
                ++pos_;
                if (pos_ < text_.size() && (text_[pos_] == '+' || text_[pos_] == '-')) ++pos_;
                while (pos_ < text_.size() && std::isdigit(static_cast<unsigned char>(text_[pos_]))) ++pos_;
            }
            return Json(std::stod(text_.substr(start, pos_ - start)));
        }
    };
};

}  // namespace cnl
