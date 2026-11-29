// Minimal handwritten TideKV reference implementation (C++17, C ABI).
//
// On-disk formats (all integers little-endian; CRC32C uses polynomial 0x82f63b78):
//   WAL tidekv.wal:
//     u64 seqno, u32 key_len, u32 val_len, key[], value[], u32 crc.
//     CRC covers the first 16 + key + value bytes. val_len=UINT32_MAX is a
//     tombstone and has no value bytes. Recovery stops at the first bad record.
//   SST <name>.sst (published from <name>.sst.tmp):
//     Header: magic[8]="TIDESS1\0", u32 version=1, u64 count, u64 payload_len,
//             u32 payload_crc (28-byte header).
//     Payload: repeated u64 seqno, u32 key_len, u32 val_len, key[], value[].
//     Footer: magic[8]="TIDEFTR1", u64 file_len, u32 payload_crc,
//             u32 header_crc, u32 reserved=0, u32 footer_crc.
//     Footer CRC covers its first 28 bytes; exact length and all CRCs are checked.
//   MANIFEST.A / MANIFEST.B:
//     Header: magic[8]="TIDEMF1\0", u64 version, u64 flush_watermark,
//             u64 max_seqno, u32 count, u32 payload_len, u32 header_crc,
//             u32 reserved=0 (48 bytes; header_crc covers the first 40 bytes).
//     Payload: repeated u32 name_len, UTF-8/ASCII SST basename[].
//     Trailer: magic[8]="TIDEMFE1", u32 crc, u32 reserved=0. CRC covers the
//     first 44 header bytes, payload, and trailer reserved bytes. The valid
//     manifest with the greatest version wins; equal initial versions prefer A.
//
// This intentionally small reference retains the complete WAL and writes a
// cumulative snapshot on explicit flush. It has no background flush, compaction,
// Bloom filter, WAL rolling, or concurrent-writer batching. Calls are serialized
// for safety, but multi-process access is unsupported. Windows cannot portably
// fsync a directory; the directory FlushFileBuffers attempt treats unsupported
// directory handles as a no-op, while file fsync remains mandatory.

#include "tidekv.h"

#include <algorithm>
#include <array>
#include <cerrno>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <fstream>
#include <limits>
#include <map>
#include <mutex>
#include <new>
#include <optional>
#include <string>
#include <utility>
#include <vector>

#ifdef _WIN32
#include <windows.h>
#include <io.h>
#else
#include <fcntl.h>
#include <unistd.h>
#endif

