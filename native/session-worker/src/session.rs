//! One serial guest lane. The reader can cancel an active block or settle a host call.
use crate::bridge::{Bridge, SESSION};
use crate::peer::Peer;
use crate::transfer::Transfer;
use anyhow::{Context, Result, ensure};
use serde::Deserialize;
use serde_json::{Value, json, value::RawValue};
use std::cell::RefCell;
use std::collections::{HashMap, HashSet};
use std::ffi::{CStr, c_char, c_int};
use std::path::PathBuf;
use std::sync::{Arc, Mutex, OnceLock};
use std::time::Instant;
use std::{fs, panic, ptr, thread, time::Duration};

const OUTPUT: &str = "__vis_package_output__";
// The guest joins small writes, so a block uses few frames. The host reads at most
// 4096 frames for one request; keep room for host calls.
const OUTPUT_BYTES: usize = 8 * 1024 * 1024;
const OUTPUT_FRAMES: usize = 2048;
/// The longest park the host may ask for, as in the session protocol schema.
const PARK_BUDGET_MS: u64 = 1_810_000;
const SHIMS: &[&str] = &[
    "attach",
    "get_attachment",
    "list_attachments",
    "read_attachment",
    "show_attachment",
];
static HOST: OnceLock<Arc<Session>> = OnceLock::new();

pub fn value(body: Value) -> Value {
    json!({"value": body})
}
fn empty() -> Value {
    value(json!({}))
}
pub fn failure(code: &str, message: &str) -> Value {
    json!({"error": {"code": code, "message": message}})
}
fn eval_error(code: &str, message: &str) -> Value {
    value(json!({"stdout": "", "settled": true, "error": {"code": code, "message": message}}))
}
fn invalid_eval() -> Value {
    failure(
        "invalid_eval",
        "Send hello before eval and supply block and source.",
    )
}
fn cancelled() -> Value {
    eval_error("cancelled", "The block was cancelled.")
}

struct Block {
    id: String,
    thread: String,
    bytes: usize,
    frames: usize,
    truncated: bool,
    cancelled: bool,
    /// The open park: its ID and when its budget ends.
    park: Option<(u64, Instant)>,
}

#[derive(Default)]
struct Lifecycle {
    active: Option<Block>,
    queued: HashMap<String, bool>,
    bound: HashSet<String>,
}

pub struct Session {
    root: PathBuf,
    scratch: PathBuf,
    transfer: Transfer,
    bridge: OnceLock<Bridge>,
    stack_sample: OnceLock<fs::File>,
    lifecycle: Mutex<Lifecycle>,
    eval_entry: Mutex<()>,
    pub peer: Arc<Peer>,
}

impl Session {
    pub fn start(root: PathBuf, scratch: PathBuf, peer: Arc<Peer>) -> Result<Arc<Self>> {
        let session = Arc::new(Self {
            root,
            transfer: Transfer::new(&scratch),
            scratch,
            bridge: OnceLock::new(),
            stack_sample: OnceLock::new(),
            lifecycle: Mutex::default(),
            eval_entry: Mutex::default(),
            peer,
        });
        ensure!(
            HOST.set(Arc::clone(&session)).is_ok(),
            "A session already exists."
        );
        Ok(session)
    }

    fn hello(&self, message: &Value) -> Result<Value> {
        if self.bridge.get().is_some()
            || message["protocol_version"] != 1
            || message["role"] != "session"
        {
            return Ok(failure(
                "invalid_hello",
                "Expected one hello for session protocol 1.",
            ));
        }
        let bridge = Bridge::load(&self.root.join("native"))?;
        // CPython keeps native callbacks for the life of the process, even if
        // initialization stops before hello completes.
        ensure!(
            self.bridge.set(bridge).is_ok(),
            "The interpreter already started."
        );
        let stacks = self.bridge.get().unwrap().initialize(
            &self.root,
            &self.scratch,
            &message["limits"],
            host_callback,
        )?;
        let mut capabilities = vec![
            "check_source",
            "format_source",
            "session_context",
            "session_services",
            "prompt_sections",
            "migrate_state",
            "chunked_session",
            "eval_park",
        ];
        if let Some(stacks) = stacks {
            self.stack_sample
                .set(stacks)
                .expect("Configure stacks once.");
            capabilities.push("stack_diagnostics");
        }
        Ok(value(
            json!({"protocol_version": 1, "capabilities": capabilities}),
        ))
    }

