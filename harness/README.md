# CrashConsistBench harness

This directory contains the executable evaluation slice. `mock_tidekv.dll` is a deliberately non-crash-safe pipeline fixture: it is never a human baseline, reference implementation, or paper result.

## Implemented

- Fixed C ABI and Python `ctypes` worker.
- Write-phase get/scan validation and restart-phase terminal-state verification.
- Inclusive-lower, exclusive-upper scans with unsigned-byte key ordering.
- File-level F1, F3, F4, and F6 mutations, plus logical persistence-aware F2.
- Linux `LD_PRELOAD` tracing for F5 crash-after-SST-rename and F7 rename/directory-fsync/manifest-sync ordering.
- L1 terminal map plus get/scan checks; L2 sequence-number checks; L3 acknowledged-record, ghost, and resurrection checks.
- Missing diagnostics produce `l2_evaluated: false` and `l3_evaluated: false`, never a pass.
- JSON run records with specification, implementation, harness, and workload hashes; raw logs; environment and model metadata.
- Regression tests for oracles, query mismatches, duplicate sequence numbers, lost acknowledged records, and optional unacknowledged tails.

## Explicit limitations

- F2 reconstructs the last successful WAL `fsync`/`fdatasync` size from the syscall trace and discards the volatile append tail. This is a logical dirty-page model, not block-level tearing, reordering, or hardware power-loss emulation.
- F5/F7 support `rename` and `fsync`/`fdatasync`, not `renameat`, `renameat2`, `syncfs`, or direct block-device access.
- F5 workloads must place all mutations before the first flush. `--sst-rename-source` and `--sst-rename-destination` are required audited shell-style path patterns; the shim exits with code 86 immediately after the selected publication rename.
- F7 checks for parent-directory fsync after each trace-bound SST publication and before synchronization of a trace-bound MANIFEST file. `--skip-dir-fsync` is a calibration mutation, not a power-loss simulator.
- File-role discovery uses syscall evidence: SSTs are synchronized rename destinations, the WAL is the sole append-like non-SST file, and MANIFEST candidates are remaining written-and-synced metadata files. Ambiguous layouts abort and require an explicit per-implementation `--role-map`; filename heuristics are retained only for non-Linux legacy controls and cannot support generated-implementation claims.
- Model metadata remains `pending` until the generation pipeline supplies it.
- The mock does not replay WAL records and has no recovery diagnostics. Its expected result is L1 pass with L2/L3 not evaluated.

## Diagnostics contract

Scored implementations export:

```c
int tidekv_recovery_diagnostics(tidekv *db, char *buffer, size_t capacity);
```

The function writes NUL-terminated JSON with `available`, `last_seqno`, `next_seqno`, `flush_watermark`, `entries`, `records`, and `counters`. Entries contain base64 `key` and integer `seqno`. Records contain integer `seqno`, base64 `key`, and base64 `value` or JSON null for a tombstone. Records may be in physical recovery order. Return `TIDEKV_ERR_INVALID_ARGUMENT` if capacity is insufficient. The reference additionally reports `counters.active_sst_files` for calibration of the live in-memory version set; scored implementations are not required to expose this optional counter.

## Workload format

```json
{
  "ops": [
    {"op": "put", "key": "a2V5", "value": "dmFsdWU=", "sync": 1},
    {"op": "get", "key": "a2V5"},
    {"op": "scan", "lower": "", "upper": ""},
    {"op": "delete", "key": "a2V5", "sync": 1}
  ]
}
```

Keys, values, and bounds are base64 encoded. Empty bounds are unbounded. `sync: 0` marks an unacknowledged write. After a crash, only the trailing unacknowledged suffix may be absent; a later acknowledged write covers preceding WAL records. Queries are checked at their execution point during the write phase and against terminal state after restart.

## Commands

On Linux, `bash qwen-new-reproduce.sh` runs the full local control suite and writes raw evidence plus `SHA256SUMS` under `runs/`. Set `CCB_EXT4_PATH` and/or `CCB_XFS_PATH` to existing mount directories to add those filesystems to the matrix; tmpfs is always included as a volatile negative control.

```bash
python -m unittest discover -s harness -p 'test_*.py' -v
python harness/run.py --lib harness/mock_tidekv.dll \
  --workload harness/workload.smoke.json --fault FUNCTIONAL \
  --out runs/smoke-functional
python analysis/validate_runs.py --allow-pending
python -m unittest discover -s analysis -p 'test_*.py' -v
python harness/reference-build.py
python harness/smoke_reference.py
```

On Linux, build and invoke the syscall shim:

```bash
gcc -std=c11 -shared -fPIC -O2 -Wall -Wextra \
  -o harness/fault_shim.so harness/fault_shim.c -ldl -pthread
python harness/run.py --lib /path/to/libtidekv.so \
  --workload /path/to/flush-workload.json --fault F7 \
  --preload "$PWD/harness/fault_shim.so" --out runs/f7-reference
python harness/run.py --lib harness/libtidekv.so \
  --workload /path/to/flush-workload.json --fault F5 \
  --sst-rename-source "$PWD/runs/f5-reference/db/flush-*.sst.tmp" \
  --sst-rename-destination "$PWD/runs/f5-reference/db/flush-*.sst" \
  --preload "$PWD/harness/fault_shim.so" --out runs/f5-reference
```

`analysis/validate_runs.py` requires the `jsonschema` package. Without `--allow-pending`, it rejects unresolved metadata, missing logs, duplicate run IDs, tmpfs durability claims, and unevaluated oracle passes.
