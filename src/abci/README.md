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

Application behavior belongs in `../xian/`.