    /// Do the first-block imports once, when the worker has started and waits.
    pub fn warm(&self) {
        if let Some(bridge) = self.bridge.get() {
            // A failure here comes again at the first block, which reports it.
            let _ = bridge.warm();
        }
    }

    pub fn started(&self) -> bool {
        self.bridge.get().is_some()
    }

    pub fn dump_stacks(&self) -> Value {
        value(
            self.stack_sample
                .get()
                .zip(self.bridge.get())
                .and_then(|(file, bridge)| bridge.dump_stacks(file).ok())
                .unwrap_or_else(|| json!({"status": "unavailable"})),
        )
    }

    pub fn answer(&self, message: &Value) -> Result<Value> {
        let op = message["op"].as_str().unwrap_or_default();
        let bridge = self.bridge.get();
        match op {
            "hello" => self.hello(message),
            "stop" => Ok(empty()),
            "eval" => self.eval(bridge, message),
            op => {
                let bridge = match bridge {
                    Some(bridge) => bridge,
                    None if matches!(
                        op,
                        "check_source"
                            | "format_source"
                            | "prompt_sections"
                            | "capture_state"
                            | "capture"
                            | "restore"
                            | "migrate_state"
                            | "state_chunk"
                            | "restore_state"
                            | "bind_tools"
                            | "bind_data"
                    ) =>
                    {
                        return Ok(failure("not_ready", "Send hello first."));
                    }
                    None => return Ok(unsupported()),
                };
                match op {
                    "check_source" => self.transfer.check(bridge, message),
                    "format_source" => Ok(match message["source"].as_str() {
                        Some(source) => value(json!({"source": format_source(source)})),
                        None => failure("invalid_source", "Supply source text."),
                    }),
                    "prompt_sections" => Ok(self.prompt(message)),
                    "capture_state" => Ok(self.transfer.capture(bridge)),
                    "capture" => bridge
                        .value("__import__('vis_snapshot').capture_package(globals())")
                        .map(value),
                    "restore" => Ok(restore(bridge, message)),
                    "migrate_state" | "state_chunk" | "restore_state" => {
                        Ok(self.transfer.operation(bridge, message))
                    }
                    "bind_tools" => Ok(self.bind_tools(bridge, message)),
                    "bind_data" => Ok(bind_data(bridge, message)),
                    _ => Ok(unsupported()),
                }
            }
        }
    }

    pub fn enqueue(&self, message: &Value) -> bool {
        let Some(id) = block_id(message) else {
            return true;
        };
        let mut state = self.lifecycle.lock().unwrap();
        if state.active.as_ref().is_some_and(|block| block.id == id)
            || state.queued.contains_key(id)
        {
            return false;
        }
        state.queued.insert(id.to_owned(), false);
        true
    }

    fn eval(&self, bridge: Option<&Bridge>, message: &Value) -> Result<Value> {
        let Some(id) = block_id(message) else {
            return Ok(invalid_eval());
        };
        let source = bridge.and_then(|bridge| {
            self.transfer
                .source(message)
                .ok()
                .map(|source| (bridge, source))
        });
        let Some((bridge, source)) = source else {
            self.lifecycle.lock().unwrap().queued.remove(id);
            return Ok(invalid_eval());
        };
        {
            let _entry = self.eval_entry.lock().unwrap();
            let mut state = self.lifecycle.lock().unwrap();
            if state.queued.remove(id) == Some(true) {
                return Ok(cancelled());
            }
            state.active = Some(Block {
                id: id.into(),
                thread: bridge.thread()?,
                bytes: OUTPUT_BYTES,
                frames: OUTPUT_FRAMES,
                truncated: false,
                cancelled: false,
                park: None,
            });
        }
        let result = bridge.eval(id, &source);
        let block = self.lifecycle.lock().unwrap().active.take().unwrap();
        if block.cancelled {
            return Ok(cancelled());
        }
        let result = result?;
        if block.truncated {
            return Ok(eval_error(
                "output_limit",
                "The block output exceeded the limit.",
            ));
        }
        if let Some(error) = guest_error(&result) {
            return Ok(eval_error("guest_error", &error));
        }
        let mut settled = json!({"stdout": "", "settled": true});
        if !result["value"].is_null() {
            settled["value"] = result["value"].clone();
        }
        Ok(value(settled))
    }

