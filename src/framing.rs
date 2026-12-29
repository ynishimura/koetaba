use std::fmt;

/// Splits mono PCM16LE into consecutive 32 ms windows.
///
/// [`new`](Self::new) returns 512 samples (1,024 bytes) at 16 kHz and
/// [`new_8khz`](PcmFramer::new_8khz) 256 samples (512 bytes) at 8 kHz.
/// Keep one framer per [`Stream`](crate::Stream). Chunks may end in the middle
/// of a sample. Complete windows within a chunk are borrowed directly, and
/// only a window spanning chunks needs the fixed-size buffer.
///
/// ```
/// use koetaba::PcmFramer;
///
/// let mut frames = PcmFramer::new();
/// let mut packet = &[0; 1920][..]; // 60 ms
/// let mut windows = 0;
/// frames.push(&mut packet, |window| {
///     assert_eq!(window.len(), 1024);
///     windows += 1;
///     Ok::<_, ()>(())
/// }).unwrap();
/// assert!(packet.is_empty());
/// assert_eq!(windows, 1);
/// assert_eq!(frames.finish().len(), 896); // last 28 ms
/// ```
pub struct PcmFramer<const WINDOW_BYTES: usize = 1024> {
    buffer: [u8; WINDOW_BYTES],
    used: usize,
}

// Keep call audio out of application logs.
impl<const WINDOW_BYTES: usize> fmt::Debug for PcmFramer<WINDOW_BYTES> {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("PcmFramer")
            .field("buffered", &self.used)
            .finish_non_exhaustive()
    }
}

impl Default for PcmFramer {
    fn default() -> Self {
        Self::new()
    }
}

impl PcmFramer {
    /// Start with no buffered audio at 16 kHz.
    pub fn new() -> Self {
        Self::empty()
    }
}

impl PcmFramer<512> {
    /// Start with no buffered audio at 8 kHz, for a worker with that
    /// [`sample_rate`](crate::WorkerConfig::sample_rate).
    pub fn new_8khz() -> Self {
        Self::empty()
    }
}

impl<const WINDOW_BYTES: usize> PcmFramer<WINDOW_BYTES> {
    fn empty() -> Self {
        Self {
            buffer: [0; WINDOW_BYTES],
            used: 0,
        }
    }

    /// Send complete windows in order, buffering any trailing bytes on success.
    ///
    /// On success `input` is empty. If `send` returns an error, `input` starts
    /// at the first unaccepted byte of this chunk. A prefix from an earlier
    /// chunk stays buffered. Retry with the same framer and remaining `input`
    /// once the receiver has capacity.
    ///
    /// ```
    /// use koetaba::{PcmFramer, Stream, SubmitError};
    ///
    /// fn forward(framer: &mut PcmFramer, stream: &Stream, input: &mut &[u8],
    ///            next_token: &mut u64) -> Result<(), SubmitError> {
    ///     framer.push(input, |window| {
    ///         stream.submit(*next_token, window)?;
    ///         *next_token += 1;
    ///         Ok(())
    ///     })
    /// }
    /// ```
    pub fn push<E>(
        &mut self,
        input: &mut &[u8],
        mut send: impl FnMut(&[u8; WINDOW_BYTES]) -> Result<(), E>,
    ) -> Result<(), E> {
        let needed = WINDOW_BYTES - self.used;
        if self.used > 0 && input.len() >= needed {
            let (head, rest) = input.split_at(needed);
            self.buffer[self.used..].copy_from_slice(head);
            send(&self.buffer)?;
            self.used = 0;
            *input = rest;
        }
        while let Some((window, rest)) = input.split_first_chunk() {
            send(window)?;
            *input = rest;
        }
        let end = self.used + input.len();
        self.buffer[self.used..end].copy_from_slice(input);
        self.used = end;
        *input = &[];
        Ok(())
    }

    /// Return the unpadded tail, shorter than a window, and reset the framer for reuse.
    /// An odd length means the last sample is incomplete.
    pub fn finish(&mut self) -> &[u8] {
        let len = std::mem::take(&mut self.used);
        &self.buffer[..len]
    }
}