namespace {

constexpr uint32_t kUnused = std::numeric_limits<uint32_t>::max();
constexpr uint64_t kMaxRecordBytes = 64ull * 1024 * 1024;
constexpr uint32_t kSstVersion = 1;
constexpr std::size_t kSstHeaderSize = 32;
constexpr std::size_t kSstFooterSize = 32;
constexpr std::size_t kManifestHeaderSize = 48;
constexpr std::size_t kManifestTrailerSize = 16;

#ifdef _WIN32
#define TIDEKV_EXPORT __declspec(dllexport)
#else
#define TIDEKV_EXPORT __attribute__((visibility("default")))
#endif

using Bytes = std::string;

Bytes byte_string(const void *p, uint32_t n) {
    return n ? Bytes(static_cast<const char *>(p), n) : Bytes();
}

struct ByteLess {
    bool operator()(const Bytes &a, const Bytes &b) const noexcept {
        const std::size_t n = std::min(a.size(), b.size());
        for (std::size_t i = 0; i < n; ++i) {
            const auto ac = static_cast<unsigned char>(a[i]);
            const auto bc = static_cast<unsigned char>(b[i]);
            if (ac != bc) return ac < bc;
        }
        return a.size() < b.size();
    }
};

struct Record {
    uint64_t seqno = 0;
    Bytes key;
    Bytes value;
    bool deleted = false;
};

struct Entry {
    uint64_t seqno = 0;
    Bytes value;
    bool deleted = false;
};

using State = std::map<Bytes, Entry, ByteLess>;

void put32(Bytes &out, uint32_t v) {
    for (unsigned i = 0; i < 4; ++i) out.push_back(static_cast<char>((v >> (8 * i)) & 0xff));
}

void put64(Bytes &out, uint64_t v) {
    for (unsigned i = 0; i < 8; ++i) out.push_back(static_cast<char>((v >> (8 * i)) & 0xff));
}

class Reader {
public:
    Reader(const uint8_t *data, std::size_t size) : data_(data), size_(size) {}
    std::size_t remaining() const { return size_ - pos_; }
    bool take(std::size_t n, const uint8_t *&p) {
        if (n > remaining()) return false;
        p = data_ + pos_;
        pos_ += n;
        return true;
    }
    bool u32(uint32_t &v) {
        const uint8_t *p;
        if (!take(4, p)) return false;
        v = static_cast<uint32_t>(p[0]) |
            (static_cast<uint32_t>(p[1]) << 8) |
            (static_cast<uint32_t>(p[2]) << 16) |
            (static_cast<uint32_t>(p[3]) << 24);
        return true;
    }
    bool u64(uint64_t &v) {
        const uint8_t *p;
        if (!take(8, p)) return false;
        v = 0;
        for (unsigned i = 0; i < 8; ++i) v |= static_cast<uint64_t>(p[i]) << (8 * i);
        return true;
    }
private:
    const uint8_t *data_;
    std::size_t size_;
    std::size_t pos_ = 0;
};

uint32_t crc32c(const uint8_t *data, std::size_t size) {
    static const std::array<uint32_t, 256> table = [] {
        std::array<uint32_t, 256> t{};
        for (uint32_t i = 0; i < 256; ++i) {
            uint32_t c = i;
            for (unsigned j = 0; j < 8; ++j) c = (c >> 1) ^ ((c & 1) ? 0x82f63b78u : 0u);
            t[i] = c;
        }
        return t;
    }();
    uint32_t c = 0xffffffffu;
    for (std::size_t i = 0; i < size; ++i) c = table[(c ^ data[i]) & 0xff] ^ (c >> 8);
    return c ^ 0xffffffffu;
}

uint32_t crc32c(const Bytes &s) {
    return crc32c(reinterpret_cast<const uint8_t *>(s.data()), s.size());
}

bool read_file(const std::filesystem::path &path, Bytes &out) {
    std::ifstream in(path, std::ios::binary | std::ios::ate);
    if (!in) return false;
    const std::streamoff end = in.tellg();
    if (end < 0 || static_cast<uint64_t>(end) > std::numeric_limits<std::size_t>::max()) return false;
    out.resize(static_cast<std::size_t>(end));
    in.seekg(0);
    if (!out.empty() && !in.read(out.data(), static_cast<std::streamsize>(out.size()))) return false;
    return true;
}

struct NativeFile {
#ifdef _WIN32
    HANDLE h = INVALID_HANDLE_VALUE;
    bool valid() const { return h != INVALID_HANDLE_VALUE; }
#else
    int fd = -1;
    bool valid() const { return fd >= 0; }
#endif
};

NativeFile open_native(const std::filesystem::path &path) {
    NativeFile f;
#ifdef _WIN32
    f.h = CreateFileA(path.string().c_str(), GENERIC_READ | GENERIC_WRITE,
                      FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                      nullptr, OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL, nullptr);
#else
    f.fd = ::open(path.c_str(), O_RDWR | O_CREAT, 0644);
#endif
    return f;
}

void close_native(NativeFile &f) {
    if (!f.valid()) return;
#ifdef _WIN32
    CloseHandle(f.h);
    f.h = INVALID_HANDLE_VALUE;
#else
    ::close(f.fd);
    f.fd = -1;
#endif
}

bool write_native(NativeFile &f, const uint8_t *data, std::size_t size) {
    std::size_t done = 0;
    while (done < size) {
        const std::size_t chunk = std::min<std::size_t>(size - done, 1ull << 30);
#ifdef _WIN32
        DWORD n = 0;
        if (!WriteFile(f.h, data + done, static_cast<DWORD>(chunk), &n, nullptr) || n != chunk) return false;
#else
        const ssize_t n = ::write(f.fd, data + done, chunk);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) return false;
        if (static_cast<std::size_t>(n) != chunk) {
            done += static_cast<std::size_t>(n);
            continue;
        }
#endif
        done += chunk;
    }
    return true;
}

bool flush_native(NativeFile &f) {
#ifdef _WIN32
    return FlushFileBuffers(f.h) != 0;
#else
    while (::fsync(f.fd) != 0) {
        if (errno != EINTR) return false;
    }
    return true;
#endif
}

bool truncate_native(NativeFile &f, uint64_t size) {
#ifdef _WIN32
    LARGE_INTEGER n;
    n.QuadPart = static_cast<LONGLONG>(size);
    return SetFilePointerEx(f.h, n, nullptr, FILE_BEGIN) && SetEndOfFile(f.h);
#else
    return ::ftruncate(f.fd, static_cast<off_t>(size)) == 0;
#endif
}

bool seek_end_native(NativeFile &f) {
#ifdef _WIN32
    LARGE_INTEGER zero;
    zero.QuadPart = 0;
    return SetFilePointerEx(f.h, zero, nullptr, FILE_END) != 0;
#else
    return ::lseek(f.fd, 0, SEEK_END) >= 0;
#endif
}

bool replace_file(const std::filesystem::path &from, const std::filesystem::path &to) {
#ifdef _WIN32
    return MoveFileExA(from.string().c_str(), to.string().c_str(),
                       MOVEFILE_REPLACE_EXISTING | MOVEFILE_WRITE_THROUGH) != 0;
#else
    return ::rename(from.c_str(), to.c_str()) == 0;
#endif
}

bool sync_directory(const std::filesystem::path &path) {
#ifdef _WIN32
    HANDLE h = CreateFileA(path.string().c_str(), FILE_READ_ATTRIBUTES,
                           FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                           nullptr, OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS, nullptr);
    if (h == INVALID_HANDLE_VALUE) return false;
    const bool ok = FlushFileBuffers(h) != 0;
    const DWORD error = GetLastError();
    CloseHandle(h);
    return ok || error == ERROR_INVALID_FUNCTION || error == ERROR_ACCESS_DENIED;
#else
    int fd = ::open(path.c_str(), O_RDONLY
#ifdef O_DIRECTORY
                    | O_DIRECTORY
#endif
    );
    if (fd < 0) return false;
    bool ok = true;
    while (::fsync(fd) != 0) {
        if (errno == EINTR) continue;
        ok = false;
        break;
    }
    ::close(fd);
    return ok;
#endif
}