    /// Answer park_eval or resume_eval for the active block.
    ///
    /// The host parks a block while one host call waits outside the guest, so that
    /// wait does not spend the block budget. The worker keeps no eval timer of its
    /// own, so it only checks the park and acknowledges it.
    pub fn park(&self, message: &Value) -> Value {
        park(&mut self.lifecycle.lock().unwrap(), message, Instant::now())
    }

    pub fn cancel(&self, message: &Value) -> Result<Value> {
        let Some(id) = message["call"].as_str() else {
            return Ok(empty());
        };
        for attempt in 0..20 {
            {
                // Do not start another eval on this thread during interrupt. Release
                // lifecycle first: a guest callback can need it while holding the GIL.
                let _entry = self.eval_entry.lock().unwrap();
                let thread = {
                    let mut state = self.lifecycle.lock().unwrap();
                    let Some(block) = state.active.as_mut().filter(|block| block.id == id) else {
                        if attempt == 0
                            && let Some(queued) = state.queued.get_mut(id)
                        {
                            *queued = true;
                        }
                        break;
                    };
                    block.cancelled = true;
                    block.thread.clone()
                };
                if self.bridge.get().unwrap().interrupt(&thread)? {
                    break;
                }
            }
            thread::sleep(Duration::from_millis(2));
        }
        Ok(empty())
    }

    fn output(&self, call: &str, payload: &str) -> Result<String> {
        let mut state = self.lifecycle.lock().unwrap();
        let Some(block) = state.active.as_mut() else {
            return Ok("null".into());
        };
        if payload.is_empty() {
            return Ok(if call == block.id {
                json!(call).to_string()
            } else {
                "null".into()
            });
        }
        if !call.is_empty() && call != block.id {
            return Ok("null".into());
        }
        if payload.len() <= 400_000 {
            let (id, stream, text): (String, String, String) = serde_json::from_str(payload)?;
            if id == block.id && matches!(stream.as_str(), "stdout" | "stderr") {
                if block.frames == 0 || text.len() > block.bytes {
                    block.truncated = true;
                } else {
                    block.bytes -= text.len();
                    block.frames -= 1;
                    self.peer.send(
                        &json!({"event": "output", "block": id, "stream": stream, "data": text}),
                    )?;
                    return Ok("true".into());
                }
            }
        }
        Ok("false".into())
    }

    fn bind_tools(&self, bridge: &Bridge, message: &Value) -> Value {
        let (Some(add), Some(remove)) = (message["add"].as_array(), message["remove"].as_array())
        else {
            return failure("invalid_binding", "Supply tool rows and removal IDs.");
        };
        let mut next = self.lifecycle.lock().unwrap().bound.clone();
        for item in remove {
            let Some(id) = item.as_str() else {
                return failure("invalid_binding", "Supply a string for each removal ID.");
            };
            next.remove(id);
        }
        for row in add {
            let Some(id) = row["tool"]
                .as_str()
                .filter(|_| row["contract"].is_object() && row["summary"].is_string())
            else {
                return failure(
                    "invalid_binding",
                    "Supply a tool ID, contract and summary for each row.",
                );
            };
            next.insert(id.to_owned());
        }
        let data = json!([add, remove]);
        if apply(bridge, "vis_session", "bind_tools", &data).is_err() {
            return failure(
                "invalid_binding",
                "The tool names or contracts could not be bound.",
            );
        }
        self.lifecycle.lock().unwrap().bound = next;
        empty()
    }