#[cfg(test)]
mod tests {
    use crate::PcmFramer;

    fn feed(framer: &mut PcmFramer, mut chunk: &[u8], output: &mut Vec<u8>) {
        framer
            .push(&mut chunk, |window| {
                output.extend_from_slice(window);
                Ok::<_, ()>(())
            })
            .unwrap();
        assert!(chunk.is_empty());
    }

    #[test]
    fn transport_frames_and_split_samples_match_contiguous_pcm() {
        let pcm: Vec<_> = (0i16..5000).flat_map(i16::to_le_bytes).collect();
        let end = pcm.len() / 1024 * 1024;
        // 10, 20 and 60 ms at 16 kHz, plus byte splits and larger reads.
        for size in [320, 640, 1920, 1, 317, 1023, 1024, 1025, 4096] {
            let mut framer = PcmFramer::new();
            let mut output = Vec::new();
            for chunk in pcm.chunks(size) {
                feed(&mut framer, chunk, &mut output);
            }
            assert_eq!(output, pcm[..end]);
            assert_eq!(framer.finish(), &pcm[end..]);
        }
    }

    #[test]
    fn retry_starts_at_the_first_rejected_window() {
        let pcm: Vec<_> = (0i16..1600).flat_map(i16::to_le_bytes).collect();
        let mut framer = PcmFramer::new();
        let mut output = Vec::new();
        feed(&mut framer, &pcm[..511], &mut output);
        let mut rest = &pcm[511..];

        // Reject the window spanning both chunks, then accept exactly one.
        assert_eq!(framer.push(&mut rest, |_| Err("full")), Err("full"));
        assert_eq!(rest, &pcm[511..]);
        let result = framer.push(&mut rest, |window| {
            if !output.is_empty() {
                return Err("full");
            }
            output.extend_from_slice(window);
            Ok(())
        });
        assert_eq!(result, Err("full"));
        assert_eq!(rest, &pcm[1024..]);

        feed(&mut framer, rest, &mut output);
        assert_eq!(output, pcm[..3072]);
        assert_eq!(framer.finish(), &pcm[3072..]);
    }

    #[test]
    fn interleaved_calls_and_reuse_after_finish_keep_tails_separate() {
        let mut a = PcmFramer::new();
        let mut b = PcmFramer::new();
        let mut output = Vec::new();
        feed(&mut a, &[1; 321], &mut output);
        feed(&mut b, &[2; 640], &mut output);
        feed(&mut a, &[], &mut output);
        assert_eq!(a.finish(), &[1; 321]);
        assert!(a.finish().is_empty());

        feed(&mut a, &[3; 1024], &mut output);
        feed(&mut b, &[2; 384], &mut output);
        assert_eq!(&output[..1024], &[3; 1024]);
        assert_eq!(&output[1024..], &[2; 1024]);
        assert!(a.finish().is_empty());
        assert!(b.finish().is_empty());
    }

    #[test]
    fn random_chunks_and_rejections_lose_no_audio() {
        for seed in 0..500 {
            let mut random = crate::random(seed);
            let pcm: Vec<_> = (0..random(9000)).map(|_| random(256) as u8).collect();
            let end = pcm.len() / 1024 * 1024;
            let mut framer = PcmFramer::new();
            let mut output = Vec::new();
            let mut rest = &pcm[..];
            while !rest.is_empty() {
                let (mut chunk, after) = rest.split_at(random(3000).min(rest.len()));
                // A full queue can reject any window. Retry with what is left.
                while framer
                    .push(&mut chunk, |window| {
                        if random(3) == 0 {
                            return Err(());
                        }
                        output.extend_from_slice(window);
                        Ok(())
                    })
                    .is_err()
                {}
                assert!(chunk.is_empty(), "seed {seed}");
                rest = after;
            }
            assert!(output == pcm[..end], "seed {seed}");
            assert_eq!(framer.finish(), &pcm[end..], "seed {seed}");
        }
    }
}
