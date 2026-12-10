//! One socket, with a reader independent of the interpreter lane.
use anyhow::{Context, Result, ensure};
use serde::Serialize;
use serde_json::{Value, value::RawValue};
use std::collections::HashMap;
use std::io::{BufRead, Read, Write};
use std::net::Shutdown;
#[cfg(unix)]
pub use std::os::unix::net::UnixStream as Socket;
use std::sync::{Mutex, mpsc};
#[cfg(windows)]
pub use uds_windows::UnixStream as Socket;

const MAX_FRAME: u64 = 20 << 20;
const MAX_PENDING: usize = 128;

pub fn read_line(reader: &mut impl BufRead) -> Result<Option<String>> {
    let mut bytes = Vec::new();
    let size = reader.take(MAX_FRAME + 1).read_until(b'\n', &mut bytes)?;
    if size == 0 {
        return Ok(None);
    }
    ensure!(
        bytes.pop() == Some(b'\n'),
        "The control frame is incomplete or too large."
    );
    Ok(Some(String::from_utf8(bytes)?))
}

enum Pending {
    Wait(mpsc::Sender<String>),
    Poll(Option<String>),
}

#[derive(Default)]
struct Calls {
    sequence: u64,
    closed: bool,
    pending: HashMap<u64, Pending>,
}

#[derive(Serialize)]
struct Call<'a> {
    id: u64,
    op: &'static str,
    call: &'a str,
    service: &'a str,
    payload: &'a RawValue,
}

pub struct Peer {
    socket: Socket,
    writes: Mutex<()>,
    calls: Mutex<Calls>,
}

impl Peer {
    pub fn new(socket: Socket) -> Self {
        Self {
            socket,
            writes: Mutex::new(()),
            calls: Mutex::default(),
        }
    }

    pub fn send(&self, frame: &impl Serialize) -> Result<()> {
        let writes = self.writes.lock().unwrap();
        self.send_locked(frame, &writes)
    }

    fn send_locked(
        &self,
        frame: &impl Serialize,
        _writes: &std::sync::MutexGuard<'_, ()>,
    ) -> Result<()> {
        let mut bytes = serde_json::to_vec(frame)?;
        ensure!(
            bytes.len() as u64 <= MAX_FRAME,
            "The control frame is too large."
        );
        bytes.push(b'\n');
        (&self.socket).write_all(&bytes)?;
        Ok(())
    }

    pub fn answer(&self, message: &Value, mut reply: Value) -> Result<()> {
        reply["id"] = message["id"].clone();
        self.send(&reply)
    }

    fn request(
        &self,
        block: &str,
        tool: &str,
        payload: &RawValue,
        pending: Pending,
    ) -> Result<u64> {
        // The gateway requires reverse IDs to increase in wire order.
        let writes = self.writes.lock().unwrap();
        let id = {
            let mut calls = self.calls.lock().unwrap();
            ensure!(!calls.closed, "The host closed the control connection.");
            ensure!(
                calls.pending.len() < MAX_PENDING,
                "Too many pending host requests."
            );
            calls.sequence += 1;
            let id = calls.sequence;
            calls.pending.insert(id, pending);
            id
        };
        let result = self.send_locked(
            &Call {
                id,
                op: "host_call",
                call: block,
                service: tool,
                payload,
            },
            &writes,
        );
        if result.is_err() {
            self.calls.lock().unwrap().pending.remove(&id);
        }
        result.map(|()| id)
    }

    pub fn wait(&self, block: &str, tool: &str, payload: &RawValue) -> Result<String> {
        let (send, receive) = mpsc::channel();
        self.request(block, tool, payload, Pending::Wait(send))?;
        receive
            .recv()
            .context("The host closed the control connection.")
    }

    pub fn start(&self, block: &str, tool: &str, payload: &RawValue) -> Result<String> {
        Ok(self
            .request(block, tool, payload, Pending::Poll(None))?
            .to_string())
    }