    fn host_call(&self, caller: &str, block: &str, tool: &str, payload: &str) -> Result<String> {
        if (caller == SESSION || caller.is_empty()) && tool == OUTPUT {
            return self.output(block, payload);
        }
        match tool {
            "__vis_rpc_start__" => {
                ensure!(
                    caller == SESSION,
                    "A host request needs an active interpreter session."
                );
                #[derive(Deserialize)]
                struct Rpc {
                    tool: String,
                    payload: String,
                }
                let rpc: Rpc = serde_json::from_str(payload)?;
                match self.admit(caller, block, &rpc.tool, &rpc.payload) {
                    Ok(body) => self.peer.start(block, &rpc.tool, body),
                    Err(fault) => self.peer.local(fault.to_string()),
                }
            }
            "__vis_rpc_take__" | "__vis_rpc_cancel__" => {
                ensure!(
                    caller == SESSION,
                    "A host request needs an active interpreter session."
                );
                self.peer
                    .take(payload.parse()?, tool == "__vis_rpc_cancel__")
            }
            _ => match self.admit(caller, block, tool, payload) {
                Ok(body) => self.peer.wait(block, tool, body),
                Err(fault) => Ok(fault.to_string()),
            },
        }
    }

    fn admit<'a>(
        &self,
        caller: &str,
        block: &str,
        tool: &str,
        payload: &'a str,
    ) -> std::result::Result<&'a RawValue, Value> {
        let state = self.lifecycle.lock().unwrap();
        if caller != SESSION
            || !state
                .active
                .as_ref()
                .is_some_and(|active| active.id == block)
            || !state.bound.contains(tool)
        {
            return Err(failure(
                "tool_not_bound",
                "The tool is not bound to this block.",
            ));
        }
        drop(state);
        serde_json::from_str::<&RawValue>(payload)
            .ok()
            .filter(|raw| raw.get().starts_with('{'))
            .ok_or_else(|| failure("invalid_arguments", "Supply one object of named arguments."))
    }

    fn prompt(&self, message: &Value) -> Value {
        let Some(facts) = message["facts"].as_object() else {
            return failure("invalid_facts", "Supply a prompt facts object.");
        };
        let result = (|| {
            let manifest: Value =
                serde_json::from_str(&fs::read_to_string(self.root.join("vis-runtime.json"))?)?;
            let prompts = &manifest["session"]["prompts"];
            let core = prompts["core"].as_str().context("No core prompt.")?;
            let fallback = prompts["capabilities"]
                .as_str()
                .context("No capability prompt.")?;
            let Some(tools) = facts.get("bound_tools").and_then(Value::as_array) else {
                return Ok(value(
                    json!({"core": core, "capabilities": fallback.trim_end()}),
                ));
            };
            let has = |tool: &str| tools.contains(&json!(tool));
            let mut lines = vec![
                fallback
                    .lines()
                    .next()
                    .context("No capability prompt.")?
                    .to_owned(),
            ];
            let shims: Vec<_> = SHIMS
                .iter()
                .filter(|shim| has(&format!("session.{shim}")))
                .copied()
                .collect();
            if !shims.is_empty() {
                lines.push(format!(
                    "Prebound globals (do not import): `{}`.",
                    shims.join("`, `")
                ));
            }
            lines.push(shell_hint(has("session.shell"), cfg!(windows)));
            Ok::<_, anyhow::Error>(value(
                json!({"core": core, "capabilities": lines.join("\n")}),
            ))
        })();
        result.unwrap_or_else(|_| {
            failure(
                "prompt_unavailable",
                "The runtime manifest prompts cannot be read.",
            )
        })
    }
}

