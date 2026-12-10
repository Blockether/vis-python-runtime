use serde_json::{Value, json};
use std::ffi::OsStr;
use std::io::{BufRead, BufReader, Write};
#[cfg(unix)]
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::thread;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};
#[cfg(windows)]
use uds_windows::{UnixListener, UnixStream};

struct Worker {
    root: PathBuf,
    child: Child,
}

impl Drop for Worker {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

fn copy_tree(from: &Path, to: &Path) {
    std::fs::create_dir_all(to).unwrap();
    for entry in from.read_dir().unwrap() {
        let entry = entry.unwrap();
        if entry.file_name() == "__pycache__" {
            continue;
        }
        let dest = to.join(entry.file_name());
        if entry.file_type().unwrap().is_dir() {
            copy_tree(&entry.path(), &dest);
        } else {
            std::fs::copy(entry.path(), dest).unwrap();
        }
    }
}

fn probe_python(name: &OsStr) -> Option<PathBuf> {
    let out = Command::new(name)
        .args([
            "-I",
            "-S",
            "-c",
            "import sys; assert sys.version_info >= (3, 12); print(sys.executable)",
        ])
        .stderr(Stdio::null())
        .output()
        .ok()?;
    out.status
        .success()
        .then(|| String::from_utf8(out.stdout).unwrap().trim().into())
}

fn python() -> Option<PathBuf> {
    if let Some(path) = std::env::var_os("VIS_TEST_PYTHON") {
        return Some(probe_python(&path).unwrap_or_else(|| {
            panic!("VIS_TEST_PYTHON={path:?} did not run Python 3.12 or later.")
        }));
    }
    [
        "python3.14",
        "python3.13",
        "python3.12",
        "python3",
        "python",
    ]
    .into_iter()
    .find_map(|name| probe_python(OsStr::new(name)))
}

struct Wire(BufReader<UnixStream>);

impl Wire {
    fn send(&mut self, frame: Value) {
        writeln!(self.0.get_mut(), "{frame}").unwrap();
    }

    fn take(&mut self) -> Value {
        let mut line = String::new();
        assert_ne!(
            self.0.read_line(&mut line).unwrap(),
            0,
            "Worker closed its socket."
        );
        serde_json::from_str(&line).unwrap()
    }

    fn eval(&mut self, id: u64, source: &str) {
        self.send(json!({"id": id, "op": "eval", "block": format!("b{id}"), "source": source}));
    }