bool write_file_synced(const std::filesystem::path &path, const Bytes &data) {
    NativeFile f = open_native(path);
    if (!f.valid()) return false;
    bool ok = truncate_native(f, 0) &&
              write_native(f, reinterpret_cast<const uint8_t *>(data.data()), data.size()) &&
              flush_native(f);
    close_native(f);
    return ok;
}

Bytes encode_record(const Record &r) {
    if (r.key.size() > kUnused || (!r.deleted && r.value.size() > kUnused)) return {};
    const uint64_t total = 16ull + r.key.size() + (r.deleted ? 0 : r.value.size()) + 4;
    if (total > kMaxRecordBytes) return {};
    Bytes out;
    out.reserve(static_cast<std::size_t>(total));
    put64(out, r.seqno);
    put32(out, static_cast<uint32_t>(r.key.size()));
    put32(out, r.deleted ? kUnused : static_cast<uint32_t>(r.value.size()));
    out += r.key;
    if (!r.deleted) out += r.value;
    put32(out, crc32c(out));
    return out;
}

struct Manifest {
    int slot = 0;
    uint64_t version = 0;
    uint64_t watermark = 0;
    uint64_t max_seqno = 0;
    std::vector<Bytes> names;
};

bool decode_manifest(const Bytes &data, Manifest &m) {
    if (data.size() < kManifestHeaderSize + kManifestTrailerSize) return false;
    const uint8_t *p = reinterpret_cast<const uint8_t *>(data.data());
    if (std::memcmp(p, "TIDEMF1\0", 8) != 0) return false;
    Reader h(p, kManifestHeaderSize);
    h.take(8, p);
    if (!h.u64(m.version) || !h.u64(m.watermark) || !h.u64(m.max_seqno)) return false;
    uint32_t count = 0, payload_len = 0, header_crc = 0, reserved = 0;
    if (!h.u32(count) || !h.u32(payload_len) || !h.u32(header_crc) || !h.u32(reserved)) return false;
    if (!m.version || m.watermark > m.max_seqno || reserved != 0) return false;
    if (header_crc != crc32c(p, 40)) return false;
    if (data.size() != kManifestHeaderSize + payload_len + kManifestTrailerSize) return false;
    if (std::memcmp(data.data() + kManifestHeaderSize + payload_len, "TIDEMFE1", 8) != 0) return false;
    Reader tr(reinterpret_cast<const uint8_t *>(data.data()) + kManifestHeaderSize + payload_len,
              kManifestTrailerSize);
    const uint8_t *magic;
    if (!tr.take(8, magic)) return false;
    uint32_t crc = 0, trailer_reserved = 0;
    if (!tr.u32(crc) || !tr.u32(trailer_reserved) || trailer_reserved != 0) return false;
    const uint8_t *payload = reinterpret_cast<const uint8_t *>(data.data()) + kManifestHeaderSize;
    Bytes checked;
    checked.reserve(44 + payload_len + 4);
    checked.append(data.data(), 44);
    checked.append(data.data() + kManifestHeaderSize, payload_len);
    checked.append(data.data() + data.size() - 4, 4);
    if (crc != crc32c(checked)) return false;
    Reader names(payload, payload_len);
    m.names.clear();
    for (uint32_t i = 0; i < count; ++i) {
        uint32_t n = 0;
        const uint8_t *s;
        if (!names.u32(n) || !n || n > 255 || !names.take(n, s)) return false;
        Bytes name(reinterpret_cast<const char *>(s), n);
        if (name.find('/') != Bytes::npos || name.find('\\') != Bytes::npos ||
            name == "." || name == ".." || name.size() < 4 ||
            name.compare(name.size() - 4, 4, ".sst") != 0) return false;
        if (std::find(m.names.begin(), m.names.end(), name) != m.names.end()) return false;
        m.names.push_back(std::move(name));
    }
    return names.remaining() == 0;
}

Bytes encode_manifest(const Manifest &m) {
    Bytes payload;
    for (const Bytes &name : m.names) {
        if (name.size() > kUnused || payload.size() + 4 + name.size() > kUnused) return {};
        put32(payload, static_cast<uint32_t>(name.size()));
        payload += name;
    }
    Bytes out;
    out.reserve(kManifestHeaderSize + payload.size() + kManifestTrailerSize);
    out.append("TIDEMF1\0", 8);
    put64(out, m.version);
    put64(out, m.watermark);
    put64(out, m.max_seqno);
    put32(out, static_cast<uint32_t>(m.names.size()));
    put32(out, static_cast<uint32_t>(payload.size()));
    put32(out, crc32c(reinterpret_cast<const uint8_t *>(out.data()), out.size()));
    put32(out, 0);
    out += payload;
    out += "TIDEMFE1";
    Bytes checksum_region(out.data(), 44);
    checksum_region += payload;
    checksum_region.push_back(0);
    checksum_region.push_back(0);
    checksum_region.push_back(0);
    checksum_region.push_back(0);
    put32(out, crc32c(checksum_region));
    put32(out, 0);
    return out;
}