fn shell_hint(is_bound: bool, is_windows: bool) -> String {
    let (verb, setting) = if is_windows {
        ("powershell", "PowerShell commands")
    } else {
        ("bash", "Bash commands")
    };
    if is_bound {
        format!(
            "`subprocess`, `os.system` and `os.popen` cannot start a process here. Use the sandbox `{verb}` verb. `await {verb}(command)` waits up to 30 seconds. It returns the result if the process exits, or a running handle listed in `session[\"shells\"]`. `await {verb}(command, background=True)` returns a running handle: then use `await wait(sh, timeout=seconds)`."
        )
    } else {
        format!(
            "Shell commands are off in this sandbox. `{verb}` is not bound, and you cannot use a live handle. `subprocess`, `os.system` and `os.popen` raise an error. Nothing here can start a process. Turn on '{setting}' in the settings dialog."
        )
    }
}

#[cfg(test)]
#[test]
fn shell_hint_keeps_the_platform_verb_and_setting() {
    for (is_windows, verb, setting) in [
        (false, "bash", "Bash commands"),
        (true, "powershell", "PowerShell commands"),
    ] {
        assert!(shell_hint(true, is_windows).contains(&format!("`await {verb}(command)`")));
        let disabled = shell_hint(false, is_windows);
        assert!(disabled.starts_with("Shell commands are off"));
        assert!(disabled.contains(&format!("`{verb}` is not bound")));
        assert!(disabled.contains(&format!("Turn on '{setting}'")));
    }
}

fn park(state: &mut Lifecycle, message: &Value, now: Instant) -> Value {
    let pausing = message["op"] == "park_eval";
    let fields: HashSet<&str> = message
        .as_object()
        .map(|frame| frame.keys().map(String::as_str).collect())
        .unwrap_or_default();
    let block = message["block"].as_str().filter(|id| !id.trim().is_empty());
    let id = message["id"].as_u64();
    let budget = message["budget_ms"]
        .as_u64()
        .filter(|ms| (1..=PARK_BUDGET_MS).contains(ms));
    let park = message["park"].as_u64();
    let valid = block.is_some()
        && id.is_some()
        && if pausing {
            fields == HashSet::from(["id", "op", "block", "budget_ms"]) && budget.is_some()
        } else {
            fields == HashSet::from(["id", "op", "block", "park"]) && park.is_some()
        };
    if !valid {
        return failure(
            "invalid_request",
            "Give the eval block and a valid park duration or ID.",
        );
    }
    let Some(active) = state
        .active
        .as_mut()
        .filter(|active| Some(active.id.as_str()) == block && !active.cancelled)
    else {
        return failure("unknown_call", "The eval block is not active.");
    };
    if pausing {
        if active.park.is_some() {
            return failure("invalid_park", "The eval block cannot enter a park.");
        }
        let (id, budget) = (id.unwrap(), budget.unwrap());
        active.park = Some((id, now + Duration::from_millis(budget)));
        return value(json!({"park": id}));
    }
    match active.park {
        Some((open, until)) if Some(open) == park && now < until => {
            active.park = None;
            value(json!({"park": open}))
        }
        _ => failure("invalid_park", "The requested eval park is not active."),
    }
}

fn unsupported() -> Value {
    failure("unsupported_op", "This session operation is not supported.")
}

fn block_id(message: &Value) -> Option<&str> {
    if !Transfer::has_source(message) {
        return None;
    }
    message["block"].as_str().filter(|id| !id.trim().is_empty())
}

fn apply(bridge: &Bridge, module: &str, op: &str, data: &Value) -> Result<()> {
    // The operation is fixed by the worker. Only a string literal carries data into Python.
    bridge.exec(&format!(
        "__import__('{module}').{op}(globals(), {})",
        json!(data.to_string())
    ))
}

fn bind_data(bridge: &Bridge, message: &Value) -> Value {
    let slots = &message["slots"];
    let Some(fields) = slots.as_object() else {
        return failure("invalid_slots", "Supply an object of data slots.");
    };
    if let Some(context) = fields.get("session_context") {
        if fields.len() != 1 || !context.is_object() {
            return failure("invalid_slots", "Supply one session context slot.");
        }
        return apply(bridge, "vis_session_context", "bind", context).map_or_else(
            |_| failure("invalid_slots", "The session context could not be bound."),
            |_| empty(),
        );
    }
    apply(bridge, "vis_session", "bind_data", slots).map_or_else(
        |_| failure("invalid_slots", "The data slot names could not be bound."),
        |_| empty(),
    )
}

