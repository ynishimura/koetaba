package livekitvad

/*
#cgo darwin,arm64 CFLAGS: -I/opt/homebrew/include
#cgo darwin,arm64 LDFLAGS: -L/opt/homebrew/lib
#cgo LDFLAGS: -lopus
#include <opus/opus.h>

static int reset_decoder(OpusDecoder *decoder) {
    return opus_decoder_ctl(decoder, OPUS_RESET_STATE);
}
*/
import "C"

import (
	"encoding/binary"
	"errors"
	"unsafe"
)

// Each track has its own decoder. libopus downmixes and resamples directly
// to Koetaba's input format. A packet can contain up to 120 ms of audio.
type decoder struct {
	handle  *C.OpusDecoder
	samples [1920]C.opus_int16
	pcm     [3840]byte
}

func newDecoder() (*decoder, error) {
	var code C.int
	h := C.opus_decoder_create(16000, 1, &code)
	if code != C.OPUS_OK {
		return nil, errors.New(C.GoString(C.opus_strerror(code)))
	}
	return &decoder{handle: h}, nil
}

// Only decode's returned prefix is read, so the scratch buffers can stay allocated.
func (d *decoder) reset() error {
	if code := C.reset_decoder(d.handle); code != C.OPUS_OK {
		return errors.New(C.GoString(C.opus_strerror(code)))
	}
	return nil
}

// libopus permits omitting encoded packets of two bytes or less during DTX.
// Check the framing so truncated input still goes through the decoder error path.
func isDTX(payload []byte) bool {
	if len(payload) > 2 {
		return false
	}
	var sizes [48]C.opus_int16
	return C.opus_packet_parse((*C.uchar)(unsafe.Pointer(&payload[0])), C.opus_int32(len(payload)), nil, nil, &sizes[0], nil) > 0
}

// The returned slice is valid until the next decode on this track.
func (d *decoder) decode(payload []byte) ([]byte, error) {
	if len(payload) == 0 {
		return nil, errors.New("empty Opus packet")
	}
	n := int(C.opus_decode(d.handle, (*C.uchar)(unsafe.Pointer(&payload[0])), C.opus_int32(len(payload)), &d.samples[0], C.int(len(d.samples)), 0))
	if n < 0 {
		return nil, errors.New(C.GoString(C.opus_strerror(C.int(n))))
	}
	for i, x := range d.samples[:n] {
		binary.LittleEndian.PutUint16(d.pcm[2*i:], uint16(x))
	}
	return d.pcm[:2*n], nil
}

func (d *decoder) close() { C.opus_decoder_destroy(d.handle) }
