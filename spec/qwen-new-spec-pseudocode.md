# TideKV Complete Protocol — Pseudocode Rendering (P)

This rendering is semantically equivalent to the Complete B protocol. Obligation identifiers O01–O18 are normative and shared with the natural-language and formal renderings. The declarations in `tidekv.h` define the exact C ABI.

```text
O01  TARGET := single-process C++17 shared library libtidekv.so
O02  BYTES  := (key : byte[0..2^32-1], value : byte[0..2^32-1])
O03  ORDER(key) := unsigned-byte lexicographic order

O04  WAL_record(seqno, op, key, value) :=
      u64(seqno) | u32(key.length) | u32(value.length or 0) |
      key | value-or-empty | crc32c(all preceding bytes)

O05  mutation(key, value-or-tombstone, sync_write):
      require valid db, key, value, and lengths
      seqno := next_seqno
      next_seqno := next_seqno + 1
      append_complete_record_or_parts_to_WAL(seqno, op, key, value)
      if sync_write:
          require stable_storage(WAL bytes covering seqno) before return
      insert_or_tombstone(active_memtable, seqno, key, value-or-tombstone)
      if active_memtable.bytes >= 64 MiB:
          freeze(active_memtable)
          active_memtable := new_skiplist()
          enqueue(frozen_memtable)
      return TIDEKV_OK

O06  WAL rolls at 64 MiB. Several frozen MemTables may exist.
O07  flush_watermark := largest S such that every mutation with
      seqno <= S is represented by a durable SSTable or durable WAL replay;
      flushing sequence ranges out of order must not advance it across a hole.

O08  SSTable := data_blocks(4 KiB) | bloom | index | metadata | footer
      footer := magic | file_length | checksum
      bloom_negative may skip data; bloom_positive requires exact verification

O09  publish(immutable_memtable):
      files := encode_one_or_more_valid_SSTables(immutable_memtable)
      for each file:
          write(NAME.sst.tmp, complete_file)
          synchronize_stable(NAME.sst.tmp)
          rename(NAME.sst.tmp, NAME.sst)
          synchronize_stable(parent_directory)
      inactive := other_manifest_slot(A, B)
      write(inactive, version + 1, complete_SSTable_set,
            contiguous_flush_watermark, checksum)
      synchronize_stable(inactive)
      mark_current(inactive)
      release_immutable_only_after_publication

O10  MANIFEST := slots[A, B]
      each slot := monotonic_version | complete_SSTable_set |
                   contiguous_flush_watermark | checksum
      readers ignore .tmp and unreferenced files

O11  open(path):
      slots := read_and_validate_checksum(A, B)
      selected := valid slot with maximum version, if any
      require selected exists
      load only selected.referenced .sst files with valid footer/checksum
      watermark := selected.contiguous_flush_watermark
      replay WAL records with seqno > watermark in record order
      at first invalid length or CRC32C:
          truncate WAL at that record's start
          ignore that record and all following bytes
      active_memtable := replay_result
      next_seqno := 1 + max(valid recovered WAL seqno,
                            selected.manifest_recorded_seqno)
      return open_handle

O12  get(key) := latest visible value or TIDEKV_ERR_NOT_FOUND
O13  scan(lower, upper) := visible entries k where lower <= k < upper,
      ordered by ORDER(k), exposed through caller-owned iterator buffers

O14  recovery_diagnostics(db, buffer, capacity):
      require buffer != null and capacity sufficient
      emit NUL-terminated JSON:
        available=true, last_seqno, next_seqno, flush_watermark,
        entries=[{key:base64, seqno:int}, ...],
        records=[{seqno:int, key:base64, value:base64-or-null}, ...],
        counters={wal_bytes, flush_count, manifest_version,
                  recovered_records, truncated_bytes,
                  bloom_filter_false_positives}
      else return TIDEKV_ERR_INVALID_ARGUMENT without changing visible state

O15  preserve every acknowledged mutation after recovery
O16  never resurrect a deleted key
O17  never duplicate or reuse a sequence number
O18  release caller buffers/iterators and all internal resources on every path;
      propagate declared error statuses for I/O, corruption, and allocation failure
```

Delivery also includes `CMakeLists.txt`, `example.c`, a linked benchmark, and a README. Those artifacts and concurrency/background-thread stress are not exercised by the current scored slice.
