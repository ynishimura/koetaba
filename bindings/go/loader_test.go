package koetaba

import (
	"os"
	"os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
)

func TestLibraryConfiguration(t *testing.T) {
	for _, name := range []string{"", "koetaba.so", "./libkoetaba_go.dylib"} {
		t.Setenv("KOETABA_LIBRARY", name)
		if _, err := NewWorker("runtime", "model", 1); err == nil || !strings.Contains(err.Error(), "KOETABA_LIBRARY") {
			t.Fatalf("expected a path error for %q, got %v", name, err)
		}
	}
	if _, err := NewWorkerWithLibrary("/tmp/bad\x00name", "runtime", "model", 1); err == nil || !strings.Contains(err.Error(), "NUL") {
		t.Fatalf("expected a truncated path error, got %v", err)
	}
	missing := filepath.Join(t.TempDir(), "missing.so")
	if _, err := NewWorkerWithLibrary(missing, "runtime", "model", 1); err == nil || !strings.Contains(err.Error(), "missing.so") {
		t.Fatalf("expected a missing library error, got %v", err)
	}
}

func TestLibraryCompatibility(t *testing.T) {
	flag := "-shared"
	if runtime.GOOS == "darwin" {
		flag = "-dynamiclib"
	}
	for _, tc := range []struct{ source, want string }{
		{"int unrelated(void) { return 0; }", "kt_abi_version"},
		{"unsigned kt_abi_version(void) { return 2; }", "ABI 2"},
		{"unsigned kt_abi_version(void) { return 1; }", "kt_open"},
	} {
		name := filepath.Join(t.TempDir(), "wrong.so")
		cmd := exec.Command("cc", flag, "-fPIC", "-x", "c", "-", "-o", name)
		cmd.Stdin = strings.NewReader(tc.source)
		if out, err := cmd.CombinedOutput(); err != nil {
			t.Fatalf("compile test library: %v: %s", err, out)
		}
		if _, err := bindLibrary(name); err == nil || !strings.Contains(err.Error(), tc.want) {
			t.Fatalf("expected %q, got %v", tc.want, err)
		}
	}
}

func TestExplicitLibraryAndReopen(t *testing.T) {
	library := os.Getenv("KOETABA_LIBRARY")
	runtime, model := os.Getenv("ORT_LIBRARY"), os.Getenv("SILERO_MODEL")
	if runtime == "" || model == "" {
		t.Skip("set ORT_LIBRARY and SILERO_MODEL to run native inference")
	}
	t.Setenv("KOETABA_LIBRARY", "")
	alias := filepath.Join(t.TempDir(), "alias")
	if err := os.Symlink(library, alias); err != nil {
		t.Fatal(err)
	}
	for _, path := range []string{library, alias} {
		w, err := NewWorkerWithLibrary(path, runtime, model, 1)
		if err != nil {
			t.Fatal(err)
		}
		if err := w.Submit(0, 42, make([]byte, WindowBytes)); err != nil {
			t.Fatal(err)
		}
		readScore(t, w, 42)
		if err := w.Close(); err != nil {
			t.Fatal(err)
		}
	}
	// Closing a worker must not make it possible to load another copy of
	// Rust's process-wide ONNX Runtime environment.
	other := filepath.Join(t.TempDir(), "other")
	if err := os.WriteFile(other, nil, 0o600); err != nil {
		t.Fatal(err)
	}
	if _, err := NewWorkerWithLibrary(other, runtime, model, 1); err == nil || !strings.Contains(err.Error(), "already loaded") {
		t.Fatalf("expected a library conflict, got %v", err)
	}
}