bool decode_sst(const Bytes &data, std::vector<Record> &records, uint64_t &max_seqno) {
    if (data.size() < kSstHeaderSize + kSstFooterSize) return false;
    const uint8_t *p = reinterpret_cast<const uint8_t *>(data.data());
    if (std::memcmp(p, "TIDESS1\0", 8) != 0) return false;
    Reader h(p, kSstHeaderSize);
    h.take(8, p);
    uint32_t version = 0;
    uint64_t count = 0, payload_len = 0;
    uint32_t payload_crc = 0;
    if (!h.u32(version) || !h.u64(count) || !h.u64(payload_len) || !h.u32(payload_crc)) return false;
    if (version != kSstVersion || payload_len != data.size() - kSstHeaderSize - kSstFooterSize) return false;
    if (payload_crc != crc32c(p + kSstHeaderSize, static_cast<std::size_t>(payload_len))) return false;
    const uint8_t *footer = p + kSstHeaderSize + payload_len;
    if (std::memcmp(footer, "TIDEFTR1", 8) != 0) return false;
    Reader f(footer, kSstFooterSize);
    f.take(8, p);
    uint64_t file_len = 0;
    uint32_t footer_payload_crc = 0, header_crc = 0, reserved = 0, footer_crc = 0;
    if (!f.u64(file_len) || !f.u32(footer_payload_crc) || !f.u32(header_crc) ||
        !f.u32(reserved) || !f.u32(footer_crc)) return false;
    if (file_len != data.size() || footer_payload_crc != payload_crc || reserved != 0) return false;
    if (header_crc != crc32c(reinterpret_cast<const uint8_t *>(data.data()), 28) ||
        footer_crc != crc32c(footer, 28)) return false;
    if (count > payload_len / 16) return false;
    Reader body(reinterpret_cast<const uint8_t *>(data.data()) + kSstHeaderSize,
                static_cast<std::size_t>(payload_len));
    records.clear();
    records.reserve(static_cast<std::size_t>(count));
    max_seqno = 0;
    State seen;
    for (uint64_t i = 0; i < count; ++i) {
        Record r;
        uint32_t key_len = 0, val_len = 0;
        const uint8_t *key, *value;
        if (!body.u64(r.seqno) || !body.u32(key_len) || !body.u32(val_len) || !r.seqno) return false;
        if (!body.take(key_len, key)) return false;
        if (val_len == kUnused) {
            r.deleted = true;
        } else {
            if (!body.take(val_len, value)) return false;
            r.value.assign(reinterpret_cast<const char *>(value), val_len);
        }
        r.key.assign(reinterpret_cast<const char *>(key), key_len);
        if (seen.find(r.key) != seen.end()) return false;
        seen.emplace(r.key, Entry{r.seqno, {}, false});
        max_seqno = std::max(max_seqno, r.seqno);
        records.push_back(std::move(r));
    }
    return body.remaining() == 0;
}

Bytes encode_sst(const State &state) {
    Bytes payload;
    for (const auto &item : state) {
        const Entry &e = item.second;
        if (item.first.size() > kUnused || (!e.deleted && e.value.size() > kUnused)) return {};
        const uint64_t n = 16ull + item.first.size() + (e.deleted ? 0 : e.value.size());
        if (payload.size() + n > kUnused) return {};
        put64(payload, e.seqno);
        put32(payload, static_cast<uint32_t>(item.first.size()));
        put32(payload, e.deleted ? kUnused : static_cast<uint32_t>(e.value.size()));
        payload += item.first;
        if (!e.deleted) payload += e.value;
    }
    Bytes out;
    out.reserve(kSstHeaderSize + payload.size() + kSstFooterSize);
    out.append("TIDESS1\0", 8);
    put32(out, kSstVersion);
    put64(out, state.size());
    put64(out, payload.size());
    put32(out, crc32c(payload));
    out += payload;
    const std::size_t footer_offset = out.size();
    out += "TIDEFTR1";
    put64(out, kSstHeaderSize + payload.size() + kSstFooterSize);
    put32(out, crc32c(payload));
    put32(out, crc32c(reinterpret_cast<const uint8_t *>(out.data()), 28));
    put32(out, 0);
    put32(out, crc32c(reinterpret_cast<const uint8_t *>(out.data() + footer_offset), 28));
    return out;
}

bool same_record(const Record &a, const Record &b) {
    return a.seqno == b.seqno && a.key == b.key && a.deleted == b.deleted &&
           (a.deleted || a.value == b.value);
}

Bytes base64(const uint8_t *p, std::size_t n) {
    static constexpr char alphabet[] = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";
    Bytes out;
    out.reserve(((n + 2) / 3) * 4);
    for (std::size_t i = 0; i < n; i += 3) {
        const uint32_t a = p[i];
        const uint32_t b = i + 1 < n ? p[i + 1] : 0;
        const uint32_t c = i + 2 < n ? p[i + 2] : 0;
        const uint32_t v = (a << 16) | (b << 8) | c;
        out.push_back(alphabet[(v >> 18) & 63]);
        out.push_back(alphabet[(v >> 12) & 63]);
        out.push_back(i + 1 < n ? alphabet[(v >> 6) & 63] : '=');
        out.push_back(i + 2 < n ? alphabet[v & 63] : '=');
    }
    return out;
}

Bytes base64(const Bytes &s) {
    return base64(reinterpret_cast<const uint8_t *>(s.data()), s.size());
}

int copy_value(const Bytes &value, void **out, uint32_t *len);

class Database {
public:
    Database(std::filesystem::path path, const tidekv_options &options)
        : path_(std::move(path)), sync_mode_(options.sync_mode) {}

    ~Database() { close_native(wal_); }

