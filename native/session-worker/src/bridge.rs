//! Private, line-framed JSON transport. The child moves the bootstrap pipes
//! away from its standard streams before it runs guest code.
use anyhow::{Context, Result, bail, ensure};
use serde_json::{Value, json};
use std::collections::HashMap;
use std::io::{BufRead, BufReader, Read, Write};
use std::path::Path;
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::{Arc, Mutex, mpsc};
use std::thread;
use std::time::Duration;

pub const SESSION: &str = "runtime-session";
pub type Host = dyn Fn(&str, &str, &str, &str) -> Result<String> + Send + Sync;

#[derive(Default)]
struct Calls {
    seq: u64,
    closed: bool,
    waiting: HashMap<u64, mpsc::Sender<Value>>,
}

struct Channel {
    input: Mutex<ChildStdin>,
    calls: Mutex<Calls>,
}

impl Channel {
    fn send(&self, frame: &Value) -> Result<()> {
        let mut bytes = serde_json::to_vec(frame)?;
        bytes.push(b'\n');
        self.input.lock().unwrap().write_all(&bytes)?;
        Ok(())
    }

    fn close(&self) {
        let mut calls = self.calls.lock().unwrap();
        calls.closed = true;
        calls.waiting.clear();
    }
}

pub struct Bridge {
    child: Mutex<Child>,
    channel: Arc<Channel>,
}

impl Bridge {
    pub fn spawn(python: &Path, root: &Path, host: Arc<Host>) -> Result<Self> {
        ensure!(
            python.is_absolute(),
            "Supply the absolute interpreter path."
        );
        let mut child = Command::new(python)
            .args(["-I", "-B", "-X", "frozen_modules=on"])
            .arg(root.join("vis-python/vis_child.py"))
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()
            .with_context(|| format!("Could not start Python at {}.", python.display()))?;
        let output = child.stdout.take().expect("Piped child output.");
        let channel = Arc::new(Channel {
            input: Mutex::new(child.stdin.take().expect("Piped child input.")),
            calls: Mutex::default(),
        });
        let bridge = Self {
            child: Mutex::new(child),
            channel: Arc::clone(&channel),
        };
        thread::Builder::new()
            .name("vis-python-reader".into())
            .spawn(move || {
                if let Err(error) = read_child(BufReader::new(output), &channel, &host) {
                    eprintln!("Python channel: {error:#}");
                }
                channel.close();
            })?;
        Ok(bridge)
    }

    fn begin(&self, mut frame: Value) -> Result<(u64, mpsc::Receiver<Value>)> {
        let (send, receive) = mpsc::channel();
        let id = {
            let mut calls = self.channel.calls.lock().unwrap();
            ensure!(!calls.closed, "The Python child closed its channel.");
            calls.seq += 1;
            let id = calls.seq;
            calls.waiting.insert(id, send);
            id
        };
        frame["id"] = json!(id);
        if let Err(error) = self.channel.send(&frame) {
            self.channel.calls.lock().unwrap().waiting.remove(&id);
            return Err(error);
        }
        Ok((id, receive))
    }

    fn finish(
        &self,
        (id, receive): (u64, mpsc::Receiver<Value>),
        timeout: Option<Duration>,
    ) -> Result<Value> {
        let reply = match timeout {
            Some(duration) => receive
                .recv_timeout(duration)
                .context("Python did not answer in time."),
            None => receive
                .recv()
                .context("The Python child closed its channel."),
        };
        self.channel.calls.lock().unwrap().waiting.remove(&id);
        let mut reply = reply?;
        if let Some(error) = reply["error"].as_str() {
            bail!("Python child: {error}");
        }
        Ok(reply["value"].take())
    }

    fn call(&self, frame: Value, timeout: Option<Duration>) -> Result<Value> {
        self.finish(self.begin(frame)?, timeout)
    }

