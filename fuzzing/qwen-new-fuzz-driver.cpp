// Coverage/execution driver for the public TideKV C ABI.
// The target is loaded at runtime; this file is not part of the reference implementation.
#include "tidekv.h"

#include <algorithm>
#include <cctype>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <limits>
#include <map>
#include <optional>
#include <set>
#include <sstream>
#include <stdexcept>
#include <string>
#include <utility>
#include <vector>

#ifdef QWEN_NEW_GCOV
extern "C" void __gcov_dump(void);
#endif

#ifdef _WIN32
#ifndef NOMINMAX
#define NOMINMAX
#endif
#include <windows.h>
#else
#include <dlfcn.h>
#endif

namespace fs = std::filesystem;
using Bytes = std::string;

namespace {

constexpr int kOk = 0;
constexpr int kNotFound = 2;
constexpr std::size_t kMaxInputBytes = 2 * 1024 * 1024;

struct Json {
    enum class Type { Null, Bool, Number, String, Array, Object } type = Type::Null;
    bool boolean = false;
    int64_t number = 0;
    std::string string;
    std::vector<Json> array;
    std::map<std::string, Json> object;

    Json() = default;
    explicit Json(std::string value) : type(Type::String), string(std::move(value)) {}
    explicit Json(int64_t value) : type(Type::Number), number(value) {}
    explicit Json(bool value) : type(Type::Bool), boolean(value) {}

    const Json &at(const std::string &key) const {
        if (type != Type::Object) throw std::runtime_error("expected JSON object");
        auto it = object.find(key);
        if (it == object.end()) throw std::runtime_error("missing JSON member: " + key);
        return it->second;
    }
    const Json *find(const std::string &key) const {
        if (type != Type::Object) return nullptr;
        auto it = object.find(key);
        return it == object.end() ? nullptr : &it->second;
    }
    std::string as_string() const {
        if (type != Type::String) throw std::runtime_error("expected JSON string");
        return string;
    }
    int64_t as_int() const {
        if (type != Type::Number) throw std::runtime_error("expected JSON integer");
        return number;
    }
    bool as_bool() const {
        if (type != Type::Bool) throw std::runtime_error("expected JSON boolean");
        return boolean;
    }
    const std::vector<Json> &as_array() const {
        if (type != Type::Array) throw std::runtime_error("expected JSON array");
        return array;
    }
};

class JsonParser {
public:
    explicit JsonParser(const Bytes &text) : text_(text) {}
    Json parse() {
        Json result = value(0);
        space();
        if (pos_ != text_.size()) error("trailing JSON content");
        return result;
    }
private:
    const Bytes &text_;
    std::size_t pos_ = 0;