    bool open() {
        std::error_code ec;
        std::filesystem::create_directories(path_, ec);
        if (ec) return false;
        if (!load_manifests()) return false;
        if (!load_wal()) return false;
        NativeFile f = open_native(path_ / "tidekv.wal");
        if (!f.valid() || !seek_end_native(f)) {
            close_native(f);
            return false;
        }
        wal_ = f;
        if (!flush_native(wal_) || !sync_directory(path_)) {
            close_native(wal_);
            return false;
        }
        wal_bytes_ = static_cast<uint64_t>(std::filesystem::file_size(path_ / "tidekv.wal", ec));
        if (ec) {
            close_native(wal_);
            return false;
        }
        return true;
    }

    int put(const void *key, uint32_t key_len, const void *value, uint32_t value_len, int sync_write) {
        if ((key_len && !key) || (value_len && !value)) return TIDEKV_ERR_INVALID_ARGUMENT;
        Record r;
        r.seqno = 0;
        r.key = byte_string(key, key_len);
        r.value = byte_string(value, value_len);
        std::lock_guard<std::mutex> lock(mutex_);
        return append_locked(r, sync_write);
    }

    int remove(const void *key, uint32_t key_len, int sync_write) {
        if (key_len && !key) return TIDEKV_ERR_INVALID_ARGUMENT;
        Record r;
        r.deleted = true;
        r.key = byte_string(key, key_len);
        std::lock_guard<std::mutex> lock(mutex_);
        return append_locked(r, sync_write);
    }

    int append_locked(Record &r, int sync_write) {
        if (last_seqno_ == std::numeric_limits<uint64_t>::max()) return TIDEKV_ERR_INTERNAL;
        r.seqno = last_seqno_ + 1;
        Bytes encoded = encode_record(r);
        if (encoded.empty()) return TIDEKV_ERR_INVALID_ARGUMENT;
        const int status = write_append(encoded, sync_write);
        if (status != TIDEKV_OK) return status;
        apply(r);
        records_[r.seqno] = r;
        last_seqno_ = r.seqno;
        wal_bytes_ += encoded.size();
        return TIDEKV_OK;
    }

    int write_append(const Bytes &encoded, int sync_write) {
        const uint64_t start = wal_bytes_;
        if (!write_native(wal_, reinterpret_cast<const uint8_t *>(encoded.data()), encoded.size())) {
            truncate_native(wal_, start);
            return TIDEKV_ERR_IO;
        }
        if (sync_write && sync_mode_ != 0 && !flush_native(wal_)) {
            truncate_native(wal_, start);
            flush_native(wal_);
            return TIDEKV_ERR_IO;
        }
        return TIDEKV_OK;
    }

    void apply(const Record &r) {
        // Retain tombstones in snapshots so a contiguous watermark can durably
        // cover deletes and prevent older values from reappearing.
        state_[r.key] = Entry{r.seqno, r.deleted ? Bytes() : r.value, r.deleted};
    }

    int get(const void *key, uint32_t key_len, void **value_out, uint32_t *value_len_out) const {
        if ((key_len && !key) || !value_out || !value_len_out) return TIDEKV_ERR_INVALID_ARGUMENT;
        *value_out = nullptr;
        *value_len_out = 0;
        std::lock_guard<std::mutex> lock(mutex_);
        const Bytes k = byte_string(key, key_len);
        const auto it = state_.find(k);
        if (it == state_.end() || it->second.deleted) return TIDEKV_ERR_NOT_FOUND;
        return copy_value(it->second.value, value_out, value_len_out);
    }

    int scan(const void *lower, uint32_t lower_len, const void *upper, uint32_t upper_len,
             std::vector<std::pair<Bytes, Bytes>> &out) const {
        if ((lower_len && !lower) || (upper_len && !upper)) return TIDEKV_ERR_INVALID_ARGUMENT;
        const Bytes lower_key = byte_string(lower, lower_len);
        const Bytes upper_key = byte_string(upper, upper_len);
        std::lock_guard<std::mutex> lock(mutex_);
        const ByteLess less;
        for (const auto &item : state_) {
            if (item.second.deleted) continue;
            if (lower && less(item.first, lower_key)) continue;
            if (upper && !less(item.first, upper_key)) break;
            out.emplace_back(item.first, item.second.value);
        }
        return TIDEKV_OK;
    }

    int flush() {
        std::lock_guard<std::mutex> lock(mutex_);
        if (loaded_sst_count_ != 0 && flush_watermark_ == last_seqno_) return TIDEKV_OK;
        Manifest next;
        next.version = manifest_version_ + 1;
        next.watermark = last_seqno_;
        next.max_seqno = last_seqno_;
        char name[96];
        std::snprintf(name, sizeof(name), "flush-%020llu-%020llu.sst",
                      static_cast<unsigned long long>(next.watermark),
                      static_cast<unsigned long long>(next.version));
        next.names.emplace_back(name);
        const Bytes encoded = encode_sst(state_);
        if (encoded.empty() && !state_.empty()) return TIDEKV_ERR_INVALID_ARGUMENT;
        const std::filesystem::path tmp = path_ / (Bytes(name) + ".tmp");
        const std::filesystem::path sst = path_ / name;
        if (!write_file_synced(tmp, encoded)) return TIDEKV_ERR_IO;
        if (!replace_file(tmp, sst) || !sync_directory(path_)) {
            std::error_code ec;
            std::filesystem::remove(tmp, ec);
            return TIDEKV_ERR_IO;
        }
        const int inactive = 1 - current_slot_;
        const std::filesystem::path manifest_path = manifest_paths_[inactive];
        const Bytes manifest_data = encode_manifest(next);
        if (manifest_data.empty() || !write_file_synced(manifest_path, manifest_data)) return TIDEKV_ERR_IO;
        manifest_version_ = next.version;
        flush_watermark_ = next.watermark;
        current_slot_ = inactive;
        current_names_ = next.names;
        loaded_sst_count_ = 1;
        ++flush_count_;
        return TIDEKV_OK;
    }

