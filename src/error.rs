use std::fmt;

/// Why a [`Stream`](crate::Stream) did not accept a window.
///
/// A rejected window leaves the stream's history unchanged, and its token
/// produces no completion.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[non_exhaustive]
pub enum SubmitError {
    /// Too many windows are waiting. Retry this one before any later window.
    QueueFull,
    /// The window was not exactly 512 PCM16LE samples (1,024 bytes), or 256
    /// samples (512 bytes) for a worker at 8 kHz.
    WindowSize,
    /// The worker closed or stopped. Its streams accept no more work.
    Closed,
    /// Only the native backend scores on the calling thread.
    Unsupported,
}

impl fmt::Display for SubmitError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(match self {
            Self::QueueFull => "inference queue full",
            Self::WindowSize => "expected 512 PCM16LE samples, or 256 at 8 kHz",
            Self::Closed => "worker closed",
            Self::Unsupported => "only the native backend scores on the calling thread",
        })
    }
}

impl std::error::Error for SubmitError {}

/// A failure to start a [`Worker`](crate::Worker), run the model or shut down.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Error(String);

impl Error {
    pub(crate) fn new(message: impl ToString) -> Self {
        Self(message.to_string())
    }
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for Error {}
