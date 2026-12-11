# abci

## Purpose

This package connects the consensus process to the Xian application in
`../xian/` over private Unix sockets.

## Contents

- `server.py` — asyncio Unix server that speaks the ABCI socket protocol with
  CometBFT, frames protobuf messages, and dispatches requests to the
  application.
- `malachite_server.py` — versioned Malachite application protocol with one
  consensus session and bounded one-request read sessions. A read session
  carries `Info` or `Query` and can close independently of the consensus
  session. The version and session role are negotiated in the first frame.
- `utils.py` — shared helpers for the server layer.

## Notes

- This layer is protocol glue. Application behavior (transaction execution,
  queries, consensus state) belongs in `../xian/`, not here.
- The protobuf types come from the generated stubs under `../tendermint/`
  and `malachite/v1/`. Regenerate them through the repo-root `build_proto.py`.

## Next

- See [`../xian/README.md`](../xian/README.md) for the application that this
  server hosts.