    [[noreturn]] void error(const std::string &message) const {
        throw std::runtime_error(message + " at byte " + std::to_string(pos_));
    }
    void space() {
        while (pos_ < text_.size() && std::isspace(static_cast<unsigned char>(text_[pos_]))) ++pos_;
    }
    bool take(char c) {
        space();
        if (pos_ < text_.size() && text_[pos_] == c) { ++pos_; return true; }
        return false;
    }
    void literal(const char *word) {
        while (*word) {
            if (pos_ >= text_.size() || text_[pos_++] != *word++) error("invalid literal");
        }
    }
    static void append_utf8(Bytes &out, uint32_t cp) {
        if (cp <= 0x7f) out.push_back(static_cast<char>(cp));
        else if (cp <= 0x7ff) {
            out.push_back(static_cast<char>(0xc0 | (cp >> 6)));
            out.push_back(static_cast<char>(0x80 | (cp & 0x3f)));
        } else if (cp <= 0xffff) {
            out.push_back(static_cast<char>(0xe0 | (cp >> 12)));
            out.push_back(static_cast<char>(0x80 | ((cp >> 6) & 0x3f)));
            out.push_back(static_cast<char>(0x80 | (cp & 0x3f)));
        } else {
            out.push_back(static_cast<char>(0xf0 | (cp >> 18)));
            out.push_back(static_cast<char>(0x80 | ((cp >> 12) & 0x3f)));
            out.push_back(static_cast<char>(0x80 | ((cp >> 6) & 0x3f)));
            out.push_back(static_cast<char>(0x80 | (cp & 0x3f)));
        }
    }
    uint32_t hex4() {
        uint32_t value = 0;
        for (int i = 0; i < 4; ++i) {
            if (pos_ >= text_.size()) error("short Unicode escape");
            char c = text_[pos_++];
            value <<= 4;
            if (c >= '0' && c <= '9') value |= static_cast<uint32_t>(c - '0');
            else if (c >= 'a' && c <= 'f') value |= static_cast<uint32_t>(c - 'a' + 10);
            else if (c >= 'A' && c <= 'F') value |= static_cast<uint32_t>(c - 'A' + 10);
            else error("invalid Unicode escape");
        }
        return value;
    }
    Bytes string_value() {
        if (!take('"')) error("expected string");
        Bytes out;
        while (pos_ < text_.size()) {
            unsigned char c = static_cast<unsigned char>(text_[pos_++]);
            if (c == '"') return out;
            if (c < 0x20) error("control byte in string");
            if (c != '\\') { out.push_back(static_cast<char>(c)); continue; }
            if (pos_ >= text_.size()) error("short escape");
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
                uint32_t cp = hex4();
                if (cp >= 0xd800 && cp <= 0xdbff) {
                    if (pos_ + 2 > text_.size() || text_[pos_] != '\\' || text_[pos_ + 1] != 'u')
                        error("unpaired high surrogate");
                    pos_ += 2;
                    uint32_t low = hex4();
                    if (low < 0xdc00 || low > 0xdfff) error("invalid low surrogate");
                    cp = 0x10000 + ((cp - 0xd800) << 10) + (low - 0xdc00);
                } else if (cp >= 0xdc00 && cp <= 0xdfff) error("unpaired low surrogate");
                append_utf8(out, cp);
                break;
            }
            default: error("unknown escape");
            }
        }
        error("unterminated string");
    }
    Json value(unsigned depth) {
        if (depth > 64) error("JSON nesting too deep");
        space();
        if (pos_ >= text_.size()) error("unexpected end of JSON");
        char c = text_[pos_];
        if (c == '"') return Json(string_value());
        if (c == '{') {
            ++pos_;
            Json out; out.type = Json::Type::Object;
            if (take('}')) return out;
            do {
                Bytes key = string_value();
                if (!take(':')) error("expected colon");
                out.object[key] = value(depth + 1);
            } while (take(','));
            if (!take('}')) error("expected object end");
            return out;
        }
        if (c == '[') {
            ++pos_;
            Json out; out.type = Json::Type::Array;
            if (take(']')) return out;
            do { out.array.push_back(value(depth + 1)); } while (take(','));
            if (!take(']')) error("expected array end");
            return out;
        }
        if (c == 't') { literal("true"); return Json(true); }
        if (c == 'f') { literal("false"); return Json(false); }
        if (c == 'n') { literal("null"); return Json(); }
        if (c == '-' || std::isdigit(static_cast<unsigned char>(c))) {
            std::size_t start = pos_;
            if (text_[pos_] == '-') ++pos_;
            if (pos_ >= text_.size() || !std::isdigit(static_cast<unsigned char>(text_[pos_]))) error("invalid number");
            while (pos_ < text_.size() && std::isdigit(static_cast<unsigned char>(text_[pos_]))) ++pos_;
            if (pos_ < text_.size() && (text_[pos_] == '.' || text_[pos_] == 'e' || text_[pos_] == 'E'))
                error("only integer JSON numbers are supported");
            try { return Json(static_cast<int64_t>(std::stoll(text_.substr(start, pos_ - start)))); }
            catch (...) { error("integer out of range"); }
        }
        error("unexpected JSON token");
    }
};

Bytes read_binary(const fs::path &path) {
    std::ifstream in(path, std::ios::binary | std::ios::ate);
    if (!in) throw std::runtime_error("cannot open file: " + path.string());
    std::streamoff size = in.tellg();
    if (size < 0 || static_cast<uint64_t>(size) > kMaxInputBytes) throw std::runtime_error("file too large: " + path.string());
    Bytes out(static_cast<std::size_t>(size), '\0');
    in.seekg(0);
    if (!out.empty()) in.read(out.data(), static_cast<std::streamsize>(out.size()));
    if (!in) throw std::runtime_error("cannot read file: " + path.string());
    return out;
}

Json read_json(const fs::path &path) {
    Bytes data = read_binary(path);
    try { return JsonParser(data).parse(); }
    catch (const std::exception &e) { throw std::runtime_error(std::string("invalid JSON: ") + e.what()); }
}

void write_text(const fs::path &path, const Bytes &text) {
    std::ofstream out(path, std::ios::binary | std::ios::trunc);
    if (!out) throw std::runtime_error("cannot create output: " + path.string());
    out.write(text.data(), static_cast<std::streamsize>(text.size()));
    out.close();
    if (!out) throw std::runtime_error("cannot finish output: " + path.string());
}

void atomic_write(const fs::path &path, const Bytes &text) {
    fs::path tmp = path; tmp += ".tmp";
    write_text(tmp, text);
    std::error_code ec;
    fs::remove(path, ec);
    ec.clear();
    fs::rename(tmp, path, ec);
    if (ec) throw std::runtime_error("cannot rename output: " + ec.message());
}

int hex_digit(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}

