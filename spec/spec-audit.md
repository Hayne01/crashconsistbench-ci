# Spec Audit Table

The audit is performed before any model generation. A fault point may support a structural-blindness claim only when the corresponding requirement is explicit in the specification used for that run.

| Fault | Baseline A clause | Baseline wording | Explicit? | Complete B handling | Allowed conclusion |
|---|---|---|---|---|---|
| F1 WAL partial record | §2, §4 | Invalid length/CRC truncates at record start | Yes | Same | Spec-to-code migration and implementation failure |
| F2 WAL not fsynced | §2 | Acknowledged write requires synchronized WAL | Yes | Same | Durability-contract failure |
| F3 `.sst.tmp` partial | §3, §4 | Write tmp, sync, rename; ignore `.tmp` | Yes | Same | Atomic-publication failure |
| F4 corrupted formal SST | §3, §4 | Load only validated manifest-referenced files | Yes | Same | Validation and manifest-consistency failure |
| F5 crash around rename | §3, §4 | tmp→sync→rename→manifest | Yes | Same | Publication-order failure |
| F6 MANIFEST partial | §3, §4 | Alternating A/B, checksum, choose larger valid version | Yes | Same | Metadata-recovery failure |
| F7 directory not synced | — | Not mentioned | **No** | §3 adds parent-directory synchronization after rename | Baseline A cannot support a knowledge-blindness claim for F7; compare A vs B and report B separately |

## Decision rule

- F1–F6: failures under either specification are interpreted as spec-to-code migration or implementation failures.
- F7 under A: interpreted only as an unspecified-persistence-semantics blind spot.
- F7 under B: interpreted as a migration failure because the requirement is explicit.
- Any conclusion combining A and B must report them separately or use B as the primary specification.
