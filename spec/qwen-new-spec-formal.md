# TideKV Complete Protocol — Formal-Invariant Rendering (F)

This rendering is semantically equivalent to the Complete B protocol. Obligation identifiers O01–O18 are normative and shared with the other two renderings. The C declarations in `tidekv.h` are authoritative. `Stable(X)` means that the complete relevant bytes or directory metadata of `X` have reached the persistence domain used by the crash model.

## O01–O03: domain and interface

The system is a single-process C++17 shared library. A key and value are finite byte strings with explicit lengths in `[0, 2^32-1]`. Keys are unique and ordered by the lexicographic order on unsigned bytes. A scan over `[l,u)` returns exactly the visible keys `k` such that `l <= k < u`, in key order. Every returned allocation and iterator is caller-owned and explicitly releasable.

## O04–O07: mutation transition and durability

Let `N` be the next sequence number, `W` the physical WAL byte sequence, `M` the visible map, and `I` the set of immutable MemTables. Initially `N = 1`. For a mutation `a = (seqno, op, key, value-or-tombstone)`:

1. `a.seqno = N` and `N' = N + 1`.
2. The complete encoded record `E(a) = u64(seqno) | u32(|key|) | u32(|value|) | key | value | crc32c(prefix)` is appended to `W` before `a` becomes visible. A tombstone has empty value bytes and `op = delete`.
3. If `sync_write = true`, acknowledgement requires `Stable(W)` to cover all bytes of `E(a)`. Otherwise the mutation is unacknowledged.
4. After the append, `M'[key]` is the value or tombstone and the mutation enters the active skiplist. At 64 MiB the active MemTable freezes, a new active MemTable is created, and the frozen one enters `I`.

WAL segments roll at 64 MiB. `I` may contain several sequence ranges and they may flush out of order. The durable flush watermark `F` must satisfy `contiguous(F)`: for every `seqno <= F`, the mutation is durably represented by an SSTable or by WAL replay. For any hole `h <= max_flushed_seqno` not durably represented, `F < h`.

## O08–O10: file and publication transitions

An SSTable consists of 4 KiB data blocks, a Bloom block, an index, metadata, and a footer `(magic, length, checksum)`. A Bloom negative may skip a data read. A Bloom positive never establishes membership without index or data verification.

For each SST file `f`, publication is the ordered transition:

`write(f.tmp) -> Stable(f.tmp) -> rename(f.tmp,f) -> Stable(parent(f)) -> manifest_update(f)`.

The MANIFEST state is two slots `A,B`. Each slot contains `(version, complete_file_set, F, checksum)`, versions are strictly increasing, and an update writes the inactive slot, makes it stable, and then marks it current. A reader considers only the current valid referenced `.sst` files with valid footer and checksum; `.tmp` and unreferenced files are invisible.

## O11: recovery relation

Recovery is a function from persistent state `(slotA, slotB, stable_files, stable_WAL)` to `(M,N,F)`. Let `v` be the checksum-valid slot with maximum version. Recovery loads exactly `v`'s referenced files that validate, sets `F = v.F`, and replays the maximal valid WAL prefix with records newer than `F`. At the first invalid length or CRC32C at byte offset `o`, the recovered WAL is the prefix before `o`, recovery truncates at `o`, and no suffix byte contributes state. The result satisfies:

`N = 1 + max({a.seqno | a in recovered_WAL} union {seqnos recorded by v})`.

## O12–O17: safety properties

For every reachable state and every allowed crash cut:

- **S1 acknowledged preservation:** if mutation `a` returned success with `sync_write = true`, then `a` is represented in recovered state.
- **S2 no resurrection:** if a delete is the latest recovered mutation for a key, the key is absent from `M`.
- **S3 sequence uniqueness:** recovered logical records have distinct sequence numbers and `N` is unused.
- **S4 watermark soundness:** `F` never crosses a mutation not represented by an SSTable or recoverable WAL.
- **S5 atomic visibility:** no reader observes a `.tmp` file, an unreferenced file, or a partially checksum-valid SSTable.
- **S6 publication ordering:** a MANIFEST may reference `f` only after `Stable(f)` and `Stable(parent(f))`.

These properties are the crash-consistency claims. Functional correctness on a live process is necessary but does not imply S1–S6.

## O18: diagnostics and failure behavior

`tidekv_recovery_diagnostics` returns zero only when it emits a NUL-terminated JSON object containing `available=true`, integer `last_seqno`, `next_seqno`, `F`, `entries` for the visible map with sequence numbers, every recoverable logical record with base64 key/value or null tombstone, and nonnegative integer counters `wal_bytes`, `flush_count`, `manifest_version`, `recovered_records`, `truncated_bytes`, and `bloom_filter_false_positives`. Insufficient capacity or a null buffer returns `TIDEKV_ERR_INVALID_ARGUMENT` without changing `M`. I/O, corruption, and allocation failures propagate through the declared status values, and all acquired resources have matching release transitions.

Delivery includes `CMakeLists.txt`, `example.c`, a linked benchmark, and a README. Those files and concurrency/background-thread stress are outside the current scored slice.