Bytes from_hex(const std::string &text) {
    if (text.size() % 2) throw std::runtime_error("hex string has odd length");
    Bytes out; out.reserve(text.size() / 2);
    for (std::size_t i = 0; i < text.size(); i += 2) {
        int hi = hex_digit(text[i]), lo = hex_digit(text[i + 1]);
        if (hi < 0 || lo < 0) throw std::runtime_error("invalid hex string");
        out.push_back(static_cast<char>((hi << 4) | lo));
    }
    return out;
}

std::string to_hex(const Bytes &data) {
    static const char digits[] = "0123456789abcdef";
    std::string out; out.reserve(data.size() * 2);
    for (unsigned char c : data) { out.push_back(digits[c >> 4]); out.push_back(digits[c & 15]); }
    return out;
}

struct ByteLess {
    bool operator()(const Bytes &a, const Bytes &b) const noexcept {
        const std::size_t n = std::min(a.size(), b.size());
        for (std::size_t i = 0; i < n; ++i) {
            auto ac = static_cast<unsigned char>(a[i]);
            auto bc = static_cast<unsigned char>(b[i]);
            if (ac != bc) return ac < bc;
        }
        return a.size() < b.size();
    }
};

struct Entry {
    Bytes value;
    bool deleted = false;
    uint64_t seqno = 0;
};
using State = std::map<Bytes, Entry, ByteLess>;

std::string json_escape(const std::string &text) {
    std::string out = "\"";
    static const char digits[] = "0123456789abcdef";
    for (unsigned char c : text) {
        switch (c) {
        case '"': out += "\\\""; break;
        case '\\': out += "\\\\"; break;
        case '\n': out += "\\n"; break;
        case '\r': out += "\\r"; break;
        case '\t': out += "\\t"; break;
        default:
            if (c < 0x20) {
                out += "\\u00";
                out.push_back(digits[c >> 4]); out.push_back(digits[c & 15]);
            } else out.push_back(static_cast<char>(c));
        }
    }
    out.push_back('"');
    return out;
}

struct Api {
#ifdef _WIN32
    HMODULE library = nullptr;
#else
    void *library = nullptr;
#endif
    uint32_t (*abi_version)() = nullptr;
    void (*options_default)(tidekv_options *) = nullptr;
    const char *(*strerror)(int) = nullptr;
    tidekv *(*open)(const char *, const tidekv_options *) = nullptr;
    void (*close)(tidekv *) = nullptr;
    int (*put)(tidekv *, const void *, uint32_t, const void *, uint32_t, int) = nullptr;
    int (*get)(tidekv *, const void *, uint32_t, void **, uint32_t *) = nullptr;
    int (*remove)(tidekv *, const void *, uint32_t, int) = nullptr;
    int (*flush)(tidekv *) = nullptr;
    int (*scan)(tidekv *, const void *, uint32_t, const void *, uint32_t, tidekv_iter **) = nullptr;
    int (*next)(tidekv_iter *, void **, uint32_t *, void **, uint32_t *) = nullptr;
    void (*destroy)(tidekv_iter *) = nullptr;
    void (*free_memory)(void *) = nullptr;
    int (*diagnostics)(tidekv *, void *, size_t) = nullptr;
    std::string error;

    ~Api() {
#ifdef _WIN32
        if (library) FreeLibrary(library);
#else
        if (library) dlclose(library);
#endif
    }

    template <typename T> bool symbol(T &slot, const char *name) {
#ifdef _WIN32
        FARPROC address = GetProcAddress(library, name);
        if (!address) { error = std::string("missing export: ") + name; return false; }
        slot = reinterpret_cast<T>(address);
#else
        void *address = dlsym(library, name);
        if (!address) { error = std::string("missing export: ") + name + ": " + dlerror(); return false; }
        slot = reinterpret_cast<T>(address);
#endif
        return true;
    }

    bool load(const fs::path &path) {
#ifdef _WIN32
        const std::string utf8 = path.u8string();
        int size = MultiByteToWideChar(CP_UTF8, 0, utf8.data(), static_cast<int>(utf8.size()), nullptr, 0);
        std::wstring wide(static_cast<std::size_t>(size), L'\0');
        if (size) MultiByteToWideChar(CP_UTF8, 0, utf8.data(), static_cast<int>(utf8.size()), wide.data(), size);
        library = LoadLibraryW(wide.c_str());
        if (!library) { error = "LoadLibraryW failed with error " + std::to_string(GetLastError()); return false; }
#else
        library = dlopen(path.c_str(), RTLD_NOW | RTLD_LOCAL);
        if (!library) { error = std::string("dlopen failed: ") + dlerror(); return false; }
#endif
        return symbol(abi_version, "tidekv_abi_version") && symbol(options_default, "tidekv_options_default") &&
               symbol(strerror, "tidekv_strerror") && symbol(open, "tidekv_open") && symbol(close, "tidekv_close") &&
               symbol(put, "tidekv_put") && symbol(get, "tidekv_get") && symbol(remove, "tidekv_delete") &&
               symbol(flush, "tidekv_flush") && symbol(scan, "tidekv_scan") && symbol(next, "tidekv_iter_next") &&
               symbol(destroy, "tidekv_iter_destroy") && symbol(free_memory, "tidekv_free") &&
               symbol(diagnostics, "tidekv_recovery_diagnostics");
    }
};

