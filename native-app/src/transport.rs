//! Versioned application streams for offline checkpoint replay.

mod pair;
pub use pair::serve_pair;

use std::io::{self, Read, Write};

use anyhow::{Context, Result, bail, ensure};
use prost::encoding::{WireType, encode_key, message};
use prost::{Message, encode_length_delimiter};

use crate::wire::{self, Role, request::Value as Request, response::Value as Reply};

/// The owner captures immutable inputs before returning work to a reader.
pub type Deferred = Box<dyn FnOnce() -> Result<Reply> + Send>;

pub enum Dispatch {
    Ready(Reply),
    Later(Deferred),
}

const MAX_FRAME: usize = 96 * 1024 * 1024;
const CHUNK: usize = 64 * 1024;

pub fn serve(
    mut stream: impl Read + Write,
    mut handle: impl FnMut(Request) -> Result<Reply>,
) -> Result<()> {
    let hello = handshake(&mut stream)?;
    if hello.role() != Role::Consensus {
        let error = anyhow::anyhow!("expected a consensus connection");
        reject(&mut stream, &error);
        return Err(error);
    }
    send(&mut stream, Reply::Open(hello))?;
    requests(stream, MAX_FRAME, |request| {
        ensure!(
            !matches!(request, Request::Open(_) | Request::Query(_)),
            "operation is unavailable on the consensus connection"
        );
        handle(request)
    })
}

fn handshake(stream: &mut (impl Read + Write)) -> Result<wire::Open> {
    receive(stream, 64)
        .and_then(|request| {
            let Some(Request::Open(hello)) = request else {
                ensure!(request.is_some(), "missing Malachite open frame");
                bail!("expected a Malachite v1 open frame");
            };
            ensure!(hello.version == 1, "expected a Malachite v1 open frame");
            Ok(hello)
        })
        .inspect_err(|error| reject(stream, error))
}

fn requests(
    mut stream: impl Read + Write,
    limit: usize,
    mut handle: impl FnMut(Request) -> Result<Reply>,
) -> Result<()> {
    while let Some(reply) = receive(&mut stream, limit)
        .and_then(|request| request.map(&mut handle).transpose())
        .inspect_err(|error| reject(&mut stream, error))?
    {
        // A partial frame must never be followed by an error or another reply.
        send(&mut stream, reply)?;
    }
    Ok(())
}

fn receive(reader: &mut impl Read, limit: usize) -> Result<Option<Request>> {
    frame(reader, limit)?
        .map(|request| request.value.context("missing operation"))
        .transpose()
}

fn frame(reader: &mut impl Read, limit: usize) -> Result<Option<wire::Request>> {
    let Some(size) = read_size(reader)? else {
        return Ok(None);
    };
    ensure!(size <= limit, "application request exceeds frame limit");

    // Grow only with bytes received and leave the next request on the stream.
    let mut frame = Vec::new();
    reader.take(size as u64).read_to_end(&mut frame)?;
    ensure!(frame.len() == size, "truncated application request");
    Ok(Some(wire::Request::decode(&frame[..])?))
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
