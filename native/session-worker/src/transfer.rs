//! Transfer sealed bytes outside the control frame. Python owns the codecs.
use crate::bridge::{Bridge, path};
use crate::session::{failure, value};
use anyhow::{Context, Result, bail, ensure};
use base64::{Engine as _, engine::general_purpose::STANDARD};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};

const LIMIT: u64 = 256 << 20;
const CHUNK: u64 = 768 << 10;
const SOURCE: u64 = 4 << 20;

pub struct Transfer {
    input: PathBuf,
    output: PathBuf,
}

impl Transfer {
    pub fn new(scratch: &Path) -> Self {
        Self {
            input: scratch.join("state-transfer-in"),
            output: scratch.join("state-transfer-out"),
        }
    }

    pub fn has_source(message: &Value) -> bool {
        let fields = message.as_object().unwrap();
        (message["source"].is_string() && !fields.contains_key("source_ref"))
            || (message["source_ref"].is_object() && !fields.contains_key("source"))
    }

    pub fn source(&self, message: &Value) -> Result<String> {
        ensure!(Self::has_source(message), "Expected one source field.");
        if let Some(text) = message["source"].as_str() {
            return Ok(text.to_owned());
        }
        let result = (|| {
            let mut file = File::open(&self.input)?;
            let mut bytes = Vec::new();
            (&mut file).take(SOURCE + 1).read_to_end(&mut bytes)?;
            ensure!(
                !bytes.is_empty() && bytes.len() as u64 <= SOURCE,
                "Invalid source size."
            );
            ensure!(
                json!({"size": bytes.len(), "digest": format!("{:x}", Sha256::digest(&bytes))})
                    == message["source_ref"],
                "Invalid source seal."
            );
            Ok(String::from_utf8(bytes)?)
        })();
        cleaned(result, &self.input)
    }

    pub fn check(&self, bridge: &Bridge, message: &Value) -> Result<Value> {
        let error = || {
            failure(
                "invalid_source",
                "The worker could not verify the source transfer.",
            )
        };
        let Ok(text) = self.source(message) else {
            return Ok(error());
        };
        let argument = json!(text);
        if message.get("source_ref").is_none() {
            return bridge
                .value(&format!(
                    "__import__('vis_session_source').check(globals(), {argument})"
                ))
                .map(value);
        }
        let result = bridge.value(&format!(
            "__import__('vis_session_source').check(globals(), {argument}, {SOURCE})"
        ))?;
        let Some(replacement) = result["source"].as_str() else {
            return Ok(value(result));
        };
        let sealed = (|| {
            remove(&self.output)?;
            File::create_new(&self.output)?.write_all(replacement.as_bytes())?;
            seal(&self.output)
        })();
        Ok(sealed.map_or_else(
            |_| error(),
            |reference| value(json!({"problems": result["problems"], "source_ref": reference})),
        ))
    }

    pub fn capture(&self, bridge: &Bridge) -> Value {
        let result = (|| {
            remove(&self.output)?;
            bridge.exec(&format!(
                "__import__('vis_session_checkpoint').capture(globals(), {})",
                json!(path(&self.output)?)
            ))?;
            seal(&self.output)
        })();
        result.map_or_else(
            |_| {
                failure(
                    "capture_failed",
                    "The worker could not capture the checkpoint.",
                )
            },
            value,
        )
    }

    pub fn operation(&self, bridge: &Bridge, message: &Value) -> Value {
        let result = match message["op"].as_str() {
            Some("state_chunk") => {
                let result = self.chunk(message);
                if result.is_err() && message["action"] == "write" {
                    let _ = remove(&self.input);
                }
                result.map(value)
            }
            Some("migrate_state") => cleaned(self.migrate(bridge, message), &self.input),
            Some("restore_state") => {
                let result = self.restore(bridge, message);
                cleaned(cleaned(result, &self.input), &self.output).map(value)
            }
            _ => unreachable!(),
        };
        result.unwrap_or_else(|_| {
            failure(
                "invalid_state_transfer",
                "The worker could not complete the state transfer.",
            )
        })
    }

    fn chunk(&self, frame: &Value) -> Result<Value> {
        let offset = frame["offset"]
            .as_u64()
            .filter(|n| *n < LIMIT)
            .context("Invalid offset.")?;
        match frame["action"].as_str() {
            Some("write") => {
                let data = frame["data"]
                    .as_str()
                    .filter(|s| s.len() as u64 <= CHUNK / 3 * 4)
                    .context("Invalid chunk length.")?;
                let bytes = STANDARD.decode(data)?;
                ensure!(
                    !bytes.is_empty() && offset + bytes.len() as u64 <= LIMIT,
                    "Invalid chunk length."
                );
                let mut file = OpenOptions::new()
                    .append(true)
                    .create_new(offset == 0)
                    .open(&self.input)?;
                ensure!(file.metadata()?.len() == offset, "Unexpected chunk offset.");
                file.write_all(&bytes)?;
                Ok(json!({}))
            }
            Some("read") => {
                let size = frame["size"]
                    .as_u64()
                    .filter(|n| (1..=CHUNK).contains(n))
                    .context("Invalid chunk size.")?;
                let mut file = File::open(&self.output)?;
                ensure!(
                    offset + size <= file.metadata()?.len(),
                    "Invalid chunk range."
                );
                let mut bytes = vec![0; size as usize];
                file.seek(SeekFrom::Start(offset))?;
                file.read_exact(&mut bytes)?;
                Ok(json!({"offset": offset, "data": STANDARD.encode(bytes)}))
            }
            _ => bail!("Invalid chunk action."),
        }
    }

    fn migrate(&self, bridge: &Bridge, frame: &Value) -> Result<Value> {
        verify(&self.input, &frame["seal"])?;
        remove(&self.output)?;
        if frame["from"]
            != json!({"runtime_id":"python", "format_id":"vis-python", "format_version":1})
        {
            return Ok(failure(
                "unsupported_state_format",
                "The worker does not recognize this checkpoint format.",
            ));
        }
        let result = bridge.value(&format!(
            "__import__('vis_state_migration').convert({}, {})",
            json!(path(&self.input)?),
            json!(path(&self.output)?)
        ))?;
        if let Some(error) = result.get("error") {
            return Ok(failure(
                error.as_str().unwrap_or("invalid_state_transfer"),
                "The worker refused an old checkpoint artifact.",
            ));
        }
        Ok(value(seal(&self.output)?))
    }

    fn restore(&self, bridge: &Bridge, frame: &Value) -> Result<Value> {
        verify(&self.input, &frame["seal"])?;
        bridge.value(&format!(
            "__import__('vis_session_checkpoint').restore_transfer(globals(), {})",
            json!(path(&self.input)?)
        ))?;
        Ok(json!({}))
    }
}

fn verify(path: &Path, expected: &Value) -> Result<()> {
    ensure!(&seal(path)? == expected, "Invalid transfer seal.");
    Ok(())
}

fn seal(path: &Path) -> Result<Value> {
    let file = File::open(path)?;
    let mut digest = Sha256::new();
    let size = io::copy(&mut file.take(LIMIT + 1), &mut digest)?;
    ensure!((1..=LIMIT).contains(&size), "Invalid transfer size.");
    Ok(json!({"size": size, "digest": format!("{:x}", digest.finalize())}))
}

fn remove(path: &Path) -> io::Result<()> {
    match fs::remove_file(path) {
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(()),
        other => other,
    }
}

fn cleaned<T>(result: Result<T>, path: &Path) -> Result<T> {
    remove(path)?;
    result
}
