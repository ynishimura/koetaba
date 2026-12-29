package koetaba

// A slot retains at most one partial window between packets.
type pcmFrame struct {
	buf  [WindowBytes]byte
	used int
}

// PushPCM accepts arbitrary audio chunks and buffers a trailing partial window
// per stream. It assigns consecutive tokens starting at first to complete windows.
// The windows count includes every accepted window, even on error. Retry
// pcm[consumed:] with first + uint64(windows).
func (w *Worker) PushPCM(stream int, first uint64, pcm []byte) (consumed, windows int, err error) {
	w.mu.Lock()
	defer w.mu.Unlock()
	if err := w.checkStreamLocked(stream); err != nil {
		return 0, 0, err
	}
	f := &w.frames[stream]
	for len(pcm) >= len(f.buf)-f.used {
		take := len(f.buf) - f.used
		window := pcm[:take]
		if f.used > 0 {
			// Keep used unchanged until the worker accepts the window.
			copy(f.buf[f.used:], window)
			window = f.buf[:]
		}
		if err := w.submitLocked(stream, first+uint64(windows), window); err != nil {
			return consumed, windows, err
		}
		f.used = 0
		consumed += take
		windows++
		pcm = pcm[take:]
	}
	f.used += copy(f.buf[f.used:], pcm)
	return consumed + len(pcm), windows, nil
}
