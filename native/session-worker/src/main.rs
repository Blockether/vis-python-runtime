mod bridge;
mod peer;
mod session;
mod transfer;

use anyhow::{Context, Result, ensure};
use serde_json::Value;
use std::io::BufReader;
use std::path::Path;
use std::sync::mpsc::RecvTimeoutError;
use std::sync::{Arc, mpsc};
use std::time::Duration;
use std::{env, thread};

/// The host sends its start requests (hello, tool bindings, state) one after the
/// other. After this quiet time, the worker does the first-block imports.
const WARM_AFTER: Duration = Duration::from_millis(10);

fn serve() -> Result<()> {
    let args: Vec<_> = env::args_os().skip(1).collect();
    let [socket, scratch, root] = args.as_slice() else {
        anyhow::bail!("Usage: vis-python-session CONTROL_SOCKET SCRATCH_DIR RUNTIME_DIR");
    };
    // Connect first so the host can distinguish a spawn failure from a failed hello.
    let socket = peer::Socket::connect(Path::new(socket))?;
    let mut reader = BufReader::new(socket.try_clone()?);
    let scratch = std::path::absolute(scratch)?;
    let root = std::path::absolute(root)?;
    let peer = Arc::new(peer::Peer::new(socket));
    let session = session::Session::start(root, scratch, Arc::clone(&peer))?;
    let (send, receive) = mpsc::channel::<Value>();
    let lane = Arc::clone(&session);
    thread::Builder::new()
        .name("vis-runtime-session".into())
        .spawn(move || {
            let result = (|| {
                let mut cold = true;
                loop {
                    let message = if cold && lane.started() {
                        match receive.recv_timeout(WARM_AFTER) {
                            Ok(message) => message,
                            Err(RecvTimeoutError::Timeout) => {
                                cold = false;
                                lane.warm();
                                continue;
                            }
                            Err(RecvTimeoutError::Disconnected) => break,
                        }
                    } else {
                        match receive.recv() {
                            Ok(message) => message,
                            Err(_) => break,
                        }
                    };
                    let stop = message["op"] == "stop";
                    lane.peer.answer(
                        &message,
                        match lane.answer(&message) {
                            Ok(reply) => reply,
                            Err(error) => {
                                let reply = session::failure(
                                    "worker_failure",
                                    "The worker could not complete the request.",
                                );
                                let _ = lane.peer.answer(&message, reply);
                                return Err(error);
                            }
                        },
                    )?;
                    if stop {
                        lane.peer.close();
                        break;
                    }
                }
                Ok::<_, anyhow::Error>(())
            })();
            if result.is_err() {
                lane.peer.close();
            }
        })?;
    // A native call can keep the GIL and block CPython's interrupt API.
    // Keep that wait off the reader so it can still sample the stacks.
    let (cancel, cancels) = mpsc::channel::<Value>();
    let lane = Arc::clone(&session);
    thread::Builder::new()
        .name("vis-runtime-cancel".into())
        .spawn(move || {
            for message in cancels {
                if lane
                    .cancel(&message)
                    .and_then(|result| lane.peer.answer(&message, result))
                    .is_err()
                {
                    lane.peer.close();
                    break;
                }
            }
        })?;
    while let Some(line) = peer::read_line(&mut reader)? {
        if line.trim().is_empty() {
            continue;
        }
        let message: Value = serde_json::from_str(&line)?;
        ensure!(message.is_object(), "Expected one control frame object.");
        match message["op"].as_str() {
            None | Some("") => peer.complete(&message, line),
            Some("cancel") => cancel.send(message).context("The cancel lane stopped.")?,
            Some("dump_stacks") => peer.answer(&message, session.dump_stacks())?,
            // The lane runs the parked block, so the reader answers the park.
            Some("park_eval" | "resume_eval") => peer.answer(&message, session.park(&message))?,
            Some("eval") if !session.enqueue(&message) => peer.answer(
                &message,
                session::failure(
                    "duplicate_block",
                    "An eval with this block ID is already queued or active.",
                ),
            )?,
            Some(_) => send.send(message).context("The session lane stopped.")?,
        }
    }
    // Do not join the lane. If the host is gone, no guest work can keep this process alive.
    peer.close();
    Ok(())
}

unsafe extern "C" {
    fn _exit(status: i32) -> !;
}

fn main() {
    let status = match serve() {
        Ok(()) => 0,
        Err(error) => {
            eprintln!("Error: {error:?}");
            1
        }
    };
    let _ = std::io::Write::flush(&mut std::io::stderr());
    // Skip the C exit handlers. The OpenSSL in libpython frees its state in one,
    // while a lane thread that ends at the same time frees its own thread state
    // in a thread destructor. The two race, and the worker crashed with SIGSEGV
    // after a clean stop. The worker has nothing to flush: the peer is closed.
    unsafe { _exit(status) }
}
