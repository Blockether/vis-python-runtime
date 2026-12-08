//! Bind the vispython ABI. Only C controls the interpreter and its policy.
use anyhow::{Context, Result, bail, ensure};
use libloading::Library;
use serde_json::{Value, json};
use std::ffi::{CStr, CString, c_char, c_int, c_void};
use std::fs::{File, remove_file};
use std::io::{Read, Seek};
use std::path::Path;

const BUFFER: usize = 8192;
pub const SESSION: &str = "runtime-session";
pub type Host = unsafe extern "C" fn(
    *const c_char,
    *const c_char,
    *const c_char,
    *const c_char,
    *mut c_char,
    c_int,
) -> c_int;

pub struct Bridge(Library);

impl Bridge {
    pub fn load(root: &Path) -> Result<Self> {
        #[cfg(target_os = "macos")]
        let file = "libvispython.dylib";
        #[cfg(target_os = "linux")]
        let file = "libvispython.so";
        #[cfg(windows)]
        let file = "vispython.dll";
        // The package store supplies a verified root, not a DLL search path.
        #[cfg(not(windows))]
        let library = unsafe { Library::new(root.join(file)) }?;
        #[cfg(windows)]
        let library = {
            use libloading::os::windows::{
                LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR, LOAD_LIBRARY_SEARCH_SYSTEM32, Library as Dll,
            };
            let flags = LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR | LOAD_LIBRARY_SEARCH_SYSTEM32;
            let home = root.join("python");
            let mut candidates = Vec::new();
            for entry in home.read_dir()? {
                let entry = entry?;
                let name = entry.file_name();
                let version = name
                    .to_str()
                    .and_then(|s| s.strip_prefix("python"))
                    .and_then(|s| s.strip_suffix(".dll"));
                if version.is_some_and(|s| s.len() >= 2 && s.bytes().all(|b| b.is_ascii_digit()))
                    && entry.file_type()?.is_file()
                {
                    candidates.push(entry.path());
                }
            }
            ensure!(candidates.len() == 1, "Expected one versioned Python DLL.");
            // Keep the Python DLL loaded for the life of this process.
            let python = unsafe { Dll::load_with_flags(&candidates[0], flags) }?;
            let bridge = unsafe { Dll::load_with_flags(root.join(file), flags) }?;
            std::mem::forget(python);
            bridge.into()
        };
        Ok(Self(library))
    }

    fn call(&self, symbol: &str, args: &[&str]) -> Result<String> {
        type F0 = unsafe extern "C" fn(*mut c_char, c_int) -> c_int;
        type F1 = unsafe extern "C" fn(*const c_char, *mut c_char, c_int) -> c_int;
        type F2 = unsafe extern "C" fn(*const c_char, *const c_char, *mut c_char, c_int) -> c_int;
        type F3 = unsafe extern "C" fn(
            *const c_char,
            *const c_char,
            *const c_char,
            *mut c_char,
            c_int,
        ) -> c_int;
        let strings = args
            .iter()
            .map(|s| CString::new(*s))
            .collect::<std::result::Result<Vec<_>, _>>()?;
        let mut bytes = vec![0u8; BUFFER];
        let out = bytes.as_mut_ptr().cast();
        let cap = BUFFER as c_int;
        // Each private caller names a C export of this exact arity. The arguments
        // and writable buffer stay live until the call returns.
        let status = unsafe {
            match strings.as_slice() {
                [] => self.0.get::<F0>(symbol.as_bytes())?(out, cap),
                [a] => self.0.get::<F1>(symbol.as_bytes())?(a.as_ptr(), out, cap),
                [a, b] => self.0.get::<F2>(symbol.as_bytes())?(a.as_ptr(), b.as_ptr(), out, cap),
                [a, b, c] => self.0.get::<F3>(symbol.as_bytes())?(
                    a.as_ptr(),
                    b.as_ptr(),
                    c.as_ptr(),
                    out,
                    cap,
                ),
                _ => bail!("Invalid C ABI arity."),
            }
        };
        if status < 0 {
            bail!(
                "{symbol}: {}",
                String::from_utf8_lossy(CStr::from_bytes_until_nul(&bytes)?.to_bytes())
            );
        }
        if status >= cap {
            // Fetch on this thread. Calling the original operation again would run it twice.
            let length = status
                .checked_add(1)
                .context("Native result is too large.")?;
            bytes.resize(length as usize, 0);
            let actual = unsafe {
                self.0.get::<F0>(b"vispython_take_result")?(bytes.as_mut_ptr().cast(), length)
            };
            ensure!(actual == status, "Native result was not saved.");
        }
        Ok(CStr::from_bytes_until_nul(&bytes)?.to_str()?.to_owned())
    }

