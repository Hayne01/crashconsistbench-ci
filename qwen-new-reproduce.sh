#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"

if [[ "$(uname -s)" != "Linux" ]]; then
  printf 'This reproduction entry requires Linux.\n' >&2
  exit 1
fi

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
OUT="$ROOT/runs/qwen-new-reproduce-$STAMP"
mkdir -p "$OUT"
exec > >(tee "$OUT/reproduce.log") 2>&1

printf 'CrashConsistBench reproduction output: %s\n' "$OUT"

g++ -std=c++17 -O2 -Wall -Wextra -Wpedantic -fvisibility=hidden \
  -shared -fPIC harness/reference_tidekv.cpp -o harness/libtidekv.so
gcc -std=c11 -O2 -Wall -Wextra -Werror -fPIC -shared \
  harness/fault_shim.c -o harness/fault_shim.so -ldl -pthread

python3 -m unittest discover -s harness -p 'test_*.py' -v
python3 -m unittest discover -s analysis -p 'test_*.py' -v
python3 analysis/qwen-new-test-mechanism-stats.py -v
python3 formal/qwen-new-test-persistence-model.py -v
python3 harness/smoke_reference.py --lib harness/libtidekv.so

workspace_fs="$(stat -f -c %T "$OUT")"
workspace_mount="$(findmnt -T "$OUT" -n -o SOURCE,FSTYPE,OPTIONS)"
python3 harness/run.py --lib harness/libtidekv.so \
  --workload harness/workload.smoke.json --fault FUNCTIONAL \
  --filesystem "$workspace_fs" --mount-options "$workspace_mount" \
  --compiler g++ --optimization O2 --out "$OUT/reference-functional"

python3 harness/qwen-new-shim-smoke.py --output "$OUT/shim-smoke.json"
python3 harness/qwen-new-sqlite-build.py
python3 harness/qwen-new-sqlite-smoke.py

set +e
python3 calibration/qwen-new-seeded-defects.py --output "$OUT/seeded-defects.json"
calibration_rc=$?
set -e
if [[ "$calibration_rc" -ne 0 && "$calibration_rc" -ne 2 ]]; then
  exit "$calibration_rc"
fi

python3 fuzzing/qwen-new-build-instrumented.py
python3 fuzzing/qwen-new-fuzz-driver-test.py
python3 fuzzing/qwen-new-coverage-fuzzer.py --iterations 20 --crash-every 5 \
  --seed 20261128 --output "$OUT/fuzz-result.json" --run-dir "$OUT/fuzz-run"

python3 environment/qwen-new-capture-environment.py \
  --path workspace="$ROOT" --path tmpfs=/dev/shm --output "$OUT/environment.json"
if command -v dpkg-query >/dev/null 2>&1; then
  dpkg-query -W -f='${Package}\t${Version}\n' > "$OUT/packages.tsv"
fi

matrix_targets=(--target current="$OUT" --target tmpfs=/dev/shm)
if [[ -n "${CCB_EXT4_PATH:-}" ]]; then
  matrix_targets+=(--target ext4="$CCB_EXT4_PATH")
fi
if [[ -n "${CCB_XFS_PATH:-}" ]]; then
  matrix_targets+=(--target xfs="$CCB_XFS_PATH")
fi
python3 environment/qwen-new-filesystem-matrix.py \
  "${matrix_targets[@]}" --repeats 5 --output "$OUT/filesystem-matrix.json"

python3 analysis/validate_runs.py --runs "$OUT" \
  --seeded-defects "$OUT/seeded-defects.json" --allow-pending

find "$OUT" -type f ! -name SHA256SUMS ! -name reproduce.log -print0 \
  | sort -z | xargs -0 sha256sum > "$OUT/SHA256SUMS"

printf 'Reproduction completed: %s\n' "$OUT"