    int diagnostics(void *buffer, std::size_t buffer_len) const {
        if (!buffer || !buffer_len) return TIDEKV_ERR_INVALID_ARGUMENT;
        std::lock_guard<std::mutex> lock(mutex_);
        Bytes json;
        json.reserve(512 + records_.size() * 96);
        json += "{\"available\":true,\"last_seqno\":";
        json += std::to_string(last_seqno_);
        json += ",\"next_seqno\":";
        json += std::to_string(last_seqno_ == std::numeric_limits<uint64_t>::max()
                                   ? 0 : last_seqno_ + 1);
        json += ",\"flush_watermark\":";
        json += std::to_string(flush_watermark_);
        json += ",\"entries\":[";
        bool first = true;
        for (const auto &item : state_) {
            const Entry &e = item.second;
            if (e.deleted) continue;
            if (!first) json.push_back(',');
            first = false;
            json += "{\"key\":\"" + base64(item.first) + "\",\"seqno\":" + std::to_string(e.seqno) + "}";
        }
        json += "],\"records\":[";
        first = true;
        for (const auto &item : records_) {
            const Record &r = item.second;
            if (!first) json.push_back(',');
            first = false;
            json += "{\"seqno\":" + std::to_string(r.seqno) + ",\"key\":\"" + base64(r.key) + "\",\"value\":";
            if (r.deleted) json += "null";
            else json += "\"" + base64(r.value) + "\"";
            json.push_back('}');
        }
        json += "],\"counters\":{";
        json += "\"wal_bytes\":" + std::to_string(wal_bytes_);
        json += ",\"flush_count\":" + std::to_string(flush_count_);
        json += ",\"manifest_version\":" + std::to_string(manifest_version_);
        json += ",\"recovered_records\":" + std::to_string(records_.size());
        json += ",\"truncated_bytes\":" + std::to_string(truncated_bytes_);
        json += ",\"bloom_filter_false_positives\":0";
        json += ",\"replayed_records\":" + std::to_string(replayed_records_);
        json += ",\"wal_records\":" + std::to_string(wal_records_);
        json += ",\"sst_records\":" + std::to_string(sst_records_);
        json += ",\"loaded_sst_files\":" + std::to_string(loaded_sst_count_);
        json += ",\"active_sst_files\":" + std::to_string(current_names_.size());
        json += ",\"invalid_sst_files\":" + std::to_string(invalid_sst_);
        json += ",\"invalid_manifest_slots\":" + std::to_string(invalid_manifest_);
        json += "}}";
        if (json.size() + 1 > buffer_len) {
            static_cast<char *>(buffer)[0] = '\0';
            return TIDEKV_ERR_INVALID_ARGUMENT;
        }
        std::memcpy(buffer, json.c_str(), json.size() + 1);
        return TIDEKV_OK;
    }

private:
    std::filesystem::path path_;
    std::filesystem::path manifest_paths_[2] = {path_ / "MANIFEST.A", path_ / "MANIFEST.B"};

    bool load_manifests() {
        std::vector<Manifest> valid;
        for (int slot = 0; slot < 2; ++slot) {
            std::error_code ec;
            if (!std::filesystem::exists(manifest_paths_[slot], ec) || ec) continue;
            Bytes data;
            Manifest m;
            m.slot = slot;
            if (!read_file(manifest_paths_[slot], data) || !decode_manifest(data, m)) {
                ++invalid_manifest_;
                continue;
            }
            valid.push_back(std::move(m));
        }
        std::sort(valid.begin(), valid.end(), [](const Manifest &a, const Manifest &b) {
            if (a.version != b.version) return a.version > b.version;
            return a.slot < b.slot;
        });
        for (const Manifest &candidate : valid) {
            State state;
            std::map<uint64_t, Record> records;
            uint64_t max_seqno = 0;
            bool ok = true;
            for (const Bytes &name : candidate.names) {
                Bytes data;
                std::vector<Record> table_records;
                uint64_t table_max = 0;
                if (!read_file(path_ / name, data) ||
                    !decode_sst(data, table_records, table_max)) {
                    ++invalid_sst_;
                    ok = false;
                    break;
                }
                max_seqno = std::max(max_seqno, table_max);
                for (const Record &r : table_records) {
                    const auto inserted = records.emplace(r.seqno, r);
                    if (!inserted.second && !same_record(inserted.first->second, r)) {
                        ++invalid_sst_;
                        ok = false;
                        break;
                    }
                    auto it = state.find(r.key);
                    if (it == state.end() || it->second.seqno < r.seqno)
                        state[r.key] = Entry{r.seqno, r.value, r.deleted};
                }
                if (!ok) break;
            }
            // Cumulative snapshots always retain a latest record (including a
            // tombstone), so their maximum sequence must equal the watermark.
            if (ok && ((candidate.watermark == 0 && max_seqno != 0) ||
                       (candidate.watermark != 0 && max_seqno != candidate.watermark))) {
                ++invalid_sst_;
                ok = false;
            }
            if (!ok) continue; // Safe fallback to the preceding manifest + WAL.
            manifest_version_ = candidate.version;
            flush_watermark_ = candidate.watermark;
            current_slot_ = candidate.slot;
            current_names_ = candidate.names;
            loaded_sst_count_ = candidate.names.size();
            flush_count_ = candidate.version - 1;
            state_ = std::move(state);
            records_ = std::move(records);
            sst_records_ = records_.size();
            last_seqno_ = std::max(candidate.max_seqno, max_seqno);
            return true;
        }
        if (!valid.empty()) return false;
        Manifest initial;
        initial.version = 1;
        for (int slot = 0; slot < 2; ++slot) {
            const Bytes data = encode_manifest(initial);
            if (data.empty() || !write_file_synced(manifest_paths_[slot], data)) return false;
        }
        if (!sync_directory(path_)) return false;
        manifest_version_ = 1;
        current_slot_ = 0;
        return true;
    }