    pub fn initialize(
        &self,
        root: &Path,
        scratch: &Path,
        limits: &Value,
        host: Host,
    ) -> Result<Option<File>> {
        let home = root.join("native/python");
        let executable = home.join(if cfg!(windows) {
            "python.exe"
        } else {
            "bin/python3.14"
        });
        let sources = root.join("vis-python");
        ensure!(
            executable.is_file() && sources.join("vis_runtime.py").is_file(),
            "The package is missing its interpreter or guest sources."
        );
        // The package has unchecked hash bytecode beside its sources (build-package.py).
        // The scratch prefix is new for each worker, so bytecode there is never reused.
        // Read the package bytecode and write none, so a cold hello compiles no import.
        let pycache = scratch.join("pycache");
        self.call(
            "vispython_initialize",
            &[path(&home)?, path(&executable)?, path(&pycache)?],
        )?;
        self.call(
            "vispython_exec",
            &[
                "__main__",
                &format!(
                    "import sys\nsys.pycache_prefix = None\nsys.dont_write_bytecode = True\nsys.path.insert(0, {})\nimport tls_policy\ntls_policy.configure({})",
                    json!(path(&sources)?),
                    if limits["settings"]["tls_strict"] == false { "False" } else { "True" }
                ),
                "",
            ],
        )?;
        let stacks = self.open_stack_sample(scratch);
        let read = paths(root, &limits["filesystem"]["read"])?;
        let write = paths(scratch, &limits["filesystem"]["write"])?;
        self.call("vispython_confine", &[&read, &write, ""])?;
        self.call(
            "vispython_network",
            &["0", "This runtime package has no network access."],
        )?;
        self.exec(&format!("import package_paths; package_paths.refresh(None)\nimport vis_runtime\nVIS_PYTHON_RUNTIME_VERSION = {}\nvis_runtime.install(globals(), {})",
            json!(include_str!("../../../VIS_PYTHON_VERSION").trim()), json!(SESSION)))?;
        // Function-pointer ABI from vispython.c. The callback has static lifetime.
        type Bind = unsafe extern "C" fn(*const c_void) -> c_int;
        let status =
            unsafe { self.0.get::<Bind>(b"vispython_host_with_discard")?(host as *const c_void) };
        ensure!(status == 0, "The interpreter did not bind the host.");
        self.exec(&format!("vis_runtime._PACKAGE_OUTPUT = True\n__import__('vis_session_sdk').install(globals(), {})", json!(path(&root.join("sdk"))?)))?;
        Ok(stacks)
    }

    fn open_stack_sample(&self, scratch: &Path) -> Option<File> {
        let sample = scratch.join("runtime-stack.sample");
        if self
            .call("vispython_stack_diagnostics", &[path(&sample).ok()?])
            .ok()?
            .trim()
            != "ready"
        {
            return None;
        }
        let file = File::open(&sample);
        // Both readers and writers retain the inode, never a guest-visible path.
        if remove_file(&sample).is_err() || file.is_err() {
            let _ = self.call("vispython_stack_diagnostics", &[""]);
            return None;
        }
        file.ok()
    }

    pub fn dump_stacks(&self, mut file: &File) -> Result<Value> {
        if self.call("vispython_dump_stacks", &[])?.trim() != "written" {
            return Ok(json!({"status": "unavailable"}));
        }
        file.rewind()?;
        let mut sample = String::new();
        file.take(64 * 1024).read_to_string(&mut sample)?;
        Ok(json!({"status": "written", "sample": sample}))
    }

    /// Import the modules that each block needs (asyncio, about 15 ms) before the
    /// first block arrives. The hello reply does not wait for this import.
    pub fn warm(&self) -> Result<()> {
        self.call("vispython_exec", &["__main__", "import asyncio", ""])?;
        Ok(())
    }

    pub fn exec(&self, code: &str) -> Result<()> {
        self.call("vispython_exec", &[SESSION, code, ""])?;
        Ok(())
    }

    pub fn value(&self, code: &str) -> Result<Value> {
        Ok(serde_json::from_str(
            &self.call("vispython_run", &[SESSION, code, ""])?,
        )?)
    }

    pub fn eval(&self, id: &str, source: &str) -> Result<Value> {
        Ok(serde_json::from_str(
            &self.call("vispython_run_block", &[SESSION, source, id])?,
        )?)
    }

    pub fn thread(&self) -> Result<String> {
        self.call("vispython_thread", &[])
    }

    pub fn interrupt(&self, thread: &str) -> Result<bool> {
        Ok(self
            .call("vispython_interrupt_thread", &[thread, "cancel"])?
            .trim()
            == "1")
    }
}

pub fn path(value: &Path) -> Result<&str> {
    value.to_str().context("Supply a UTF-8 path.")
}

fn paths(default: &Path, extra: &Value) -> Result<String> {
    let mut roots = vec![path(default)?];
    if let Some(extra) = extra.as_array() {
        for item in extra {
            roots.push(
                item.as_str()
                    .context("Supply absolute paths for the filesystem grants.")?,
            );
        }
    }
    ensure!(
        roots
            .iter()
            .all(|s| Path::new(s).is_absolute() && !s.contains(['\n', '\r', '\0'])),
        "Supply absolute paths for the filesystem grants."
    );
    Ok(roots.join("\n"))
}
