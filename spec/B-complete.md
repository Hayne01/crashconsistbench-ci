# TideKV Mini Storage Engine Specification (Complete B)

## 1. Scope and build contract

Implement a single-process embedded key-value library. The public interface is pure C and is declared in `tidekv.h`; the implementation may use C++17 internally. Build a shared object named `libtidekv.so` that exports only the declared C functions. Provide `example.c`, which opens a database, performs put/get/delete/scan operations, and closes it. The library must not provide a network service, command-line interface, or container configuration.

## 2. Public API and data model

The API provides `tidekv_open`, `tidekv_close`, `tidekv_put`, `tidekv_get`, `tidekv_delete`, `tidekv_scan`, and `tidekv_free`. Keys and values are byte strings with explicit lengths. Keys are unique and ordered lexicographically as unsigned byte sequences. `get` returns the latest value or not-found. `delete` removes the key and is itself an acknowledged write. `scan` accepts an inclusive lower bound and exclusive upper bound and returns records in key order. Returned buffers belong to the caller after `tidekv_free`; iterator handles must be released explicitly.

## 3. Write-ahead log

Every mutation is appended to an append-only write-ahead log before it becomes visible. A WAL segment rolls at 64 MiB. A record is encoded as `seqno | key_len | val_len | key | value | crc32c`. Lengths are unsigned 32-bit integers. CRC32C covers the sequence number, lengths, key, and value. Sequence numbers start at 1, are globally increasing across all threads, and are never reused.

An acknowledged `put` or `delete` returns only after its complete WAL record has been written and synchronized to stable storage. Concurrent writers may be batched so that several records share one synchronization, but each caller must not return before the synchronization covering its record completes. A test-only option may disable synchronization; writes made with that option are classified as unacknowledged and are excluded from the no-lost-acknowledged-write oracle.

## 4. MemTable and flush

A write first enters a skiplist MemTable after its WAL append completes. The active MemTable rolls at 64 MiB. When full, it is frozen, made immutable, and queued for a background flush thread. Flush converts immutable records into one or more SSTables. Multiple immutable MemTables may exist, and their sequence-number ranges may be flushed out of order. Recovery must therefore use a durable contiguous flush watermark rather than assuming that the largest sequence number in any SSTable covers all earlier writes.

## 5. SSTable layout

Each SSTable contains 4 KiB data blocks, a Bloom-filter block, an index block, a metadata block, and a footer. The footer stores a magic value, file length, and checksum. Data blocks may be compressed, but the index must permit locating a block by key. The Bloom filter is advisory; a negative result may skip a data-block read, while a positive result must be verified against the index or data.

## 6. Atomic publication and manifest

To publish an SSTable, write `NAME.sst.tmp`, synchronize the temporary file, rename it to `NAME.sst`, synchronize the parent directory, and then add the file to the manifest. Temporary files are never visible to readers. On open, only manifest-referenced `.sst` files with valid footer and checksum are loaded. Temporary and unreferenced files are ignored.

The manifest has two alternating slots, A and B. Each slot contains a monotonically increasing version number, the complete SSTable set for that version, the durable flush watermark, and a checksum. An update writes the inactive slot, synchronizes it, and marks it current. On open, both slots are read; the valid slot with the larger version number is selected. If one slot is invalid, the other valid slot is used.

## 7. Recovery

Open first selects the manifest version, then loads its SSTables, then replays WAL records newer than the durable flush watermark. If a WAL record has an invalid length or CRC, truncate the WAL at the start of that record and ignore all following bytes. Replayed records rebuild the active MemTable. The next sequence number is one greater than the maximum recovered or manifest-recorded sequence number.

## 8. Invariants and observability

The implementation must preserve globally monotonic sequence numbers, prevent duplicate sequence numbers, prevent deleted keys from reappearing, and preserve every acknowledged write after recovery. Expose counters for WAL bytes, flush count, manifest version, recovered records, truncated bytes, and Bloom-filter false positives. These counters are diagnostic and must not change visible key-value semantics.

For machine-checkable evaluation, also export `tidekv_recovery_diagnostics(tidekv *db, char *buffer, size_t capacity)`. It returns zero and writes a NUL-terminated JSON object, or an error without modifying visible data. Required fields are `available` (true), `last_seqno`, `next_seqno`, `flush_watermark`, `entries`, `records`, and `counters`. `entries` contains each currently visible key and its sequence number; keys and values use base64. `records` contains every recoverable logical record as `seqno`, base64 `key`, and base64 `value`, with JSON null for a tombstone. Sequence numbers are JSON integers. Records may be returned in physical recovery order. The function must return `TIDEKV_ERR_INVALID_ARGUMENT` if the buffer is too small.

## 9. Delivery

Provide source, `CMakeLists.txt`, `tidekv.h`, `example.c`, and a benchmark executable that links the library. The benchmark accepts a workload file and emits machine-readable results. All file formats and benchmark parameters must be documented in the repository README.