fn restore(bridge: &Bridge, message: &Value) -> Value {
    let source = message.get("source").map_or(Some(""), Value::as_str);
    let Some(source) = source.filter(|_| message["values"].is_object()) else {
        return failure("invalid_restore", "Supply checkpoint values.");
    };
    let code = format!(
        "__import__('vis_snapshot').restore_package(globals(), {}, __import__('json').loads({}))",
        json!(source),
        json!(message["values"].to_string())
    );
    bridge.value(&code).map_or_else(
        |_| {
            failure(
                "restore_failed",
                "The worker could not restore the checkpoint.",
            )
        },
        value,
    )
}

thread_local! {
    // C may call again with the same arguments and a larger buffer. Keep the
    // reply, not the work. A null output tells us the retry was cancelled.
    static RETRY: RefCell<Option<String>> = const { RefCell::new(None) };
}

unsafe extern "C" fn host_callback(
    session: *const c_char,
    block: *const c_char,
    tool: *const c_char,
    payload: *const c_char,
    out: *mut c_char,
    cap: c_int,
) -> c_int {
    if out.is_null() {
        RETRY.take();
        return 0;
    }
    // C gives four valid, zero-terminated strings and a writable output buffer.
    let result = panic::catch_unwind(|| {
        if let Some(text) = RETRY.take() {
            return Ok(text);
        }
        let read = |s| unsafe { CStr::from_ptr(s) }.to_str();
        HOST.get()
            .context("There is no active session.")?
            .host_call(read(session)?, read(block)?, read(tool)?, read(payload)?)
    });
    let (text, error) = match result {
        Ok(Ok(text)) => (text, false),
        Ok(Err(failure)) => (failure.to_string(), true),
        Err(_) => ("The host call failed.".into(), true),
    };
    if cap < 1 {
        return -1;
    }
    if text.len() < cap as usize {
        unsafe {
            ptr::copy_nonoverlapping(text.as_ptr(), out.cast(), text.len());
            *out.add(text.len()) = 0;
        }
    } else {
        unsafe {
            *out = 0;
        }
    }
    if error {
        return -1;
    }
    let Ok(bytes) = c_int::try_from(text.len()) else {
        return -1;
    };
    if bytes >= cap {
        RETRY.set(Some(text));
    }
    bytes
}

/// The message of a failed block: the error, then the line where it stopped.
/// The model reads only this text, so the line tells it which call failed.
fn guest_error(result: &Value) -> Option<String> {
    let error = result["error"].as_str().filter(|s| !s.trim().is_empty())?;
    let mut message: String = error.chars().take(4096).collect();
    if let Some(hint) = result["error_hint"]
        .as_str()
        .filter(|s| !s.trim().is_empty())
    {
        message.push_str("\n\n");
        message.extend(hint.chars().take(4096));
    }
    Some(message)
}

fn format_source(source: &str) -> String {
    use ruff_python_formatter::{PyFormatOptions, format_module_source};
    // Formatting only changes display text. Syntax errors retain the original.
    format_module_source(source, PyFormatOptions::default())
        .ok()
        .map(|formatted| formatted.into_code())
        .filter(|formatted| formatted.chars().count() <= 1024 * 1024)
        .unwrap_or_else(|| source.to_owned())
}

#[cfg(test)]
mod guest_error_tests {
    use super::guest_error;
    use serde_json::json;

    #[test]
    fn puts_the_failing_line_after_the_error() {
        let result = json!({"error": "ValueError: substring not found",
                            "error_hint": "2: j = s.index('x')\n       ^^^^^^^^^^^^"});
        assert_eq!(
            guest_error(&result).as_deref(),
            Some("ValueError: substring not found\n\n2: j = s.index('x')\n       ^^^^^^^^^^^^")
        );
    }

