package main

import (
	"encoding/json"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"strings"

	"github.com/coreos/etcd/raft/raftpb"
	"github.com/coreos/etcd/wal"
	"github.com/coreos/etcd/wal/walpb"
)

type entry struct {
	Index uint64 `json:"index"`
	Term  uint64 `json:"term"`
	Data  string `json:"data"`
}

type result struct {
	Mode      string `json:"mode"`
	Metadata  string `json:"metadata,omitempty"`
	Entries   []entry `json:"entries"`
	Marks     []string `json:"marks,omitempty"`
	HardState map[string]uint64 `json:"hard_state,omitempty"`
	Error     string `json:"error,omitempty"`
}

func fail(mode string, err error) {
	_ = json.NewEncoder(os.Stdout).Encode(result{Mode: mode, Entries: []entry{}, Error: err.Error()})
	os.Exit(1)
}

func mark(name string) {
	target := os.Getenv("QWEN_NEW_DM_TARGET")
	if target == "" {
		fail("workload", fmt.Errorf("QWEN_NEW_DM_TARGET is required"))
	}
	command := exec.Command("dmsetup", "message", target, "0", "mark", name)
	if output, err := command.CombinedOutput(); err != nil {
		fail("workload", fmt.Errorf("mark %s: %w: %s", name, err, strings.TrimSpace(string(output))))
	}
}

func save(w *wal.WAL, index uint64, data string) error {
	state := raftpb.HardState{Term: 1}
	return w.Save(state, []raftpb.Entry{{Index: index, Term: 1, Data: []byte(data)}})
}

func main() {
	if len(os.Args) != 3 {
		fail("arguments", fmt.Errorf("usage: %s workload|reference|recover WAL_DIRECTORY", os.Args[0]))
	}
	mode, directory := os.Args[1], os.Args[2]
	if mode == "recover" {
		w, err := wal.Open(directory, walpb.Snapshot{})
		if err != nil {
			fail(mode, err)
		}
		metadata, state, entries, err := w.ReadAll()
		if err != nil {
			fail(mode, err)
		}
		output := result{Mode: mode, Metadata: string(metadata), Entries: []entry{},
			HardState: map[string]uint64{"term": state.Term, "vote": state.Vote, "commit": state.Commit}}
		for _, item := range entries {
			output.Entries = append(output.Entries, entry{Index: item.Index, Term: item.Term, Data: string(item.Data)})
		}
		stateJSON, _ := json.Marshal(state)
		fmt.Fprintf(os.Stderr, "QWEN_NEW_HARD_STATE:%s\n", stateJSON)
		if err := json.NewEncoder(os.Stdout).Encode(output); err != nil {
			fail(mode, err)
		}
		return
	}
	if mode != "workload" && mode != "reference" {
		fail(mode, fmt.Errorf("unknown mode %q", mode))
	}
	wal.SegmentSizeBytes = 4096
	metadata := "qwen-new-etcd-6368"
	w, err := wal.Create(directory, []byte(metadata))
	if err != nil {
		fail(mode, err)
	}
	parent, err := os.Open(filepath.Dir(directory))
	if err != nil {
		fail(mode, err)
	}
	if err := parent.Sync(); err != nil {
		fail(mode, err)
	}
	if err := parent.Close(); err != nil {
		fail(mode, err)
	}
	if err := save(w, 1, "alpha"); err != nil {
		fail(mode, err)
	}
	if err := save(w, 2, strings.Repeat("r", 4000)); err != nil {
		fail(mode, err)
	}
	if mode == "workload" {
		mark("ready")
	}
	if os.Getenv("QWEN_NEW_REFERENCE_LAST_INDEX") != "2" {
		if err := save(w, 3, "beta"); err != nil {
			fail(mode, err)
		}
	}
	if mode == "workload" {
		mark("acknowledged")
	} else {
		dir, err := os.Open(directory)
		if err != nil {
			fail(mode, err)
		}
		if err := dir.Sync(); err != nil {
			fail(mode, err)
		}
		if err := dir.Close(); err != nil {
			fail(mode, err)
		}
	}
	output := result{Mode: mode, Entries: []entry{}}
	if mode == "workload" {
		output.Marks = []string{"ready", "acknowledged"}
	}
	if err := json.NewEncoder(os.Stdout).Encode(output); err != nil {
		fail(mode, err)
	}
}