struct Observation {
    std::vector<std::pair<Bytes, Bytes>> rows;
};

struct Runner {
    Api api;
    fs::path db_path;
    tidekv *db = nullptr;
    State state;
    uint64_t mutation_count = 0;
    uint64_t operation_count = 0;
    uint64_t reopen_count = 0;
    uint64_t file_op_count = 0;
    bool all_writes_synced = true;
    bool exact_state_expected_ = true;
    bool state_loss_possible_ = false;
    std::string first_failure;
    std::string detail;
    std::optional<Json> diagnostics;

    ~Runner() { if (db) api.close(db); }

    bool open_db() {
        if (db) { api.close(db); db = nullptr; }
        tidekv_options options{};
        api.options_default(&options);
        if (options.abi_version != api.abi_version()) return fail("ABI_VERSION_MISMATCH", "options/header ABI differs from library");
        std::error_code ec;
        fs::create_directories(db_path, ec);
        if (ec) return fail("DB_CREATE_DIRECTORY", ec.message());
        const std::string native = db_path.string();
        db = api.open(native.c_str(), &options);
        if (!db) return fail("DB_OPEN_NULL", "tidekv_open returned null");
        return true;
    }

    bool fail(const std::string &invariant, const std::string &message) {
        if (first_failure.empty()) { first_failure = invariant; detail = message; }
        return false;
    }

    static const char *kind(const Json &op) {
        const Json &value = op.at("op");
        return value.type == Json::Type::String ? value.string.c_str() : "";
    }

    static Bytes field_bytes(const Json &op, const char *name) {
        const Json *field = op.find(name);
        return field ? from_hex(field->as_string()) : Bytes();
    }

    bool apply_write(const Json &op) {
        Bytes key = field_bytes(op, "key");
        bool is_put = std::string(kind(op)) == "put";
        Bytes value = is_put ? field_bytes(op, "value") : Bytes();
        int sync = op.find("sync") ? static_cast<int>(op.at("sync").as_int()) : 1;
        if (sync != 0 && sync != 1) return fail("INVALID_SYNC_FLAG", "sync must be 0 or 1");
        int rc = is_put ? api.put(db, key.empty() ? nullptr : key.data(), static_cast<uint32_t>(key.size()),
                                 value.empty() ? nullptr : value.data(), static_cast<uint32_t>(value.size()), sync)
                        : api.remove(db, key.empty() ? nullptr : key.data(), static_cast<uint32_t>(key.size()), sync);
        if (rc != kOk) return fail(is_put ? "PUT_STATUS" : "DELETE_STATUS",
                                   std::string(api.strerror(rc)) + " (status " + std::to_string(rc) + ")");
        ++mutation_count;
        all_writes_synced = all_writes_synced && sync == 1;
        state[key] = Entry{value, !is_put, mutation_count};
        return true;
    }

    bool verify_get(const Bytes &key) const {
        void *ptr = nullptr; uint32_t len = 0;
        int rc = api.get(db, key.empty() ? nullptr : key.data(), static_cast<uint32_t>(key.size()), &ptr, &len);
        auto it = state.find(key);
        bool expected_found = it != state.end() && !it->second.deleted;
        if (!expected_found) {
            if (rc != kNotFound) {
                if (ptr) api.free_memory(ptr);
                return const_cast<Runner *>(this)->fail("GET_EXPECTED_NOT_FOUND", "status=" + std::to_string(rc));
            }
            return true;
        }
        if (rc == kNotFound && !exact_state_expected_) return true;
        if (rc != kOk) {
            if (ptr) api.free_memory(ptr);
            return const_cast<Runner *>(this)->fail("GET_STATUS", "status=" + std::to_string(rc));
        }
        bool equal = len == it->second.value.size() &&
                     (len == 0 || std::memcmp(ptr, it->second.value.data(), len) == 0);
        api.free_memory(ptr);
        return equal || const_cast<Runner *>(this)->fail("GET_VALUE_MISMATCH", "key=" + to_hex(key));
    }

