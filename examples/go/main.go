package main

import (
	"bytes"
	"errors"
	"fmt"
	"os"

	"github.com/ynishimura/koetaba/bindings/go"
)

func run(runtime, model string) (err error) {
	w, err := koetaba.NewWorker(runtime, model, 2)
	if err != nil {
		return err
	}
	defer func() { err = errors.Join(err, w.Close()) }()

	silence := make([]byte, koetaba.WindowBytes)
	loud := bytes.Repeat([]byte{0xff, 0x7f}, koetaba.WindowBytes/2)
	windows := []struct {
		stream int
		pcm    []byte
	}{{0, silence}, {1, loud}, {0, silence}}

	for token, window := range windows {
		if err := w.Submit(window.stream, uint64(token), window.pcm); err != nil {
			return err
		}
	}
	for range windows {
		r, err := w.Next()
		if err != nil {
			return err
		}
		if r.Err != nil {
			return fmt.Errorf("token %d: %w", r.Token, r.Err)
		}
		fmt.Printf("stream=%d token=%d score=%.8f\n", windows[r.Token].stream, r.Token, r.Score)
	}
	return nil
}

func main() {
	if len(os.Args) != 3 {
		fmt.Fprintln(os.Stderr, "usage: koetaba-go <onnxruntime-library> <silero-model>")
		os.Exit(2)
	}
	if err := run(os.Args[1], os.Args[2]); err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}
