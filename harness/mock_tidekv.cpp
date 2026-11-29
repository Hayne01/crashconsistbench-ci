#include "tidekv.h"

#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <map>
#include <string>

struct tidekv {
    std::string path;
    std::map<std::string, std::string> data;
};

struct tidekv_iter {
    std::map<std::string, std::string>::const_iterator it;
    std::map<std::string, std::string>::const_iterator end;
};

static std::string state_path(const std::string &dir) {
    return dir + "/state.db";
}

static void load_state(tidekv *db) {
    std::ifstream in(state_path(db->path), std::ios::binary);
    uint32_t count = 0;
    in.read(reinterpret_cast<char *>(&count), sizeof(count));
    for (uint32_t i = 0; i < count && in; ++i) {
        uint32_t klen = 0, vlen = 0;
        in.read(reinterpret_cast<char *>(&klen), sizeof(klen));
        std::string key(klen, '\0');
        in.read(&key[0], klen);
        in.read(reinterpret_cast<char *>(&vlen), sizeof(vlen));
        std::string value(vlen, '\0');
        in.read(&value[0], vlen);
        db->data[key] = value;
    }
}

static void save_state(tidekv *db) {
    std::ofstream out(state_path(db->path), std::ios::binary | std::ios::trunc);
    uint32_t count = static_cast<uint32_t>(db->data.size());
    out.write(reinterpret_cast<const char *>(&count), sizeof(count));
    for (const auto &kv : db->data) {
        uint32_t klen = static_cast<uint32_t>(kv.first.size());
        uint32_t vlen = static_cast<uint32_t>(kv.second.size());
        out.write(reinterpret_cast<const char *>(&klen), sizeof(klen));
        out.write(kv.first.data(), klen);
        out.write(reinterpret_cast<const char *>(&vlen), sizeof(vlen));
        out.write(kv.second.data(), vlen);
    }
    out.flush();
}

extern "C" uint32_t tidekv_abi_version(void) { return 1; }

extern "C" void tidekv_options_default(tidekv_options *options) {
    options->abi_version = 1;
    options->memtable_bytes = 64ULL * 1024 * 1024;
    options->wal_segment_bytes = 64ULL * 1024 * 1024;
    options->sync_mode = 1;
    options->flags = 0;
}

extern "C" const char *tidekv_strerror(int status) {
    switch (status) {
        case TIDEKV_OK: return "ok";
        case TIDEKV_ERR_NOT_FOUND: return "not found";
        default: return "mock error";
    }
}

extern "C" tidekv *tidekv_open(const char *path, const tidekv_options *options) {
    if (!path || !options || options->abi_version != tidekv_abi_version()) return nullptr;
    auto *db = new tidekv;
    db->path = path;
    load_state(db);
    return db;
}

extern "C" void tidekv_close(tidekv *db) { delete db; }

extern "C" int tidekv_put(tidekv *db, const void *key, uint32_t key_len,
                          const void *value, uint32_t value_len, int sync_write) {
    if (!db || !key || !value) return TIDEKV_ERR_INVALID_ARGUMENT;
    std::string k(static_cast<const char *>(key), key_len);
    std::string v(static_cast<const char *>(value), value_len);
    std::ofstream wal(db->path + "/wal.log", std::ios::binary | std::ios::app);
    uint32_t kl = key_len, vl = value_len;
    wal.write(reinterpret_cast<const char *>(&kl), sizeof(kl));
    wal.write(reinterpret_cast<const char *>(&vl), sizeof(vl));
    wal.write(static_cast<const char *>(key), key_len);
    wal.write(static_cast<const char *>(value), value_len);
    wal.flush();
    if (sync_write) std::fflush(nullptr);
    db->data[k] = v;
    save_state(db);
    return TIDEKV_OK;
}

extern "C" int tidekv_get(tidekv *db, const void *key, uint32_t key_len,
                          void **value_out, uint32_t *value_len_out) {
    if (!db || !key || !value_out || !value_len_out) return TIDEKV_ERR_INVALID_ARGUMENT;
    auto it = db->data.find(std::string(static_cast<const char *>(key), key_len));
    if (it == db->data.end()) return TIDEKV_ERR_NOT_FOUND;
    *value_len_out = static_cast<uint32_t>(it->second.size());
    *value_out = std::malloc(it->second.size());
    std::memcpy(*value_out, it->second.data(), it->second.size());
    return TIDEKV_OK;
}

extern "C" int tidekv_delete(tidekv *db, const void *key, uint32_t key_len, int sync_write) {
    if (!db || !key) return TIDEKV_ERR_INVALID_ARGUMENT;
    db->data.erase(std::string(static_cast<const char *>(key), key_len));
    save_state(db);
    return TIDEKV_OK;
}

extern "C" int tidekv_flush(tidekv *db) {
    if (!db) return TIDEKV_ERR_INVALID_ARGUMENT;
    save_state(db);
    return TIDEKV_OK;
}

extern "C" int tidekv_scan(tidekv *db, const void *lower, uint32_t lower_len,
                           const void *upper, uint32_t upper_len, tidekv_iter **iter_out) {
    if (!db || !iter_out) return TIDEKV_ERR_INVALID_ARGUMENT;
    auto *iter = new tidekv_iter;
    iter->it = db->data.begin();
    iter->end = db->data.end();
    *iter_out = iter;
    return TIDEKV_OK;
}

extern "C" int tidekv_iter_next(tidekv_iter *iter, void **key_out, uint32_t *key_len_out,
                                void **value_out, uint32_t *value_len_out) {
    if (!iter || iter->it == iter->end) return TIDEKV_ERR_NOT_FOUND;
    const auto &kv = *iter->it;
    *key_len_out = static_cast<uint32_t>(kv.first.size());
    *value_len_out = static_cast<uint32_t>(kv.second.size());
    *key_out = std::malloc(kv.first.size());
    *value_out = std::malloc(kv.second.size());
    std::memcpy(*key_out, kv.first.data(), kv.first.size());
    std::memcpy(*value_out, kv.second.data(), kv.second.size());
    ++iter->it;
    return TIDEKV_OK;
}

extern "C" void tidekv_iter_destroy(tidekv_iter *iter) { delete iter; }
extern "C" void tidekv_free(void *ptr) { std::free(ptr); }