    pub fn local(&self, text: String) -> Result<String> {
        let mut calls = self.calls.lock().unwrap();
        ensure!(!calls.closed, "The host closed the control connection.");
        ensure!(
            calls.pending.len() < MAX_PENDING,
            "Too many pending host requests."
        );
        calls.sequence += 1;
        let id = calls.sequence;
        calls.pending.insert(id, Pending::Poll(Some(text)));
        Ok(id.to_string())
    }

    pub fn take(&self, id: u64, cancel: bool) -> Result<String> {
        let mut calls = self.calls.lock().unwrap();
        match calls.pending.get(&id) {
            Some(Pending::Poll(None)) if !cancel => return Ok(String::new()),
            Some(Pending::Poll(_)) => {}
            _ => anyhow::bail!("This interpreter has no such host request."),
        }
        match calls.pending.remove(&id) {
            Some(Pending::Poll(reply)) => Ok(reply.unwrap_or_default()),
            _ => unreachable!(),
        }
    }

    /// Return the ID when an async RPC waiter may now take its reply.
    pub fn complete(&self, message: &Value, raw: String) -> Option<u64> {
        if let Some(id) = message["id"].as_u64() {
            let mut calls = self.calls.lock().unwrap();
            match calls.pending.get_mut(&id) {
                Some(Pending::Poll(reply @ None)) => {
                    *reply = Some(raw);
                    return Some(id);
                }
                Some(Pending::Wait(_)) => {
                    if let Some(Pending::Wait(send)) = calls.pending.remove(&id) {
                        let _ = send.send(raw);
                    }
                }
                _ => {}
            }
        }
        None
    }

    pub fn close(&self) {
        let _ = self.socket.shutdown(Shutdown::Both);
        let mut calls = self.calls.lock().unwrap();
        calls.closed = true;
        calls.pending.clear();
    }
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;
    use std::io::{BufReader, Cursor};
    use std::sync::Arc;
    use std::thread;

    #[test]
    fn parallel_calls_keep_wire_order_and_raw_payload() {
        let (socket, reader) = Socket::pair().unwrap();
        let peer = Arc::new(Peer::new(socket));
        let mut reader = BufReader::new(reader);
        thread::scope(|scope| {
            for _ in 0..8 {
                let peer = Arc::clone(&peer);
                scope.spawn(move || {
                    let payload =
                        serde_json::from_str::<&RawValue>(r#"{"z": 1e1, "a": []}"#).unwrap();
                    for _ in 0..8 {
                        peer.start("active", "sample/answer", payload).unwrap();
                    }
                });
            }
            for expected in 1..=64 {
                let line = read_line(&mut reader).unwrap().unwrap();
                let frame: Value = serde_json::from_str(&line).unwrap();
                assert_eq!(frame["id"], expected);
                assert!(line.contains(r#""payload":{"z": 1e1, "a": []}"#));
            }
        });
    }

    #[test]
    fn frames_require_a_delimiter_within_the_byte_limit() {
        assert_eq!(
            read_line(&mut Cursor::new(b"ok\n")).unwrap().as_deref(),
            Some("ok")
        );
        assert!(read_line(&mut Cursor::new(b"unfinished")).is_err());
        let mut oversized = std::io::repeat(b'a')
            .take(MAX_FRAME + 1)
            .chain(Cursor::new(b"\n"));
        assert!(read_line(&mut BufReader::new(&mut oversized)).is_err());
    }

    #[test]
    fn pending_replies_keep_the_host_json_and_settle_once() {
        let (socket, _reader) = Socket::pair().unwrap();
        let peer = Peer::new(socket);
        let payload = serde_json::from_str::<&RawValue>("{}").unwrap();
        let id = peer
            .start("active", "sample/answer", payload)
            .unwrap()
            .parse()
            .unwrap();
        assert_eq!(peer.take(id, false).unwrap(), "");
        let reply = r#"{"value": {"z": 1e1, "y": null}, "id": 1}"#;
        assert_eq!(
            peer.complete(&serde_json::from_str(reply).unwrap(), reply.into()),
            Some(id)
        );
        assert_eq!(peer.take(id, false).unwrap(), reply);
        assert_eq!(
            peer.complete(&serde_json::from_str(reply).unwrap(), reply.into()),
            None
        );
        assert!(peer.take(id, false).is_err());
    }
}
