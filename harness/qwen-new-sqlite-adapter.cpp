// A real SQLite-backed implementation of the tidekv.h C ABI.
// This is a functional control adapter, not a TideKV storage-engine clone.
#include "tidekv.h"

#include <sqlite3.h>

#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <limits>
#include <memory>
#include <mutex>
#include <new>
#include <set>
#include <string>

#ifdef _WIN32
#define TIDEKV_EXPORT __declspec(dllexport)
#else
#define TIDEKV_EXPORT __attribute__((visibility("default")))
#endif

namespace {

constexpr uint32_t kAbiVersion = 1;
constexpr const char *kDatabaseName = "qwen-new-sqlite.db";

int map_sqlite_status(int rc) {
    switch (rc & 0xff) {
        case SQLITE_OK:
        case SQLITE_DONE:
            return TIDEKV_OK;
        case SQLITE_NOTFOUND:
            return TIDEKV_ERR_NOT_FOUND;
        case SQLITE_CORRUPT:
        case SQLITE_NOTADB:
            return TIDEKV_ERR_CORRUPTION;
        case SQLITE_BUSY:
        case SQLITE_LOCKED:
        case SQLITE_IOERR:
        case SQLITE_CANTOPEN:
        case SQLITE_FULL:
        case SQLITE_READONLY:
        case SQLITE_PERM:
        case SQLITE_NOMEM:
            return TIDEKV_ERR_IO;
        case SQLITE_MISUSE:
        case SQLITE_RANGE:
            return TIDEKV_ERR_INVALID_ARGUMENT;
        default:
            return TIDEKV_ERR_INTERNAL;
    }
}

bool blob_argument(const void *data, uint32_t length) {
    return length == 0 || data != nullptr;
}

// Caller-owned, non-null allocation, including for zero-length BLOBs.
void *allocate_bytes(const void *data, int length) {
    if (length < 0) return nullptr;
    void *result = std::malloc(static_cast<size_t>(length) ? static_cast<size_t>(length) : 1u);
    if (result && length > 0) std::memcpy(result, data, static_cast<size_t>(length));
    return result;
}

class Statement {
public:
    Statement() = default;
    Statement(const Statement &) = delete;
    Statement &operator=(const Statement &) = delete;
    ~Statement() { reset(); }

    sqlite3_stmt **out() { reset(); return &statement_; }
    sqlite3_stmt *get() const { return statement_; }
    int reset() {
        sqlite3_stmt *old = statement_;
        statement_ = nullptr;
        return old ? sqlite3_finalize(old) : SQLITE_OK;
    }

private:
    sqlite3_stmt *statement_ = nullptr;
};

}  // namespace

struct tidekv {
    std::mutex mutex;
    sqlite3 *connection = nullptr;
    std::set<tidekv_iter *> iterators;
    bool alive = true;
};

struct tidekv_iter {
    tidekv *database = nullptr;
    sqlite3_stmt *statement = nullptr;
    bool position_valid = false;
    bool failed = false;
    int failure_status = TIDEKV_OK;
    ~tidekv_iter() { if (statement) sqlite3_finalize(statement); }
};

extern "C" {

TIDEKV_EXPORT uint32_t tidekv_abi_version(void) { return kAbiVersion; }

TIDEKV_EXPORT void tidekv_options_default(tidekv_options *options) {
    if (!options) return;
    options->abi_version = kAbiVersion;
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
        case TIDEKV_ERR_IO: return "SQLite I/O, busy, or resource error";
        case TIDEKV_ERR_CORRUPTION: return "SQLite database corruption";
        case TIDEKV_ERR_ABI_MISMATCH: return "ABI version mismatch";
        case TIDEKV_ERR_INTERNAL: return "internal SQLite adapter error";
        default: return "unknown status";
    }
}