    fn reply(&mut self, id: u64) -> Value {
        let frame = self.take();
        assert_eq!(frame["id"], id, "{frame}");
        frame
    }
}

#[test]
fn runs_system_python_over_the_worker_protocol() {
    let Some(python) = python() else {
        eprintln!("Skipping real worker test: no Python 3.12+ on PATH. Set VIS_TEST_PYTHON.");
        return;
    };
    let unique = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_nanos();
    // Keep the socket path short on macOS, where TMPDIR can be long.
    let temp = if cfg!(unix) {
        PathBuf::from("/tmp")
    } else {
        std::env::temp_dir()
    };
    let root = temp.join(format!("vp-{unique:x}"));
    let runtime = root.join("runtime");
    let scratch = root.join("scratch");
    std::fs::create_dir_all(&scratch).unwrap();
    let cwd = std::env::current_dir().unwrap();
    let source = cwd
        .ancestors()
        .find(|p| p.join("VIS_PYTHON_VERSION").is_file())
        .unwrap();
    copy_tree(
        &source.join("resources/vis-python"),
        &runtime.join("vis-python"),
    );
    copy_tree(&source.join("sdk/src"), &runtime.join("sdk"));
    copy_tree(
        &source.join("package/schema"),
        &runtime.join("sdk/blockether/vis/_data/schema"),
    );
    assert!(
        Command::new(&python)
            .args(["-I", "-B"])
            .arg(source.join("scripts/ship-session-code.py"))
            .arg(&runtime)
            .status()
            .unwrap()
            .success()
    );
    let truncated = runtime
        .join("vis-python/__pycache__")
        .read_dir()
        .unwrap()
        .map(|entry| entry.unwrap().path())
        .find(|path| {
            path.file_name()
                .unwrap()
                .to_string_lossy()
                .starts_with("tls_policy.")
        })
        .unwrap();
    // Keep the checked-hash header and source; remove only the marshalled code.
    let bytes = std::fs::read(&truncated).unwrap();
    assert_eq!(&bytes[4..8], &[3, 0, 0, 0]);
    std::fs::write(&truncated, &bytes[..16]).unwrap();
    let secret = root.join("outside.txt");
    std::fs::write(&secret, "outside the policy").unwrap();
    let socket = root.join("sock");
    let listener = UnixListener::bind(&socket).unwrap();
    listener.set_nonblocking(true).unwrap();
    let child = Command::new(env!("CARGO_BIN_EXE_vis-python-session"))
        .args([&socket, &scratch, &runtime, &python])
        .spawn()
        .unwrap();
    let mut worker = Worker { root, child };
    let deadline = Instant::now() + Duration::from_secs(10);
    let stream = loop {
        match listener.accept() {
            Ok((socket, _)) => break socket,
            Err(err) if err.kind() == std::io::ErrorKind::WouldBlock => {
                assert!(Instant::now() < deadline, "Worker did not connect.");
                thread::sleep(Duration::from_millis(5));
            }
            Err(err) => panic!("Worker socket: {err}"),
        }
    };
    stream.set_nonblocking(false).unwrap();
    stream
        .set_read_timeout(Some(Duration::from_secs(10)))
        .unwrap();
    let mut wire = Wire(BufReader::new(stream));
    wire.send(
        json!({"id": 1, "op": "hello", "protocol_version": 1, "role": "session", "limits": {}}),
    );
    let hello = wire.reply(1);
    assert_eq!(hello["value"]["protocol_version"], 1, "{hello}");
    assert!(
        hello["value"]["capabilities"]
            .as_array()
            .unwrap()
            .contains(&json!("stack_diagnostics"))
    );

    wire.eval(
        2,
        "answer = 40
answer",
    );
    assert_eq!(wire.reply(2)["value"]["value"], 40);
    wire.eval(
        3,
        "answer += 2
answer",
    );
    assert_eq!(wire.reply(3)["value"]["value"], 42);

    wire.send(json!({"id": 4, "op": "bind_tools", "add": [{"tool": "sample.echo", "summary": "Echo", "contract": {"path": ["sample", "echo"], "type": "object", "properties": {"x": {"type": "integer"}}}}], "remove": []}));
    assert_eq!(wire.reply(4)["value"], json!({}));
    wire.eval(5, "await sample.echo(x=answer)");
    let call = wire.take();
    assert_eq!(call["op"], "host_call", "{call}");
    assert_eq!(call["call"], "b5");
    assert_eq!(call["service"], "sample.echo");
    assert_eq!(call["payload"], json!({"x": 42}));
    wire.send(json!({"id": call["id"], "value": "host result"}));
    assert_eq!(wire.reply(5)["value"]["value"], "host result");

    wire.eval(
        14,
        "import asyncio
await asyncio.gather(sample.echo(x=1), sample.echo(x=2))",
    );
    let mut calls = [wire.take(), wire.take()];
    calls.sort_by_key(|frame| frame["payload"]["x"].as_i64());
    let [a, b] = calls;
    for (frame, x) in [(&a, 1), (&b, 2)] {
        assert_eq!(frame["op"], "host_call", "{frame}");
        assert_eq!(frame["payload"]["x"], x);
    }
    wire.send(json!({"id": 15, "op": "park_eval", "block": "b14", "budget_ms": 1000}));
    assert_eq!(wire.reply(15)["value"]["park"], 15);
    wire.send(json!({"id": 16, "op": "resume_eval", "block": "b14", "park": 15}));
    assert_eq!(wire.reply(16)["value"]["park"], 15);
    wire.send(json!({"id": b["id"], "value": "second"}));
    wire.send(json!({"id": a["id"], "value": "first"}));
    assert_eq!(wire.reply(14)["value"]["value"], json!(["first", "second"]));

    wire.eval(
        6,
        "import os
os.write(1, b'raw guest output\\n')
for _ in range(100_000): print('0123456789')",
    );
    let mut bytes = 0;
    let mut frames = 0;
    loop {
        let frame = wire.take();
        if frame["id"] == 6 {
            assert_eq!(frame["value"]["settled"], true, "{frame}");
            assert!(frame["value"]["error"].is_null(), "{frame}");
            break;
        }
        assert_eq!(frame["event"], "output", "{frame}");
        assert_eq!(frame["block"], "b6");
        bytes += frame["data"].as_str().unwrap().len();
        frames += 1;
    }
    assert_eq!(bytes, 1_100_000);
    assert!(frames < 2048);

    wire.eval(
        7,
        "print('loop started', end='')
while True: pass",
    );
    assert_eq!(wire.take()["data"], "loop started");
    wire.send(json!({"id": 8, "op": "dump_stacks"}));
    let stacks = wire.reply(8);
    assert_eq!(stacks["value"]["status"], "written", "{stacks}");
    assert!(
        stacks["value"]["sample"]
            .as_str()
            .unwrap()
            .contains("<prog:")
    );
    wire.send(json!({"id": 9, "op": "cancel", "call": "b7"}));
    let (a, b) = (wire.take(), wire.take());
    assert!((a["id"] == 7 && b["id"] == 9) || (a["id"] == 9 && b["id"] == 7));
    let cancelled = if a["id"] == 7 { a } else { b };
    assert_eq!(cancelled["value"]["error"]["code"], "cancelled");
    wire.eval(10, "answer");
    assert_eq!(wire.reply(10)["value"]["value"], 42);

    wire.eval(11, &format!("open({})", json!(secret)));
    let error = wire.reply(11);
    let message = error["value"]["error"]["message"].as_str().unwrap();
    assert!(
        message.starts_with("PermissionError: vis sandbox: open of ")
            && message.contains("outside.txt is outside the readable roots"),
        "{error}"
    );
    wire.eval(
        12,
        "import subprocess
subprocess.run(['echo', 'forbidden'])",
    );
    let error = wire.reply(12);
    assert!(
        error["value"]["error"]["message"]
            .as_str()
            .unwrap()
            .starts_with("RuntimeError: vis sandbox: starting a process is refused here"),
        "{error}"
    );

    // A bound shell verb also lets `subprocess` start processes; unbinding it refuses them again.
    let shell = json!({"tool": "session.shell", "summary": "Shell", "contract": {"path": ["sh_probe"], "type": "object", "properties": {}}});
    wire.send(json!({"id": 20, "op": "bind_tools", "add": [shell], "remove": []}));
    assert_eq!(wire.reply(20)["value"], json!({}));
    wire.eval(
        21,
        "subprocess.run(['echo', 'allowed'], capture_output=True, text=True).stdout",
    );
    assert_eq!(wire.reply(21)["value"]["value"], "allowed\n");
    wire.send(json!({"id": 22, "op": "bind_tools", "add": [], "remove": ["session.shell"]}));
    assert_eq!(wire.reply(22)["value"], json!({}));
    wire.eval(23, "import os; os.system('true')");
    let error = wire.reply(23);
    assert!(
        error["value"]["error"]["message"]
            .as_str()
            .unwrap()
            .starts_with("RuntimeError: vis sandbox: starting a process is refused here"),
        "{error}"
    );

    wire.eval(17, "await sample.echo(x=17)");
    let late = wire.take();
    assert_eq!(late["call"], "b17");
    wire.send(json!({"id": 18, "op": "cancel", "call": "b17"}));
    let (a, b) = (wire.take(), wire.take());
    let (eval, cancel) = if a["id"] == 17 { (a, b) } else { (b, a) };
    assert_eq!(cancel["id"], 18);
    assert_eq!(eval["id"], 17);
    assert_eq!(eval["value"]["error"]["code"], "cancelled");
    wire.send(json!({"id": late["id"], "value": "too late"}));
    wire.eval(19, "await sample.echo(x=answer)");
    let call = wire.take();
    assert_eq!(call["call"], "b19");
    assert_eq!(call["payload"], json!({"x": 42}));
    wire.send(json!({"id": call["id"], "value": "still live"}));
    assert_eq!(wire.reply(19)["value"]["value"], "still live");

    wire.send(json!({"id": 13, "op": "stop"}));
    assert_eq!(wire.reply(13)["value"], json!({}));
    assert!(worker.child.wait().unwrap().success());
}