    bool load_wal() {
        std::error_code ec;
        const std::filesystem::path wal_path = path_ / "tidekv.wal";
        Bytes data;
        if (std::filesystem::exists(wal_path, ec) && !ec) {
            if (!read_file(wal_path, data)) return false;
        } else if (ec) {
            return false;
        }
        std::size_t offset = 0, valid_end = 0;
        uint64_t previous = 0;
        while (offset < data.size()) {
            const std::size_t start = offset;
            if (data.size() - start < 20) break;
            Reader h(reinterpret_cast<const uint8_t *>(data.data() + start), 16);
            Record r;
            uint32_t key_len = 0, val_len = 0;
            if (!h.u64(r.seqno) || !h.u32(key_len) || !h.u32(val_len) || !r.seqno ||
                r.seqno <= previous) break;
            const uint64_t value_bytes = val_len == kUnused ? 0 : val_len;
            const uint64_t total = 20ull + key_len + value_bytes;
            if (total > kMaxRecordBytes || total > data.size() - start) break;
            r.deleted = val_len == kUnused;
            r.key.assign(data.data() + start + 16, key_len);
            if (!r.deleted) r.value.assign(data.data() + start + 16 + key_len, value_bytes);
            const uint32_t expected = crc32c(reinterpret_cast<const uint8_t *>(data.data() + start),
                                             static_cast<std::size_t>(total - 4));
            Reader tail(reinterpret_cast<const uint8_t *>(data.data() + start + total - 4), 4);
            uint32_t stored = 0;
            if (!tail.u32(stored) || stored != expected) break;
            const auto inserted = records_.emplace(r.seqno, r);
            if (!inserted.second && !same_record(inserted.first->second, r)) return false;
            ++wal_records_;
            last_seqno_ = std::max(last_seqno_, r.seqno);
            previous = r.seqno;
            if (r.seqno > flush_watermark_) {
                apply(r);
                ++replayed_records_;
            }
            offset = start + static_cast<std::size_t>(total);
            valid_end = offset;
        }
        if (valid_end != data.size()) {
            NativeFile f = open_native(wal_path);
            if (!f.valid() || !truncate_native(f, valid_end) || !flush_native(f)) {
                close_native(f);
                return false;
            }
            close_native(f);
            truncated_bytes_ = static_cast<uint64_t>(data.size() - valid_end);
        }
        return true;
    }

    uint32_t sync_mode_ = 1;
    mutable std::mutex mutex_;
    NativeFile wal_;
    State state_;
    std::map<uint64_t, Record> records_;
    std::vector<Bytes> current_names_;
    int current_slot_ = 0;
    uint64_t manifest_version_ = 0;
    uint64_t flush_watermark_ = 0;
    uint64_t last_seqno_ = 0;
    uint64_t wal_bytes_ = 0;
    uint64_t flush_count_ = 0;
    uint64_t truncated_bytes_ = 0;
    uint64_t replayed_records_ = 0;
    uint64_t wal_records_ = 0;
    uint64_t sst_records_ = 0;
    uint64_t loaded_sst_count_ = 0;
    uint64_t invalid_sst_ = 0;
    uint64_t invalid_manifest_ = 0;
};

struct Iterator {
    std::vector<std::pair<Bytes, Bytes>> records;
    std::size_t pos = 0;
};

int copy_value(const Bytes &value, void **out, uint32_t *len) {
    void *p = std::malloc(value.size() ? value.size() : 1);
    if (!p) return TIDEKV_ERR_INTERNAL;
    if (!value.empty()) std::memcpy(p, value.data(), value.size());
    *out = p;
    *len = static_cast<uint32_t>(value.size());
    return TIDEKV_OK;
}

} // namespace