    pub fn initialize(&self, root: &Path, scratch: &Path, limits: &Value) -> Result<()> {
        self.call(json!({"op": "initialize", "root": root, "scratch": scratch,
                         "limits": limits, "version": include_str!("../../../VIS_PYTHON_VERSION").trim()}), None)?;
        Ok(())
    }

    pub fn dump_stacks(&self) -> Result<Value> {
        self.call(json!({"op": "stacks"}), Some(Duration::from_millis(250)))
    }

    pub fn warm(&self) -> Result<()> {
        self.exec("import asyncio")
    }

    pub fn exec(&self, code: &str) -> Result<()> {
        self.call(json!({"op": "exec", "source": code}), None)?;
        Ok(())
    }

    pub fn value(&self, code: &str) -> Result<Value> {
        self.call(json!({"op": "value", "source": code}), None)
    }

    pub fn eval(
        &self,
        id: &str,
        source: &str,
        entry: std::sync::MutexGuard<'_, ()>,
    ) -> Result<Value> {
        // The cancel lane must write after this eval, even if it races its start.
        let request = self.begin(json!({"op": "eval", "block": id, "source": source}));
        drop(entry);
        self.finish(request?, None)
    }

    pub fn rpc_ready(&self, id: u64) -> Result<()> {
        self.channel
            .send(&json!({"op": "rpc_ready", "id": id.to_string()}))
    }

    pub fn interrupt(&self, id: &str) -> Result<()> {
        self.channel.send(&json!({"op": "cancel", "block": id}))
    }

    pub fn close(&self) {
        let mut child = self.child.lock().unwrap();
        let _ = child.kill();
        let _ = child.wait();
        self.channel.close();
    }
}

impl Drop for Bridge {
    fn drop(&mut self) {
        self.close();
    }
}

fn read_child(
    mut reader: impl std::io::BufRead,
    channel: &Arc<Channel>,
    host: &Arc<Host>,
) -> Result<()> {
    loop {
        let mut line = Vec::new();
        // A raw host reply may grow when escaped into the private envelope.
        if reader
            .by_ref()
            .take(64 << 20)
            .read_until(b'\n', &mut line)?
            == 0
        {
            return Ok(());
        }
        ensure!(
            line.last() == Some(&b'\n'),
            "Incomplete or oversized Python frame."
        );
        let frame: Value = serde_json::from_slice(&line)?;
        let id = frame["id"].as_u64().context("Missing Python frame ID.")?;
        if frame["kind"] == "host" {
            let tool = frame["tool"]
                .as_str()
                .context("Missing Python tool name.")?;
            // Output and async RPC bookkeeping are short. Preserve frame order
            // and keep reading while a synchronous host call waits for Vis.
            if matches!(
                tool,
                "__vis_package_output__"
                    | "__vis_rpc_start__"
                    | "__vis_rpc_take__"
                    | "__vis_rpc_cancel__"
            ) {
                answer_host(channel, host, id, &frame)?;
            } else {
                let (channel, host) = (Arc::clone(channel), Arc::clone(host));
                thread::Builder::new()
                    .name("vis-python-host-call".into())
                    .spawn(move || {
                        let _ = answer_host(&channel, &host, id, &frame);
                    })?;
            }
        } else if let Some(waiter) = channel.calls.lock().unwrap().waiting.remove(&id) {
            let _ = waiter.send(frame);
        }
    }
}

fn answer_host(channel: &Channel, host: &Arc<Host>, id: u64, frame: &Value) -> Result<()> {
    let field = |key| frame[key].as_str().context("Invalid Python host call.");
    let reply = match host(
        field("session")?,
        field("block")?,
        field("tool")?,
        field("payload")?,
    ) {
        Ok(text) => json!({"op": "host_reply", "id": id, "value": text}),
        Err(error) => json!({"op": "host_reply", "id": id, "error": error.to_string()}),
    };
    channel.send(&reply)
}

pub fn path(value: &Path) -> Result<&str> {
    value.to_str().context("Supply a UTF-8 path.")
}
