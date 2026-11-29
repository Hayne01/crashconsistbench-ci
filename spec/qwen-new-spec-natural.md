# TideKV Complete Protocol — Natural-Language Rendering (N)

This rendering is semantically equivalent to the Complete B protocol. Obligation identifiers O01–O18 are normative and are shared with the pseudocode and formal renderings. The public C declarations in `tidekv.h` are authoritative.

## O01–O03: integration surface and values

Implement one single-process embedded key-value library in C++17 and build it as `libtidekv.so`. Export the C functions declared in `tidekv.h`; do not provide a network service or command-line interface. Keys and values are length-delimited byte strings, not C strings. Keys are unique and sorted lexicographically by unsigned byte value. A point lookup returns the latest visible value or not-found. A scan includes its lower bound, excludes its upper bound, and returns keys in that same order. Returned buffers and iterators are owned by the caller and must be released through the declared free functions.

## O04–O07: write-ahead log and acknowledgement

Assign every mutation a globally increasing sequence number beginning at 1; never reuse a number. Before making the mutation visible, append a WAL record containing `seqno`, 32-bit key and value lengths, the key, the value, and a CRC32C over all preceding fields. A tombstone uses the delete operation and has no value. WAL segments roll at 64 MiB. An acknowledged put or delete may return only after the complete record covering it has reached stable storage. Batching is allowed, but acknowledgement still waits for the covering synchronization. A write made with the test-only no-sync option is unacknowledged and is outside the no-lost-acknowledged-write guarantee.

After the WAL append completes, insert the mutation into a skiplist MemTable. The active MemTable rolls at 64 MiB. A full MemTable becomes immutable, is queued to a background flush thread, and is replaced by an active MemTable. Several immutable MemTables may exist and may flush out of sequence order. Persist a contiguous flush watermark: all mutations through that sequence number must be represented durably, rather than inferring coverage from the largest sequence number found in one SSTable.

## O08–O10: SSTables and atomic publication

An SSTable has 4 KiB data blocks, a Bloom-filter block, an index, metadata, and a footer. The footer contains a magic value, file length, and checksum. Compression is optional. The index must locate a data block by key. A negative Bloom-filter result may avoid a data read; a positive result must still be checked against the index or data.

Publish an SSTable by writing `NAME.sst.tmp`, synchronizing that temporary file, renaming it to `NAME.sst`, synchronizing its parent directory, and only then recording it in the MANIFEST. Temporary and unreferenced files are never visible to readers. Recovery loads only MANIFEST-referenced `.sst` files whose footer and checksum validate.

The MANIFEST has two alternating slots, A and B. Each slot stores a monotonically increasing version, the complete SSTable set for that version, the durable contiguous flush watermark, and a checksum. Update the inactive slot, synchronize it, and then mark it current. On open, read both slots and choose the valid slot with the larger version; if one slot is invalid, use the other valid slot.

## O11–O13: recovery and persistent invariants

Open in this order: select a MANIFEST version, load its valid referenced SSTables, then replay WAL records newer than the durable flush watermark. If a WAL record has an invalid length or CRC32C, truncate the file at the start of that record and ignore it and every following byte. Rebuild the active MemTable from replayed records. Set the next sequence number to one greater than the largest sequence number recovered from either the WAL or the selected MANIFEST state.

After recovery, no acknowledged mutation may be lost, no deleted key may reappear, no sequence number may be duplicated, and visible state must be consistent with the latest recovered mutation for each key. Counters for WAL bytes, flush count, MANIFEST version, recovered records, truncated bytes, and Bloom-filter false positives are diagnostic only and must not alter key-value semantics.

## O14–O18: diagnostics, errors, and delivery

Export `tidekv_recovery_diagnostics`. On success it returns zero and writes a NUL-terminated JSON object with `available: true`, integer `last_seqno`, `next_seqno`, and `flush_watermark`, plus `entries`, `records`, and `counters`. `entries` lists every visible key with its sequence number. `records` lists every recoverable logical mutation with `seqno`, base64 `key`, and base64 `value`; a tombstone has JSON null as its value. Keys and values are base64 strings and sequence numbers are JSON integers. Records may be in physical recovery order. The six counters named above are required. Return `TIDEKV_ERR_INVALID_ARGUMENT` without changing visible data when the buffer is null or too small.

Operations must report the status values declared in `tidekv.h` rather than silently treating an I/O, corruption, or allocation failure as success. Every successfully acquired buffer, iterator, file handle, and background resource must have a matching release path, including error paths.

The source delivery includes `tidekv.h`, `CMakeLists.txt`, `example.c`, a benchmark that links the shared library, and a README documenting file formats and benchmark parameters. Example, benchmark, documentation, concurrency stress, Bloom-filter accuracy, and background-thread behavior are outside the current scored execution slice, but remain delivery obligations.