    #[test]
    fn keeps_an_error_without_a_hint_and_skips_a_success() {
        assert_eq!(
            guest_error(&json!({"error": "KeyError: 'a'"})).as_deref(),
            Some("KeyError: 'a'")
        );
        assert_eq!(
            guest_error(&json!({"error": "E", "error_hint": " "})).as_deref(),
            Some("E")
        );
        assert_eq!(guest_error(&json!({"error": null})), None);
        assert_eq!(guest_error(&json!({"error": "  "})), None);
    }

    #[test]
    fn bounds_the_error_and_the_hint_apart() {
        let long = "x".repeat(5000);
        let message = guest_error(&json!({"error": long, "error_hint": "1: y"})).unwrap();
        assert!(message.ends_with("\n\n1: y"));
        assert_eq!(message.chars().count(), 4096 + 2 + 4);
    }
}

#[cfg(test)]
mod format_tests {
    use super::format_source;

    #[test]
    fn formats_display_without_repairing_broken_code() {
        assert_eq!(
            format_source("x=await answer('yes')"),
            "x = await answer(\"yes\")\n"
        );
        assert_eq!(format_source("x=["), "x=[");
    }
}

#[cfg(test)]
mod park_tests {
    use super::{Block, Lifecycle, park};
    use serde_json::json;
    use std::time::{Duration, Instant};

    fn active(id: &str) -> Lifecycle {
        Lifecycle {
            active: Some(Block {
                id: id.into(),
                thread: String::new(),
                bytes: 0,
                frames: 0,
                truncated: false,
                cancelled: false,
                park: None,
            }),
            ..Lifecycle::default()
        }
    }

    fn code(reply: &serde_json::Value) -> &str {
        reply["error"]["code"].as_str().unwrap_or_default()
    }

    #[test]
    fn parks_and_resumes_the_active_block_once() {
        let mut state = active("b");
        let now = Instant::now();
        let pause = json!({"id": 4, "op": "park_eval", "block": "b", "budget_ms": 1000});
        let resume = json!({"id": 5, "op": "resume_eval", "block": "b", "park": 4});
        assert_eq!(park(&mut state, &pause, now), json!({"value": {"park": 4}}));
        let again = json!({"id": 6, "op": "park_eval", "block": "b", "budget_ms": 1000});
        assert_eq!(code(&park(&mut state, &again, now)), "invalid_park");
        let wrong = json!({"id": 7, "op": "resume_eval", "block": "b", "park": 6});
        assert_eq!(code(&park(&mut state, &wrong, now)), "invalid_park");
        assert_eq!(
            park(&mut state, &resume, now),
            json!({"value": {"park": 4}})
        );
        assert_eq!(code(&park(&mut state, &resume, now)), "invalid_park");
    }

    #[test]
    fn refuses_other_blocks_bad_frames_and_spent_parks() {
        let now = Instant::now();
        let mut idle = Lifecycle::default();
        let pause = json!({"id": 4, "op": "park_eval", "block": "b", "budget_ms": 10});
        assert_eq!(code(&park(&mut idle, &pause, now)), "unknown_call");
        let mut state = active("b");
        for frame in [
            json!({"id": 4, "op": "park_eval", "block": "b", "budget_ms": 0}),
            json!({"id": 4, "op": "park_eval", "block": "b", "budget_ms": 1_810_001}),
            json!({"id": 4, "op": "park_eval", "block": "b", "budget_ms": 10, "x": 1}),
            json!({"id": 4, "op": "resume_eval", "block": "b"}),
        ] {
            assert_eq!(code(&park(&mut state, &frame, now)), "invalid_request");
        }
        let other = json!({"id": 4, "op": "park_eval", "block": "c", "budget_ms": 10});
        assert_eq!(code(&park(&mut state, &other, now)), "unknown_call");
        park(&mut state, &pause, now);
        let resume = json!({"id": 5, "op": "resume_eval", "block": "b", "park": 4});
        let late = now + Duration::from_millis(10);
        assert_eq!(code(&park(&mut state, &resume, late)), "invalid_park");
        state.active.as_mut().unwrap().cancelled = true;
        assert_eq!(code(&park(&mut state, &pause, now)), "unknown_call");
    }
}
