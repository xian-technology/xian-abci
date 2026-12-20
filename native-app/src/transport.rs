//! One versioned consensus session for offline checkpoint restore.

use std::io::{self, Read, Write};

use anyhow::{Context, Result, bail, ensure};
use prost::encoding::{WireType, encode_key, message};
use prost::{Message, encode_length_delimiter};

use crate::wire::{self, Role, request::Value as Request, response::Value as Reply};

const MAX_FRAME: usize = 96 * 1024 * 1024;
const CHUNK: usize = 64 * 1024;

pub fn serve(
    mut stream: impl Read + Write,
    mut handle: impl FnMut(Request) -> Result<Reply>,
) -> Result<()> {
    let mut opened = false;
    loop {
        let reply = match exchange(&mut stream, opened, &mut handle) {
            Ok(Some(reply)) => reply,
            Ok(None) => return Ok(()),
            Err(error) => {
                reject(&mut stream, &error);
                return Err(error);
            }
        };
        // A partial frame must never be followed by an error or another reply.
        send(&mut stream, reply)?;
        opened = true;
    }
}

fn exchange(
    reader: &mut impl Read,
    opened: bool,
    handle: &mut impl FnMut(Request) -> Result<Reply>,
) -> Result<Option<Reply>> {
    let Some(size) = read_size(reader)? else {
        ensure!(opened, "missing Malachite open frame");
        return Ok(None);
    };
    let limit = if opened { MAX_FRAME } else { 64 };
    ensure!(size <= limit, "application request exceeds frame limit");

    // Grow only with bytes received and leave the next request on the stream.
    let mut frame = Vec::new();
    reader.take(size as u64).read_to_end(&mut frame)?;
    ensure!(frame.len() == size, "truncated application request");
    let request = wire::Request::decode(&frame[..])?
        .value
        .context("missing operation")?;
    if !opened {
        let Request::Open(hello) = request else {
            bail!("expected a Malachite v1 open frame");
        };
        ensure!(hello.version == 1, "expected a Malachite v1 open frame");
        ensure!(
            hello.role() == Role::Consensus,
            "expected a consensus connection"
        );
        return Ok(Some(Reply::Open(hello)));
    }
    ensure!(
        !matches!(request, Request::Open(_) | Request::Query(_)),
        "operation is unavailable on the consensus connection"
    );
    handle(request).map(Some)
}

fn read_size(reader: &mut impl Read) -> Result<Option<usize>> {
    let mut prefix: [u8; 10] = Default::default();
    for index in 0..prefix.len() {
        match reader.read_exact(&mut prefix[index..=index]) {
            Err(error) if index == 0 && error.kind() == io::ErrorKind::UnexpectedEof => {
                return Ok(None);
            }
            result => result?,
        }
        if prefix[index] < 0x80 {
            return Ok(Some(prost::decode_length_delimiter(&prefix[..=index])?));
        }
    }
    bail!("invalid application frame length")
}

fn fits(size: usize, response: &wire::Response) -> bool {
    let limit = if matches!(response.value, Some(Reply::FinalizeBlock(_))) {
        i32::MAX as usize
    } else {
        MAX_FRAME
    };
    size <= limit
}

fn reject(writer: &mut impl Write, error: &anyhow::Error) {
    let reply = wire::Response {
        value: Some(Reply::Error(error.to_string())),
    };
    if fits(reply.encoded_len(), &reply) {
        let _ = writer.write_all(&reply.encode_length_delimited_to_vec());
        let _ = writer.flush();
    }
}

fn send(writer: &mut impl Write, reply: Reply) -> Result<()> {
    let envelope = wire::Response { value: Some(reply) };
    let size = envelope.encoded_len();
    if !fits(size, &envelope) {
        let error = anyhow::anyhow!("application response exceeds frame limit");
        reject(writer, &error);
        return Err(error);
    }
    if let Some(Reply::FinalizeBlock(block)) = envelope.value {
        write_block(writer, size, block)?;
    } else {
        writer.write_all(&envelope.encode_length_delimited_to_vec())?;
    }
    writer.flush()?;
    Ok(())
}

// The two outer lengths are known without serializing any receipts. Encode
// events, receipts and validator updates separately, then let prost write the
// remaining fields in order. Keep at most one entry plus a chunk in flight.
fn write_block(
    writer: &mut impl Write,
    size: usize,
    mut block: wire::ResponseFinalizeBlock,
) -> Result<()> {
    let mut pending = Vec::with_capacity(CHUNK);
    encode_length_delimiter(size, &mut pending)?;
    encode_key(26, WireType::LengthDelimited, &mut pending); // Response.finalize_block
    encode_length_delimiter(block.encoded_len(), &mut pending)?;
    write_entries(writer, &mut pending, 1, std::mem::take(&mut block.events))?;
    write_entries(
        writer,
        &mut pending,
        2,
        std::mem::take(&mut block.tx_results),
    )?;
    write_entries(
        writer,
        &mut pending,
        3,
        std::mem::take(&mut block.validator_updates),
    )?;
    block.encode(&mut pending)?;
    for slice in pending.chunks(CHUNK) {
        writer.write_all(slice)?;
    }
    Ok(())
}

fn write_entries(
    writer: &mut impl Write,
    pending: &mut Vec<u8>,
    tag: u32,
    entries: Vec<impl Message>,
) -> Result<()> {
    for entry in entries {
        message::encode(tag, &entry, pending);
        let full = pending.len() / CHUNK * CHUNK;
        for slice in pending[..full].chunks(CHUNK) {
            writer.write_all(slice)?;
        }
        pending.drain(..full);
    }
    Ok(())
}

#[cfg(test)]
mod tests;