TIDEKV_EXPORT tidekv *tidekv_open(const char *path, const tidekv_options *options) {
    if (!path || !*path || !options || options->abi_version != kAbiVersion ||
        options->sync_mode > 1 || options->flags != 0) {
        return nullptr;
    }

    tidekv *db = nullptr;
    try {
        std::filesystem::path directory(path);
        std::filesystem::create_directories(directory);
        const std::string database_path = (directory / kDatabaseName).string();
        db = new (std::nothrow) tidekv;
        if (!db) return nullptr;

        const int flags = SQLITE_OPEN_READWRITE | SQLITE_OPEN_CREATE | SQLITE_OPEN_FULLMUTEX;
        int rc = sqlite3_open_v2(database_path.c_str(), &db->connection, flags, nullptr);
        if (rc != SQLITE_OK) {
            if (db->connection) sqlite3_close(db->connection);
            delete db;
            return nullptr;
        }
        rc = sqlite3_busy_timeout(db->connection, 5000);
        Statement journal_mode;
        if (rc == SQLITE_OK) rc = sqlite3_prepare_v2(db->connection, "PRAGMA journal_mode=WAL", -1,
                                                     journal_mode.out(), nullptr);
        if (rc == SQLITE_OK) rc = sqlite3_step(journal_mode.get());
        if (rc == SQLITE_ROW) {
            const auto *mode = sqlite3_column_text(journal_mode.get(), 0);
            if (!mode || std::strcmp(reinterpret_cast<const char *>(mode), "wal") != 0) {
                rc = SQLITE_ERROR;
            } else {
                rc = journal_mode.reset();
            }
        }
        // Per-write sync_write overrides this startup setting.
        if (rc == SQLITE_OK) rc = sqlite3_exec(db->connection,
            options->sync_mode ? "PRAGMA synchronous=FULL" : "PRAGMA synchronous=NORMAL",
            nullptr, nullptr, nullptr);
        if (rc == SQLITE_OK) {
            const int64_t cache_kib = options->memtable_bytes
                ? static_cast<int64_t>(std::min<uint64_t>(options->memtable_bytes / 1024,
                                                          static_cast<uint64_t>(std::numeric_limits<int>::max())))
                : 0;
            const std::string cache_sql = "PRAGMA cache_size=" + std::to_string(cache_kib);
            rc = sqlite3_exec(db->connection, cache_sql.c_str(), nullptr, nullptr, nullptr);
        }
        if (rc == SQLITE_OK && options->wal_segment_bytes > 0 &&
            options->wal_segment_bytes <= static_cast<uint64_t>(std::numeric_limits<int>::max())) {
            const std::string wal_sql = "PRAGMA journal_size_limit=" + std::to_string(options->wal_segment_bytes);
            rc = sqlite3_exec(db->connection, wal_sql.c_str(), nullptr, nullptr, nullptr);
        }
        if (rc == SQLITE_OK) rc = sqlite3_exec(db->connection,
            "CREATE TABLE IF NOT EXISTS kv (key BLOB PRIMARY KEY, value BLOB NOT NULL) WITHOUT ROWID",
            nullptr, nullptr, nullptr);
        if (rc != SQLITE_OK) {
            sqlite3_close(db->connection);
            delete db;
            return nullptr;
        }
        return db;
    } catch (...) {
        if (db) {
            if (db->connection) {
                // No statements or iterators exist yet on this open path.
                sqlite3_close(db->connection);
            }
            delete db;
        }
        return nullptr;
    }
}

TIDEKV_EXPORT void tidekv_close(tidekv *db) {
    if (!db) return;
    try {
        std::lock_guard<std::mutex> lock(db->mutex);
        db->alive = false;
        for (tidekv_iter *iter : db->iterators) {
            if (iter->statement) sqlite3_finalize(iter->statement);
            iter->statement = nullptr;
            iter->position_valid = false;
            iter->database = nullptr;
        }
        db->iterators.clear();
        if (db->connection) {
            // Closing the last connection checkpoints WAL but is not a substitute
            // for an explicit tidekv_flush during a live session.
            sqlite3_close(db->connection);
            db->connection = nullptr;
        }
    } catch (...) {
        // The C close API cannot report errors; destructors here are non-throwing.
    }
    delete db;
}

