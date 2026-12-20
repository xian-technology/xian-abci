# Private application transport

The Rust Malachite node connects to the [Xian application](../xian/README.md)
over a private Unix socket. The first frame negotiates the version and session
role. The consensus session owns state transitions. A dedicated admission
session carries transaction checks, and bounded read sessions each serve a
single info or query request.

- [malachite_server.py](malachite_server.py) owns the server lifecycle,
  session limits and role-specific dispatch.
- [utils.py](utils.py) handles length-prefixed protobuf frames and logging.
- `malachite/v1/` contains generated Python types for the
  [shared application schema](../../protos/README.md).

The consensus writer sends each successful `FinalizeBlock` reply as one
length-prefixed `Response`. It sizes the fields individually and serializes
one entry at a time into 64 KiB writes, waiting for transport capacity
between writes. This avoids copying all receipts into an outer protobuf.
The application still holds the finalized block and the encoder can use
temporary space for a single serialized entry. An interrupted frame ends
the connection. Keep the streamed bytes identical to the generated encoder
when changing the schema.

Application behavior belongs in `../xian/`.