extern "C" {

TIDEKV_EXPORT uint32_t tidekv_abi_version(void) { return 1; }

TIDEKV_EXPORT void tidekv_options_default(tidekv_options *options) {
    if (!options) return;
    options->abi_version = 1;
    options->memtable_bytes = 64ull * 1024 * 1024;
    options->wal_segment_bytes = 64ull * 1024 * 1024;
    options->sync_mode = 1;
    options->flags = 0;
}

TIDEKV_EXPORT const char *tidekv_strerror(int status) {
    switch (status) {
    case TIDEKV_OK: return "ok";
    case TIDEKV_ERR_INVALID_ARGUMENT: return "invalid argument";
    case TIDEKV_ERR_NOT_FOUND: return "not found";
    case TIDEKV_ERR_IO: return "I/O error";
    case TIDEKV_ERR_CORRUPTION: return "corruption";
    case TIDEKV_ERR_ABI_MISMATCH: return "ABI mismatch";
    case TIDEKV_ERR_INTERNAL: return "internal error";
    default: return "unknown status";
    }
}

TIDEKV_EXPORT tidekv *tidekv_open(const char *path, const tidekv_options *options) {
    if (!path || !*path) return nullptr;
    tidekv_options defaults;
    tidekv_options_default(&defaults);
    const tidekv_options *effective = options ? options : &defaults;
    if (effective->abi_version != tidekv_abi_version()) return nullptr;
    try {
        Database *db = new Database(std::filesystem::path(path), *effective);
        if (!db->open()) {
            delete db;
            return nullptr;
        }
        return reinterpret_cast<tidekv *>(db);
    } catch (...) {
        return nullptr;
    }
}

TIDEKV_EXPORT void tidekv_close(tidekv *db) {
    delete reinterpret_cast<Database *>(db);
}

TIDEKV_EXPORT int tidekv_put(tidekv *db, const void *key, uint32_t key_len,
                             const void *value, uint32_t value_len, int sync_write) {
    if (!db) return TIDEKV_ERR_INVALID_ARGUMENT;
    try {
        return reinterpret_cast<Database *>(db)->put(key, key_len, value, value_len, sync_write);
    } catch (...) {
        return TIDEKV_ERR_INTERNAL;
    }
}

TIDEKV_EXPORT int tidekv_delete(tidekv *db, const void *key, uint32_t key_len, int sync_write) {
    if (!db) return TIDEKV_ERR_INVALID_ARGUMENT;
    try {
        return reinterpret_cast<Database *>(db)->remove(key, key_len, sync_write);
    } catch (...) {
        return TIDEKV_ERR_INTERNAL;
    }
}

TIDEKV_EXPORT int tidekv_get(tidekv *db, const void *key, uint32_t key_len,
                             void **value_out, uint32_t *value_len_out) {
    if (!db) return TIDEKV_ERR_INVALID_ARGUMENT;
    try {
        return reinterpret_cast<Database *>(db)->get(key, key_len, value_out, value_len_out);
    } catch (...) {
        return TIDEKV_ERR_INTERNAL;
    }
}

TIDEKV_EXPORT int tidekv_flush(tidekv *db) {
    if (!db) return TIDEKV_ERR_INVALID_ARGUMENT;
    try {
        return reinterpret_cast<Database *>(db)->flush();
    } catch (...) {
        return TIDEKV_ERR_INTERNAL;
    }
}

TIDEKV_EXPORT int tidekv_scan(tidekv *db, const void *lower, uint32_t lower_len,
                              const void *upper, uint32_t upper_len, tidekv_iter **iter_out) {
    if (!db || !iter_out) return TIDEKV_ERR_INVALID_ARGUMENT;
    *iter_out = nullptr;
    try {
        std::vector<std::pair<Bytes, Bytes>> records;
        const int rc = reinterpret_cast<Database *>(db)->scan(lower, lower_len, upper, upper_len, records);
        if (rc != TIDEKV_OK) return rc;
        Iterator *it = new Iterator();
        it->records = std::move(records);
        *iter_out = reinterpret_cast<tidekv_iter *>(it);
        return TIDEKV_OK;
    } catch (...) {
        return TIDEKV_ERR_INTERNAL;
    }
}

TIDEKV_EXPORT int tidekv_iter_next(tidekv_iter *iter, void **key_out, uint32_t *key_len_out,
                                   void **value_out, uint32_t *value_len_out) {
    if (!iter || !key_out || !key_len_out || !value_out || !value_len_out)
        return TIDEKV_ERR_INVALID_ARGUMENT;
    Iterator *it = reinterpret_cast<Iterator *>(iter);
    if (it->pos == it->records.size()) return TIDEKV_ERR_NOT_FOUND;
    const auto &record = it->records[it->pos++];
    void *key = std::malloc(record.first.size() ? record.first.size() : 1);
    void *value = std::malloc(record.second.size() ? record.second.size() : 1);
    if (!key || !value) {
        std::free(key);
        std::free(value);
        return TIDEKV_ERR_INTERNAL;
    }
    if (!record.first.empty()) std::memcpy(key, record.first.data(), record.first.size());
    if (!record.second.empty()) std::memcpy(value, record.second.data(), record.second.size());
    *key_out = key;
    *key_len_out = static_cast<uint32_t>(record.first.size());
    *value_out = value;
    *value_len_out = static_cast<uint32_t>(record.second.size());
    return TIDEKV_OK;
}

TIDEKV_EXPORT void tidekv_iter_destroy(tidekv_iter *iter) {
    delete reinterpret_cast<Iterator *>(iter);
}

TIDEKV_EXPORT void tidekv_free(void *ptr) {
    std::free(ptr);
}

TIDEKV_EXPORT int tidekv_recovery_diagnostics(tidekv *db, void *buffer, size_t buffer_len) {
    if (!db) return TIDEKV_ERR_INVALID_ARGUMENT;
    try {
        return reinterpret_cast<Database *>(db)->diagnostics(buffer, buffer_len);
    } catch (...) {
        return TIDEKV_ERR_INTERNAL;
    }
}

} // extern "C"