TIDEKV_EXPORT int tidekv_put(tidekv *db, const void *key, uint32_t key_len,
                             const void *value, uint32_t value_len, int sync_write) {
    if (!db || !blob_argument(key, key_len) || !blob_argument(value, value_len) ||
        key_len > static_cast<uint32_t>(std::numeric_limits<int>::max()) ||
        value_len > static_cast<uint32_t>(std::numeric_limits<int>::max())) {
        return TIDEKV_ERR_INVALID_ARGUMENT;
    }
    try {
        std::lock_guard<std::mutex> lock(db->mutex);
        if (!db->alive || !db->connection) return TIDEKV_ERR_INVALID_ARGUMENT;
        int rc = sqlite3_exec(db->connection, sync_write ? "PRAGMA synchronous=FULL" : "PRAGMA synchronous=NORMAL",
                              nullptr, nullptr, nullptr);
        if (rc != SQLITE_OK) return map_sqlite_status(rc);
        if (rc == SQLITE_OK) rc = sqlite3_exec(db->connection, "BEGIN IMMEDIATE", nullptr, nullptr, nullptr);
        Statement statement;
        if (rc == SQLITE_OK) rc = sqlite3_prepare_v2(db->connection,
            "INSERT INTO kv(key,value) VALUES(?1,?2) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", -1, statement.out(), nullptr);
        if (rc == SQLITE_OK) rc = sqlite3_bind_blob(statement.get(), 1, key ? key : "", key_len, SQLITE_TRANSIENT);
        if (rc == SQLITE_OK) rc = sqlite3_bind_blob(statement.get(), 2, value ? value : "", value_len, SQLITE_TRANSIENT);
        if (rc == SQLITE_OK) rc = sqlite3_step(statement.get());
        if (rc != SQLITE_DONE) {
            sqlite3_exec(db->connection, "ROLLBACK", nullptr, nullptr, nullptr);
            return map_sqlite_status(rc);
        }
        rc = statement.reset();
        if (rc == SQLITE_OK) rc = sqlite3_exec(db->connection, "COMMIT", nullptr, nullptr, nullptr);
        if (rc != SQLITE_OK) {
            sqlite3_exec(db->connection, "ROLLBACK", nullptr, nullptr, nullptr);
            return map_sqlite_status(rc);
        }
        return TIDEKV_OK;
    } catch (const std::bad_alloc &) {
        return TIDEKV_ERR_IO;
    } catch (...) {
        return TIDEKV_ERR_INTERNAL;
    }
}

TIDEKV_EXPORT int tidekv_delete(tidekv *db, const void *key, uint32_t key_len, int sync_write) {
    if (!db || !blob_argument(key, key_len) ||
        key_len > static_cast<uint32_t>(std::numeric_limits<int>::max())) {
        return TIDEKV_ERR_INVALID_ARGUMENT;
    }
    try {
        std::lock_guard<std::mutex> lock(db->mutex);
        if (!db->alive || !db->connection) return TIDEKV_ERR_INVALID_ARGUMENT;
        int rc = sqlite3_exec(db->connection, sync_write ? "PRAGMA synchronous=FULL" : "PRAGMA synchronous=NORMAL",
                              nullptr, nullptr, nullptr);
        if (rc == SQLITE_OK) rc = sqlite3_exec(db->connection, "BEGIN IMMEDIATE", nullptr, nullptr, nullptr);
        Statement statement;
        if (rc == SQLITE_OK) rc = sqlite3_prepare_v2(db->connection, "DELETE FROM kv WHERE key=?1", -1,
                                                     statement.out(), nullptr);
        if (rc == SQLITE_OK) rc = sqlite3_bind_blob(statement.get(), 1, key ? key : "", key_len, SQLITE_TRANSIENT);
        if (rc == SQLITE_OK) rc = sqlite3_step(statement.get());
        if (rc != SQLITE_DONE) {
            sqlite3_exec(db->connection, "ROLLBACK", nullptr, nullptr, nullptr);
            return map_sqlite_status(rc);
        }
        rc = statement.reset();
        if (rc == SQLITE_OK) rc = sqlite3_exec(db->connection, "COMMIT", nullptr, nullptr, nullptr);
        if (rc != SQLITE_OK) {
            sqlite3_exec(db->connection, "ROLLBACK", nullptr, nullptr, nullptr);
            return map_sqlite_status(rc);
        }
        return TIDEKV_OK;
    } catch (const std::bad_alloc &) {
        return TIDEKV_ERR_IO;
    } catch (...) {
        return TIDEKV_ERR_INTERNAL;
    }
}

