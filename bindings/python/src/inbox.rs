//! Unix asyncio wakeup. One byte signals a nonempty queue, regardless of
//! how many batches finish before the loop next runs.
use super::Completion;
use std::{
    io::{self, Read, Write},
    os::{fd::AsRawFd, unix::net::UnixStream},
    sync::Mutex,
};

pub(super) struct Inbox {
    reader: UnixStream,
    writer: UnixStream,
    ready: Mutex<Vec<Completion>>,
}

impl Inbox {
    pub fn new() -> io::Result<Self> {
        let (reader, writer) = UnixStream::pair()?;
        reader.set_nonblocking(true)?;
        Ok(Self {
            reader,
            writer,
            ready: Mutex::default(),
        })
    }

    pub fn fileno(&self) -> i32 {
        self.reader.as_raw_fd()
    }

    pub fn push(&self, batch: Completion) {
        let mut ready = self.ready.lock().unwrap();
        ready.push(batch);
        if ready.len() == 1 {
            // Both endpoints live with this inbox. At most one byte is
            // outstanding, and the reader never needs to acquire the GIL
            // on behalf of the worker.
            (&self.writer).write_all(&[1]).expect("inbox wakeup");
        }
    }

    pub fn drain(&self) -> io::Result<Vec<Completion>> {
        // Consume the signal and swap the queue under the same lock as
        // push, so an arrival during the swap cannot lose its wakeup.
        let mut ready = self.ready.lock().unwrap();
        if ready.is_empty() {
            return Ok(Vec::new());
        }
        (&self.reader).read_exact(&mut [0])?;
        Ok(std::mem::take(&mut *ready))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn wakes_once_per_burst_and_rearms_after_drain() {
        let inbox = Inbox::new().unwrap();
        for id in 0..1000 {
            inbox.push((vec![id], vec![0.5], None, None));
        }
        let batches = inbox.drain().unwrap();
        assert_eq!(batches.len(), 1000);
        assert!(batches.iter().enumerate().all(|(i, b)| b.0 == [i as u64]));
        assert_eq!(
            (&inbox.reader).read(&mut [0]).unwrap_err().kind(),
            io::ErrorKind::WouldBlock
        );
        assert!(inbox.drain().unwrap().is_empty());
        inbox.push((vec![1000], vec![], Some("failed".into()), None));
        assert_eq!(inbox.drain().unwrap()[0].2.as_deref(), Some("failed"));
    }
}