    bool scan_rows(const Bytes &lower, const Bytes &upper, Observation &out) const {
        tidekv_iter *iter = nullptr;
        int rc = api.scan(db, lower.empty() ? nullptr : lower.data(), static_cast<uint32_t>(lower.size()),
                          upper.empty() ? nullptr : upper.data(), static_cast<uint32_t>(upper.size()), &iter);
        if (rc != kOk || !iter) return const_cast<Runner *>(this)->fail("SCAN_STATUS", "status=" + std::to_string(rc));
        bool ok = true;
        for (;;) {
            void *key_ptr = nullptr, *value_ptr = nullptr; uint32_t key_len = 0, value_len = 0;
            rc = api.next(iter, &key_ptr, &key_len, &value_ptr, &value_len);
            if (rc == kNotFound) break;
            if (rc != kOk) { ok = const_cast<Runner *>(this)->fail("ITER_NEXT_STATUS", "status=" + std::to_string(rc)); break; }
            if (!key_ptr || !value_ptr) { ok = const_cast<Runner *>(this)->fail("ITER_NULL_BUFFER", "nonempty status returned a null buffer"); }
            else {
                Bytes key(static_cast<const char *>(key_ptr), key_len);
                Bytes value(static_cast<const char *>(value_ptr), value_len);
                out.rows.emplace_back(std::move(key), std::move(value));
            }
            if (key_ptr) api.free_memory(key_ptr);
            if (value_ptr) api.free_memory(value_ptr);
            if (!ok) break;
            if (out.rows.size() > 100000) { ok = const_cast<Runner *>(this)->fail("ITER_ROW_LIMIT", "iterator exceeded 100000 rows"); break; }
        }
        api.destroy(iter);
        return ok;
    }

    bool verify_state(bool exact) const {
        Observation observed;
        if (!scan_rows(Bytes(), Bytes(), observed)) return false;
        ByteLess less;
        for (std::size_t i = 1; i < observed.rows.size(); ++i) {
            if (!less(observed.rows[i - 1].first, observed.rows[i].first))
                return const_cast<Runner *>(this)->fail("RECOVERY_SCAN_ORDER_OR_DUPLICATE", "full scan is not strictly byte ordered");
        }
        std::size_t oi = 0, si = 0;
        while (oi < observed.rows.size() || si < state.size()) {
            bool has_observed = oi < observed.rows.size();
            bool has_expected = si < state.size();
            const Bytes *okey = has_observed ? &observed.rows[oi].first : nullptr;
            auto it = has_expected ? state.begin() : state.end();
            if (has_expected) std::advance(it, static_cast<std::ptrdiff_t>(si));
            const Bytes *skey = has_expected ? &it->first : nullptr;
            int cmp = !has_observed ? 1 : (!has_expected ? -1 : (less(*okey, *skey) ? -1 : (less(*skey, *okey) ? 1 : 0)));
            if (cmp < 0) return const_cast<Runner *>(this)->fail("RECOVERY_UNKNOWN_KEY", "key=" + to_hex(*okey));
            if (cmp == 0) {
                if (it->second.deleted) return const_cast<Runner *>(this)->fail("RECOVERY_TOMBSTONE_RESURRECTED", "key=" + to_hex(*skey));
                if (observed.rows[oi].second != it->second.value)
                    return const_cast<Runner *>(this)->fail("RECOVERY_VALUE_MISMATCH", "key=" + to_hex(*skey));
                ++oi; ++si;
            } else {
                if (exact && !it->second.deleted)
                    return const_cast<Runner *>(this)->fail("RECOVERY_MISSING_ACKNOWLEDGED_KEY", "key=" + to_hex(*skey));
                ++si;
            }
        }
        return true;
    }

    bool verify_scan(const Json &op) {
        Bytes lower = field_bytes(op, "lower"), upper = field_bytes(op, "upper");
        Observation observed;
        if (!scan_rows(lower, upper, observed)) return false;
        std::vector<std::pair<Bytes, Bytes>> expected;
        ByteLess less;
        for (const auto &item : state) {
            if (item.second.deleted) continue;
            if (!lower.empty() && less(item.first, lower)) continue;
            if (!upper.empty() && !less(item.first, upper)) continue;
            expected.emplace_back(item.first, item.second.value);
        }
        if (observed.rows != expected) {
            if (exact_state_expected_) return fail("SCAN_VALUE_MISMATCH", "bounded scan differs from bytewise model");
            ByteLess less;
            for (std::size_t i = 0; i < observed.rows.size(); ++i) {
                if (i && !less(observed.rows[i - 1].first, observed.rows[i].first))
                    return fail("RECOVERY_SCAN_ORDER_OR_DUPLICATE", "safety scan is not strictly ordered");
                auto it = state.find(observed.rows[i].first);
                if (it == state.end()) return fail("RECOVERY_UNKNOWN_KEY", "key=" + to_hex(observed.rows[i].first));
                if (it->second.deleted) return fail("RECOVERY_TOMBSTONE_RESURRECTED", "key=" + to_hex(observed.rows[i].first));
                if (it->second.value != observed.rows[i].second)
                    return fail("RECOVERY_VALUE_MISMATCH", "key=" + to_hex(observed.rows[i].first));
            }
        }
        return true;
    }