TIDEKV_EXPORT int tidekv_get(tidekv *db, const void *key, uint32_t key_len,
                             void **value_out, uint32_t *value_len_out) {
    if (!db || !blob_argument(key, key_len) || !value_out || !value_len_out ||
        key_len > static_cast<uint32_t>(std::numeric_limits<int>::max())) {
        return TIDEKV_ERR_INVALID_ARGUMENT;
    }
    if (value_out) *value_out = nullptr;
    if (value_len_out) *value_len_out = 0;
    try {
        std::lock_guard<std::mutex> lock(db->mutex);
        if (!db->alive || !db->connection) return TIDEKV_ERR_INVALID_ARGUMENT;
        Statement statement;
        int rc = sqlite3_prepare_v2(db->connection, "SELECT value FROM kv WHERE key=?1", -1,
                                    statement.out(), nullptr);
        if (rc == SQLITE_OK) rc = sqlite3_bind_blob(statement.get(), 1, key ? key : "", key_len, SQLITE_TRANSIENT);
        if (rc == SQLITE_OK) rc = sqlite3_step(statement.get());
        if (rc == SQLITE_DONE) return TIDEKV_ERR_NOT_FOUND;
        if (rc != SQLITE_ROW) return map_sqlite_status(rc);
        const int length = sqlite3_column_bytes(statement.get(), 0);
        if (length < 0 || static_cast<uint32_t>(length) > std::numeric_limits<uint32_t>::max()) {
            return TIDEKV_ERR_INTERNAL;
        }
        void *copy = allocate_bytes(sqlite3_column_blob(statement.get(), 0), length);
        if (!copy) return TIDEKV_ERR_IO;
        *value_out = copy;
        *value_len_out = static_cast<uint32_t>(length);
        return TIDEKV_OK;
    } catch (const std::bad_alloc &) {
        return TIDEKV_ERR_IO;
    } catch (...) {
        return TIDEKV_ERR_INTERNAL;
    }
}

TIDEKV_EXPORT int tidekv_flush(tidekv *db) {
    if (!db) return TIDEKV_ERR_INVALID_ARGUMENT;
    try {
        std::lock_guard<std::mutex> lock(db->mutex);
        if (!db->alive || !db->connection) return TIDEKV_ERR_INVALID_ARGUMENT;
        // Active iterators hold read transactions. Let SQLite report BUSY rather
        // than silently claiming that a TRUNCATE checkpoint completed.
        if (!db->iterators.empty()) return TIDEKV_ERR_IO;
        sqlite3_stmt *statement = nullptr;
        int rc = sqlite3_prepare_v2(db->connection, "PRAGMA wal_checkpoint(TRUNCATE)", -1, &statement, nullptr);
        if (rc == SQLITE_OK) rc = sqlite3_step(statement);
        while (rc == SQLITE_ROW) {
            const int busy = sqlite3_column_int(statement, 0);
            const int log_frames = sqlite3_column_int(statement, 1);
            const int checkpointed = sqlite3_column_int(statement, 2);
            if (busy != 0 || log_frames != checkpointed || log_frames != 0) {
                rc = SQLITE_BUSY;
            } else {
                rc = sqlite3_step(statement);
            }
        }
        const int finalize_rc = sqlite3_finalize(statement);
        if (rc == SQLITE_DONE && finalize_rc != SQLITE_OK) rc = finalize_rc;
        return map_sqlite_status(rc);
    } catch (const std::bad_alloc &) {
        return TIDEKV_ERR_IO;
    } catch (...) {
        return TIDEKV_ERR_INTERNAL;
    }
}

TIDEKV_EXPORT int tidekv_scan(tidekv *db, const void *lower, uint32_t lower_len,
                              const void *upper, uint32_t upper_len, tidekv_iter **iter_out) {
    if (!db || !iter_out || !blob_argument(lower, lower_len) || !blob_argument(upper, upper_len) ||
        lower_len > static_cast<uint32_t>(std::numeric_limits<int>::max()) ||
        upper_len > static_cast<uint32_t>(std::numeric_limits<int>::max())) {
        return TIDEKV_ERR_INVALID_ARGUMENT;
    }
    *iter_out = nullptr;
    try {
        std::lock_guard<std::mutex> lock(db->mutex);
        if (!db->alive || !db->connection) return TIDEKV_ERR_INVALID_ARGUMENT;
        tidekv_iter *iter = new (std::nothrow) tidekv_iter;
        if (!iter) return TIDEKV_ERR_IO;
        std::unique_ptr<tidekv_iter> owner(iter);
        iter->database = db;
        std::string sql = "SELECT key,value FROM kv";
        int parameter = 1;
        if (lower_len > 0) { sql += " WHERE key>=?"; }
        if (upper_len > 0) { sql += lower_len > 0 ? " AND key<?" : " WHERE key<?"; }
        sql += " ORDER BY key";
        int rc = sqlite3_prepare_v2(db->connection, sql.c_str(), -1, &iter->statement, nullptr);
        if (rc == SQLITE_OK && lower_len > 0) {
            rc = sqlite3_bind_blob(iter->statement, parameter++, lower, lower_len, SQLITE_TRANSIENT);
        }
        if (rc == SQLITE_OK && upper_len > 0) {
            rc = sqlite3_bind_blob(iter->statement, parameter++, upper, upper_len, SQLITE_TRANSIENT);
        }
        if (rc == SQLITE_OK) rc = sqlite3_step(iter->statement);
        if (rc != SQLITE_ROW && rc != SQLITE_DONE) return map_sqlite_status(rc);
        iter->position_valid = rc == SQLITE_ROW;
        db->iterators.insert(iter);
        owner.release();
        *iter_out = iter;
        return TIDEKV_OK;
    } catch (const std::bad_alloc &) {
        return TIDEKV_ERR_IO;
    } catch (...) {
        return TIDEKV_ERR_INTERNAL;
    }
}

