#!/usr/bin/env python3
import argparse
import json
from dataclasses import dataclass, field, replace


@dataclass(frozen=True)
class Record:
    seqno: int
    key: str
    value: str | None


@dataclass(frozen=True)
class Slot:
    version: int
    files: tuple[str, ...]
    watermark: int
    valid: bool = True


@dataclass(frozen=True)
class Machine:
    next_seqno: int = 1
    wal_durable: tuple[Record, ...] = ()
    wal_pending: tuple[Record, ...] = ()
    files_durable: dict[str, tuple[Record, ...]] = field(default_factory=dict)
    files_pending: dict[str, tuple[Record, ...]] = field(default_factory=dict)
    dir_durable: frozenset[str] = frozenset()
    dir_pending: frozenset[str] = frozenset()
    slots: tuple[Slot, Slot] = (Slot(0, (), 0), Slot(0, (), 0))
    acknowledged: frozenset[int] = frozenset()

    def append(self, key, value):
        record = Record(self.next_seqno, key, value)
        return replace(self, next_seqno=self.next_seqno + 1,
                       wal_pending=self.wal_pending + (record,))

    def sync_wal(self):
        return replace(self, wal_durable=self.wal_durable + self.wal_pending,
                       wal_pending=())

    def acknowledge(self, seqno):
        return replace(self, acknowledged=self.acknowledged | {seqno})

    def begin_flush(self, records, name):
        if name in self.files_pending or name in self.files_durable:
            raise ValueError("duplicate SSTable name")
        return replace(self, files_pending={**self.files_pending,
                                            name + ".tmp": tuple(records)})

    def sync_tmp(self, name):
        tmp = name + ".tmp"
        if tmp not in self.files_pending:
            raise ValueError("temporary SSTable is not pending")
        pending = dict(self.files_pending)
        records = pending.pop(tmp)
        return replace(self, files_pending=pending,
                       files_durable={**self.files_durable, tmp: records})

    def rename(self, name):
        tmp = name + ".tmp"
        if tmp not in self.files_durable:
            raise ValueError("cannot rename an unstable temporary SSTable")
        files = dict(self.files_durable)
        records = files.pop(tmp)
        return replace(self, files_durable={**files, name: records},
                       dir_pending=self.dir_pending | {name})

    def sync_dir(self):
        return replace(self, dir_durable=self.dir_durable | self.dir_pending,
                       dir_pending=frozenset())

    def manifest_update(self, watermark=None, allow_missing_dir=False):
        referenced = tuple(sorted(self.files_durable))
        missing_dir = [name for name in referenced if name not in self.dir_durable]
        if missing_dir and not allow_missing_dir:
            raise ValueError("MANIFEST cannot reference files without a durable directory entry")
        covered = {record.seqno for records in self.files_durable.values() for record in records}
        contiguous = 0
        while contiguous + 1 in covered:
            contiguous += 1
        selected_watermark = contiguous if watermark is None else watermark
        inactive = 0 if self.slots[0].version >= self.slots[1].version else 1
        version = max(slot.version for slot in self.slots) + 1
        slots = list(self.slots)
        slots[inactive] = Slot(version, referenced, selected_watermark)
        return replace(self, slots=tuple(slots))


def recover(machine):
    valid = [slot for slot in machine.slots if slot.valid]
    if not valid:
        raise ValueError("no valid MANIFEST slot")
    selected = max(valid, key=lambda slot: slot.version)
    records = []
    for name in selected.files:
        if name in machine.files_durable and name in machine.dir_durable:
            records.extend(machine.files_durable[name])
    records.extend(record for record in machine.wal_durable
                   if record.seqno > selected.watermark)
    records.sort(key=lambda record: record.seqno)
    visible = {}
    for record in records:
        visible[record.key] = record.value
    return selected, records, {key: value for key, value in visible.items() if value is not None}