    bool read_diagnostics() {
        std::vector<char> buffer(4096);
        for (;;) {
            int rc = api.diagnostics(db, buffer.data(), buffer.size());
            if (rc == kOk) {
                try {
                    Bytes text(buffer.data());
                    diagnostics = JsonParser(text).parse();
                    Json available = diagnostics->at("available");
                    if (!available.as_bool()) return fail("DIAGNOSTICS_UNAVAILABLE", "available was false");
                    return true;
                } catch (const std::exception &e) { return fail("DIAGNOSTICS_INVALID_JSON", e.what()); }
            }
            if (rc != TIDEKV_ERR_INVALID_ARGUMENT || buffer.size() >= 16 * 1024 * 1024)
                return fail("DIAGNOSTICS_STATUS", "status=" + std::to_string(rc));
            buffer.resize(buffer.size() * 2);
        }
    }

    static fs::path resolve_file(const fs::path &db, const std::string &name) {
        fs::path result;
        if (name == "@WAL") result = db / "tidekv.wal";
        else if (name == "@MANIFEST_A") result = db / "MANIFEST.A";
        else if (name == "@MANIFEST_B") result = db / "MANIFEST.B";
        else if (name == "@NEWEST_SST" || name == "@OLDEST_SST") {
            std::vector<fs::path> candidates;
            std::error_code ec;
            for (const auto &entry : fs::directory_iterator(db, ec)) {
                std::string file = entry.path().filename().string();
                if (file.size() >= 4 && file.compare(file.size() - 4, 4, ".sst") == 0 &&
                    file.rfind("flush-", 0) == 0) candidates.push_back(entry.path());
            }
            if (ec || candidates.empty()) throw std::runtime_error("cannot select SST: " + name);
            std::sort(candidates.begin(), candidates.end());
            result = name == "@NEWEST_SST" ? candidates.back() : candidates.front();
        } else {
            fs::path candidate(name);
            if (candidate.is_absolute() || candidate.has_parent_path()) throw std::runtime_error("file_ops path must be a basename or @ token");
            result = db / candidate;
        }
        if (result.filename().string().find("..") != std::string::npos) throw std::runtime_error("unsafe file_ops basename");
        return result;
    }

    bool apply_file_ops(const std::vector<Json> &ops, int64_t before_reopen, bool &wal_mutated) {
        for (const Json &op : ops) {
            if (op.at("before_reopen").as_int() != before_reopen) continue;
            ++file_op_count;
            try {
                std::string name = op.at("path").as_string();
                fs::path path = resolve_file(db_path, name);
                if (!fs::is_regular_file(path)) return fail("FILE_OP_MISSING", path.filename().string());
                Bytes data = read_binary(path);
                std::string action = op.at("action").as_string();
                if (action == "bitflip") {
                    if (data.empty()) return fail("FILE_OP_EMPTY", "cannot bitflip an empty file");
                    int64_t offset = op.find("offset") ? op.at("offset").as_int() : 0;
                    if (offset < 0) offset = static_cast<int64_t>(data.size()) + offset;
                    if (offset < 0 || static_cast<uint64_t>(offset) >= data.size()) return fail("FILE_OP_OFFSET", "offset outside file");
                    Bytes mask = op.find("mask") ? from_hex(op.at("mask").as_string()) : Bytes(1, '\1');
                    if (mask.empty() || mask.size() > 4) return fail("FILE_OP_MASK", "mask must contain 1..4 bytes");
                    for (std::size_t i = 0; i < mask.size() && static_cast<uint64_t>(offset) + i < data.size(); ++i)
                        data[static_cast<std::size_t>(offset) + i] ^= mask[i];
                } else if (action == "truncate") {
                    std::size_t length = data.size();
                    if (const Json *v = op.find("length")) {
                        int64_t requested = v->as_int();
                        if (requested < 0) return fail("FILE_OP_LENGTH", "negative truncate length");
                        length = std::min<uint64_t>(static_cast<uint64_t>(requested), data.size());
                    } else if (const Json *v = op.find("remove")) {
                        int64_t remove = v->as_int();
                        if (remove < 0) return fail("FILE_OP_LENGTH", "negative truncate remove");
                        length = static_cast<std::size_t>(std::max<int64_t>(0, static_cast<int64_t>(data.size()) - remove));
                    }
                    data.resize(length);
                } else if (action == "append") {
                    Bytes suffix = from_hex(op.at("data").as_string());
                    if (data.size() + suffix.size() > kMaxInputBytes) return fail("FILE_OP_SIZE", "mutated file exceeds driver limit");
                    data += suffix;
                } else if (action == "replace") {
                    data = from_hex(op.at("data").as_string());
                } else return fail("FILE_OP_ACTION", "unsupported file action: " + action);
                write_text(path, data);
                if (path.filename() == "tidekv.wal") wal_mutated = true;
            } catch (const std::exception &e) { return fail("FILE_OP_INVALID", e.what()); }
        }
        return true;
    }