TIDEKV_EXPORT int tidekv_iter_next(tidekv_iter *iter, void **key_out, uint32_t *key_len_out,
                                   void **value_out, uint32_t *value_len_out) {
    if (!iter || !key_out || !key_len_out || !value_out || !value_len_out) {
        return TIDEKV_ERR_INVALID_ARGUMENT;
    }
    *key_out = nullptr;
    *key_len_out = 0;
    *value_out = nullptr;
    *value_len_out = 0;
    if (!iter->database) return TIDEKV_ERR_INVALID_ARGUMENT;
    try {
        std::lock_guard<std::mutex> lock(iter->database->mutex);
        if (!iter->database->alive || !iter->statement) return TIDEKV_ERR_INVALID_ARGUMENT;
        if (iter->failed) return iter->failure_status;
        if (!iter->position_valid) return TIDEKV_ERR_NOT_FOUND;
        const int key_length = sqlite3_column_bytes(iter->statement, 0);
        const int value_length = sqlite3_column_bytes(iter->statement, 1);
        void *key_copy = allocate_bytes(sqlite3_column_blob(iter->statement, 0), key_length);
        void *value_copy = allocate_bytes(sqlite3_column_blob(iter->statement, 1), value_length);
        if (!key_copy || !value_copy) {
            std::free(key_copy);
            std::free(value_copy);
            iter->failed = true;
            iter->failure_status = TIDEKV_ERR_IO;
            return iter->failure_status;
        }
        const int rc = sqlite3_step(iter->statement);
        if (rc != SQLITE_ROW && rc != SQLITE_DONE) {
            std::free(key_copy);
            std::free(value_copy);
            iter->failed = true;
            iter->failure_status = map_sqlite_status(rc);
            return iter->failure_status;
        }
        iter->position_valid = rc == SQLITE_ROW;
        *key_out = key_copy;
        *key_len_out = static_cast<uint32_t>(key_length);
        *value_out = value_copy;
        *value_len_out = static_cast<uint32_t>(value_length);
        return TIDEKV_OK;
    } catch (const std::bad_alloc &) {
        iter->failed = true;
        iter->failure_status = TIDEKV_ERR_IO;
        return iter->failure_status;
    } catch (...) {
        iter->failed = true;
        iter->failure_status = TIDEKV_ERR_INTERNAL;
        return iter->failure_status;
    }
}

TIDEKV_EXPORT void tidekv_iter_destroy(tidekv_iter *iter) {
    if (!iter) return;
    tidekv *db = iter->database;
    if (db) {
        try {
            std::lock_guard<std::mutex> lock(db->mutex);
            if (iter->statement) sqlite3_finalize(iter->statement);
            iter->statement = nullptr;
            db->iterators.erase(iter);
        } catch (...) {
        }
    } else if (iter->statement) {
        sqlite3_finalize(iter->statement);
    }
    delete iter;
}

TIDEKV_EXPORT void tidekv_free(void *ptr) { std::free(ptr); }

TIDEKV_EXPORT int tidekv_recovery_diagnostics(tidekv *db, void *buffer, size_t buffer_len) {
    if (!db || !buffer || buffer_len == 0) return TIDEKV_ERR_INVALID_ARGUMENT;
    static constexpr char snapshot[] =
        "{\"available\":false,\"engine\":\"sqlite\","
        "\"reason\":\"SQLite has no TideKV logical seqno, records, entries, or flush watermark\","
        "\"l2_evaluated\":false,\"l3_evaluated\":false}";
    if (buffer_len < sizeof(snapshot)) return TIDEKV_ERR_INVALID_ARGUMENT;
    try {
        std::lock_guard<std::mutex> lock(db->mutex);
        if (!db->alive || !db->connection) return TIDEKV_ERR_INVALID_ARGUMENT;
        std::memcpy(buffer, snapshot, sizeof(snapshot));
        return TIDEKV_OK;
    } catch (...) {
        return TIDEKV_ERR_INTERNAL;
    }
}

}  // extern "C"