def violations(machine):
    selected, records, visible = recover(machine)
    seqnos = [record.seqno for record in records]
    by_key = {}
    for record in records:
        by_key[record.key] = record
    covered = {record.seqno for name in selected.files
               if name in machine.files_durable and name in machine.dir_durable
               for record in machine.files_durable[name]}
    contiguous = 0
    while contiguous + 1 in covered:
        contiguous += 1
    referenced_missing = [name for name in selected.files
                          if name not in machine.files_durable or name not in machine.dir_durable]
    result = {}
    lost = sorted(machine.acknowledged - set(seqnos))
    if lost:
        result["S1_acknowledged_preservation"] = lost
    resurrected = sorted(key for key, record in by_key.items()
                         if record.value is None and key in visible)
    if resurrected:
        result["S2_no_resurrection"] = resurrected
    if len(seqnos) != len(set(seqnos)) or (seqnos and machine.next_seqno <= max(seqnos)):
        result["S3_sequence_uniqueness"] = seqnos
    if selected.watermark > contiguous:
        result["S4_watermark_soundness"] = {
            "watermark": selected.watermark, "contiguous_sst_coverage": contiguous}
    if referenced_missing:
        result["S6_publication_ordering"] = referenced_missing
    return result


def correct_prefixes():
    machine = Machine()
    states = [("initial", machine)]
    machine = machine.append("a", "1")
    states.append(("wal_append_a", machine))
    machine = machine.sync_wal().acknowledge(1)
    states.append(("ack_a", machine))
    machine = machine.append("b", "2")
    states.append(("wal_append_b", machine))
    machine = machine.sync_wal().acknowledge(2)
    states.append(("ack_b", machine))
    machine = machine.begin_flush(tuple(machine.wal_durable), "flush-1.sst")
    states.append(("write_tmp", machine))
    machine = machine.sync_tmp("flush-1.sst")
    states.append(("sync_tmp", machine))
    machine = machine.rename("flush-1.sst")
    states.append(("rename", machine))
    machine = machine.sync_dir()
    states.append(("sync_dir", machine))
    machine = machine.manifest_update()
    states.append(("manifest_commit", machine))
    return states


def fault_scenarios():
    scenarios = {}
    machine = Machine().append("a", "1").acknowledge(1)
    scenarios["missing_wal_sync"] = [("ack_without_sync", machine)]

    machine = Machine().append("a", "1").sync_wal().acknowledge(1)
    machine = machine.begin_flush(tuple(machine.wal_durable), "flush-1.sst")
    machine = machine.sync_tmp("flush-1.sst").rename("flush-1.sst")
    scenarios["missing_dir_sync"] = [
        ("manifest_without_dir_sync", machine.manifest_update(allow_missing_dir=True))]

    machine = Machine().append("a", "1").append("b", "2").sync_wal().acknowledge(2)
    machine = machine.begin_flush((Record(2, "b", "2"),), "flush-2.sst")
    machine = machine.sync_tmp("flush-2.sst").rename("flush-2.sst").sync_dir()
    scenarios["watermark_crosses_hole"] = [
        ("watermark_two_without_one", machine.manifest_update(watermark=2))]
    return scenarios


def evaluate():
    rows = []
    for name, machine in correct_prefixes():
        found = violations(machine)
        rows.append({"scenario": "correct", "cut": name, "violations": found})
    for scenario, states in fault_scenarios().items():
        for name, machine in states:
            rows.append({"scenario": scenario, "cut": name, "violations": violations(machine)})
    return rows


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output")
    args = parser.parse_args()
    rows = evaluate()
    correct = [row for row in rows if row["scenario"] == "correct"]
    faulty = [row for row in rows if row["scenario"] != "correct"]
    summary = {
        "correct_cuts": len(correct),
        "correct_violations": sum(bool(row["violations"]) for row in correct),
        "fault_scenarios": len({row["scenario"] for row in faulty}),
        "fault_scenarios_detected": len({row["scenario"] for row in faulty if row["violations"]}),
        "rows": rows,
        "scope": "Bounded algebraic persistence model; not a proof of compiled code or a filesystem.",
    }
    text = json.dumps(summary, indent=2, sort_keys=True)
    if args.output:
        with open(args.output, "w", encoding="utf-8") as output:
            output.write(text + "\n")
    print(text)
    return 0 if summary["correct_violations"] == 0 and summary["fault_scenarios_detected"] == summary["fault_scenarios"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
