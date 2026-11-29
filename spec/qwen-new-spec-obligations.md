# Equivalent-Specification Audit (O01–O18)

The three scored renderings below express the same Complete B obligations. They are not the A/B pair: A intentionally omits O09's parent-directory synchronization and is used only for the specification-blindness control.

| Obligation | Natural N | Pseudocode P | Formal F |
|---|---|---|---|
| O01 single-process C++17 shared library | O01–O03 | O01 | O01–O03 |
| O02 length-delimited byte keys/values | O01–O03 | O02 | O01–O03 |
| O03 unsigned-byte order, bounds, ownership | O01–O03 | O03, O12–O13 | O01–O03 |
| O04 WAL encoding and CRC32C | O04–O07 | O04 | O04–O07 |
| O05 global sequence numbers and sync-before-ack | O04–O07 | O05 | O04–O07 |
| O06 64 MiB WAL/MemTable roll and immutable queue | O04–O07 | O05–O06 | O04–O07 |
| O07 contiguous flush watermark | O04–O07 | O07 | O04–O07 |
| O08 SST blocks, footer, Bloom semantics | O08–O10 | O08 | O08–O10 |
| O09 tmp sync, rename, parent sync, then MANIFEST | O08–O10 | O09 | O08–O10 |
| O10 dual-slot MANIFEST and valid-version selection | O08–O10 | O10 | O08–O10 |
| O11 recovery order, truncation, next seqno | O11–O13 | O11 | O11 |
| O12 get latest or not-found | O11–O13 | O12 | O12–O17 |
| O13 ordered half-open scan | O11–O13 | O13 | O01–O03 |
| O14 diagnostics schema and capacity error | O14–O18 | O14 | O18 |
| O15 acknowledged preservation | O11–O13 | O15 | S1 |
| O16 no delete resurrection | O11–O13 | O16 | S2 |
| O17 no duplicate/reused sequence number | O11–O13 | O17 | S3 |
| O18 error propagation and resource release | O14–O18 | O18 | O18 |

Common scope exclusions for the scored slice: `example.c`, benchmark, README, WAL rolling under sustained load, multi-threaded stress, background flush, compaction, Bloom accuracy, nested directories, and hardware power loss. These exclusions do not remove the corresponding delivery obligations. They must be reported as unmeasured rather than passed.

Equivalence is semantic, not textual. Before generation, two reviewers must independently map every normative sentence in each rendering to O01–O18 and record disagreements. A SHA-256 hash of each reviewed file is stored in the run manifest. If an obligation is added or changed, all three renderings are revised and the cohort is restarted rather than pooled.
