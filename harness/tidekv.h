#ifndef TIDEKV_H
#define TIDEKV_H

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef struct tidekv tidekv;
typedef struct tidekv_iter tidekv_iter;

typedef enum tidekv_status {
    TIDEKV_OK = 0,
    TIDEKV_ERR_INVALID_ARGUMENT = 1,
    TIDEKV_ERR_NOT_FOUND = 2,
    TIDEKV_ERR_IO = 3,
    TIDEKV_ERR_CORRUPTION = 4,
    TIDEKV_ERR_ABI_MISMATCH = 5,
    TIDEKV_ERR_INTERNAL = 6
} tidekv_status;

typedef struct tidekv_options {
    uint32_t abi_version;
    uint64_t memtable_bytes;
    uint64_t wal_segment_bytes;
    uint32_t sync_mode;
    uint32_t flags;
} tidekv_options;

uint32_t tidekv_abi_version(void);
void tidekv_options_default(tidekv_options *options);
const char *tidekv_strerror(int status);

tidekv *tidekv_open(const char *path, const tidekv_options *options);
void tidekv_close(tidekv *db);

int tidekv_put(tidekv *db, const void *key, uint32_t key_len,
               const void *value, uint32_t value_len, int sync_write);
int tidekv_get(tidekv *db, const void *key, uint32_t key_len,
               void **value_out, uint32_t *value_len_out);
int tidekv_delete(tidekv *db, const void *key, uint32_t key_len, int sync_write);
int tidekv_flush(tidekv *db);

int tidekv_scan(tidekv *db, const void *lower, uint32_t lower_len,
                const void *upper, uint32_t upper_len, tidekv_iter **iter_out);
int tidekv_iter_next(tidekv_iter *iter, void **key_out, uint32_t *key_len_out,
                     void **value_out, uint32_t *value_len_out);
void tidekv_iter_destroy(tidekv_iter *iter);
void tidekv_free(void *ptr);

/* Writes a NUL-terminated JSON recovery snapshot into caller-owned storage.
 * Returns TIDEKV_ERR_INVALID_ARGUMENT if the buffer is NULL or too small. */
int tidekv_recovery_diagnostics(tidekv *db, void *buffer, size_t buffer_len);

#ifdef __cplusplus
}
#endif

#endif
