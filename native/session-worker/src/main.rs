mod bridge;
mod peer;
mod session;
mod transfer;

use anyhow::{Context, Result, ensure};
use serde_json::Value;
use std::io::BufReader;
use std::path::Path;
use std::sync::{Arc, mpsc};
use std::{env, thread};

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
                for message in receive {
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
    let (cancel, cancels) = mpsc::sync_channel::<Value>(1);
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
            Some("cancel") => match cancel.try_send(message) {
                Ok(()) => (),
                Err(mpsc::TrySendError::Full(message)) => peer.answer(
                    &message,
                    session::failure("cancel_pending", "A cancel is already pending."),
                )?,
                Err(mpsc::TrySendError::Disconnected(_)) => {
                    anyhow::bail!("The cancel lane stopped.")
                }
            },
            Some("dump_stacks") => peer.answer(&message, session.dump_stacks())?,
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

fn main() -> Result<()> {
    serve()
}