    bool run_ops(const Json &input, std::optional<int64_t> crash_after, const fs::path &expected_path) {
        const auto &ops = input.at("ops").as_array();
        if (ops.size() > 10000) return fail("OP_COUNT_LIMIT", "more than 10000 operations");
        std::vector<Json> file_ops;
        if (const Json *files = input.find("file_ops")) file_ops = files->as_array();
        if (file_ops.size() > 1000) return fail("FILE_OP_COUNT_LIMIT", "more than 1000 file operations");
        if (!open_db()) return false;
        int64_t reopen_index = 0;
        for (const Json &op : ops) {
            ++operation_count;
            std::string kind = Runner::kind(op);
            bool ok = false;
            if (kind == "put" || kind == "delete") {
                int sync = op.find("sync") ? static_cast<int>(op.at("sync").as_int()) : 1;
                if (crash_after && sync != 1) return fail("CRASH_UNSYNCED_WRITE", "controlled crash workloads require sync=1 for every mutation");
                ok = apply_write(op);
                if (ok && crash_after && mutation_count == static_cast<uint64_t>(*crash_after)) {
                    if (!write_model(expected_path)) return false;
                    write_result(expected_path.parent_path() / "qwen-new-intentional-crash-result.json", "crash");
#ifdef QWEN_NEW_GCOV
                    __gcov_dump();
#endif
                    std::_Exit(86);
                }
            } else if (kind == "flush") {
                int rc = api.flush(db);
                ok = rc == kOk || fail("FLUSH_STATUS", "status=" + std::to_string(rc) + " " + api.strerror(rc));
            } else if (kind == "get") {
                ok = verify_get(field_bytes(op, "key"));
            } else if (kind == "scan") {
                ok = verify_scan(op);
            } else if (kind == "reopen") {
                if (db) { api.close(db); db = nullptr; }
                bool wal_mutated = false;
                ok = apply_file_ops(file_ops, reopen_index, wal_mutated);
                state_loss_possible_ = state_loss_possible_ || wal_mutated;
                ++reopen_index;
                if (ok) ok = open_db();
                exact_state_expected_ = !state_loss_possible_;
                if (ok) ok = verify_state(exact_state_expected_);
                if (ok) ok = read_diagnostics();
            } else return fail("UNSUPPORTED_OPERATION", kind);
            if (!ok) return false;
        }
        if (crash_after) return fail("CRASH_POINT_OUT_OF_RANGE", "fewer mutations than --crash-after");
        return true;
    }

    bool write_model(const fs::path &path) const {
        std::ostringstream out;
        out << "{\"mutations\":" << mutation_count << ",\"all_writes_synced\":"
            << (all_writes_synced ? "true" : "false") << ",\"keys\":[";
        bool first = true;
        for (const auto &item : state) {
            if (!first) out << ',';
            first = false;
            out << "{\"key\":\"" << to_hex(item.first) << "\",\"value\":";
            if (item.second.deleted) out << "null";
            else out << '"' << to_hex(item.second.value) << '"';
            out << ",\"seqno\":" << item.second.seqno << '}';
        }
        out << "]}";
        try { atomic_write(path, out.str()); return true; }
        catch (const std::exception &e) { return const_cast<Runner *>(this)->fail("EXPECTED_STATE_WRITE", e.what()); }
    }

    bool load_model(const fs::path &path) {
        try {
            Json model = read_json(path);
            state.clear();
            for (const Json &item : model.at("keys").as_array()) {
                Bytes key = from_hex(item.at("key").as_string());
                Entry entry;
                const Json &value = item.at("value");
                entry.deleted = value.type == Json::Type::Null;
                if (!entry.deleted) entry.value = from_hex(value.as_string());
                entry.seqno = static_cast<uint64_t>(item.at("seqno").as_int());
                state[key] = entry;
            }
            mutation_count = static_cast<uint64_t>(model.at("mutations").as_int());
            all_writes_synced = model.at("all_writes_synced").as_bool();
            return true;
        } catch (const std::exception &e) { return fail("EXPECTED_STATE_READ", e.what()); }
    }

    bool recover(const Json &input, const fs::path &expected_path) {
        if (!load_model(expected_path)) return false;
        bool wal_mutated = false;
        if (const Json *files = input.find("file_ops")) {
            for (const Json &op : files->as_array()) {
                fs::path path = resolve_file(db_path, op.at("path").as_string());
                if (path.filename() == "tidekv.wal") wal_mutated = true;
            }
        }
        if (!open_db()) return false;
        ++reopen_count;
        exact_state_expected_ = !wal_mutated;
        if (!verify_state(exact_state_expected_)) return false;
        if (!read_diagnostics()) return false;
        return true;
    }

    Bytes result_json(const std::string &mode) const {
        std::ostringstream out;
        out << "{\"status\":" << json_escape(first_failure.empty() ? "ok" : "oracle_mismatch")
            << ",\"mode\":" << json_escape(mode)
            << ",\"mutations\":" << mutation_count << ",\"operations\":" << operation_count
            << ",\"reopens\":" << reopen_count << ",\"file_ops\":" << file_op_count
            << ",\"exact_state_expected\":" << (exact_state_expected_ ? "true" : "false")
            << ",\"first_failure_invariant\":";
        if (first_failure.empty()) out << "null"; else out << json_escape(first_failure);
        out << ",\"detail\":" << json_escape(detail) << ",\"scan_entries\":" << state.size();
        if (diagnostics) {
            // Diagnostics are valid reference JSON and contain no raw arbitrary strings except base64.
            std::vector<char> buffer(16 * 1024 * 1024);
            if (api.diagnostics(db, buffer.data(), buffer.size()) == kOk)
                out << ",\"diagnostics\":" << Bytes(buffer.data());
        }
        out << '}';
        return out.str();
    }

    void write_result(const fs::path &path, const std::string &mode) const {
        write_text(path, result_json(mode));
    }
};

std::optional<std::string> argument(int argc, char **argv, const std::string &name) {
    for (int i = 1; i + 1 < argc; ++i) if (std::string(argv[i]) == name) return std::string(argv[i + 1]);
    return std::nullopt;
}

bool has_argument(int argc, char **argv, const std::string &name) {
    for (int i = 1; i < argc; ++i) if (std::string(argv[i]) == name) return true;
    return false;
}

} // namespace

int main(int argc, char **argv) {
    Runner runner;
    try {
        auto lib = argument(argc, argv, "--lib");
        auto input_path = argument(argc, argv, "--input");
        auto db_path = argument(argc, argv, "--db");
        auto output_path = argument(argc, argv, "--output");
        auto mode = argument(argc, argv, "--mode");
        auto expected_path = argument(argc, argv, "--expected");
        auto crash_text = argument(argc, argv, "--crash-after");
        if (!lib || !input_path || !db_path || !output_path || !mode)
            throw std::runtime_error("required: --lib --input --db --output --mode");
        if (*mode != "execute" && *mode != "recover" && *mode != "crash")
            throw std::runtime_error("mode must be execute, recover, or crash");
        if (!runner.api.load(fs::u8path(*lib))) throw std::runtime_error(runner.api.error);
        if (runner.api.abi_version() != 1)
            throw std::runtime_error("unexpected TideKV ABI version");
        runner.db_path = fs::u8path(*db_path);
        fs::path output = fs::u8path(*output_path);
        Json input = read_json(fs::u8path(*input_path));
        if (*mode == "recover") {
            if (!expected_path) throw std::runtime_error("recover requires --expected");
            if (!runner.recover(input, fs::u8path(*expected_path))) {
                runner.write_result(output, *mode);
                return 71;
            }
        } else {
            if (!expected_path) throw std::runtime_error("execute/crash requires --expected");
            std::optional<int64_t> crash_after;
            if (*mode == "crash") {
                if (!crash_text) throw std::runtime_error("crash requires --crash-after");
                crash_after = std::stoll(*crash_text);
                if (*crash_after <= 0) throw std::runtime_error("--crash-after must be positive");
            }
            if (!runner.run_ops(input, crash_after, fs::u8path(*expected_path))) {
                runner.write_result(output, *mode);
                return 71;
            }
            if (!runner.write_model(fs::u8path(*expected_path))) {
                runner.write_result(output, *mode);
                return 71;
            }
            if (!runner.read_diagnostics()) {
                runner.write_result(output, *mode);
                return 71;
            }
        }
        runner.write_result(output, *mode);
        return 0;
    } catch (const std::exception &e) {
        std::cerr << "qwen-new-fuzz-driver: " << e.what() << '\n';
        try {
            if (auto output = argument(argc, argv, "--output")) {
                Bytes text = "{\"status\":\"oracle_mismatch\",\"first_failure_invariant\":\"DRIVER_EXCEPTION\",\"detail\":" +
                             json_escape(e.what()) + "}";
                write_text(fs::u8path(*output), text);
            }
        } catch (...) {}
        return 72;
    }
}
