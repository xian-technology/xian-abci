# xian-abci

[![CI](https://github.com/xian-technology/xian-abci/actions/workflows/validate.yml/badge.svg)](https://github.com/xian-technology/xian-abci/actions/workflows/validate.yml)
[![PyPI](https://img.shields.io/pypi/v/xian-tech-abci.svg)](https://pypi.org/project/xian-tech-abci/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/xian-technology/xian-abci/blob/main/LICENSE)

`xian-abci` is the Xian node software: the application that executes blocks,
and the Rust `xian-malachite` node that runs consensus and serves the client
RPC. It also holds the services around a node: indexing (BDS), metrics,
snapshots and an optional dashboard.

The PyPI package [`xian-tech-abci`](https://pypi.org/project/xian-tech-abci/)
installs the application, the dashboard and the backend tools. The signed node
images from [`xian-stack`](https://github.com/xian-technology/xian-stack)
package the application and the Rust node from the same revision. To run a node,
start with the [node documentation](https://docs.xian.technology/node/).

## Overview

```mermaid
flowchart LR
  Node["Rust Malachite node and transaction queue"] -->|Private Unix socket| ABCI["ABCI handlers"]
  ABCI --> Executor["Transaction processor"]
  Executor --> VM["Rust xian-vm-core: execution, fees and rewards"]
  Executor --> State["Chain state"]
  ABCI -->|Commit notification| BDS["Asynchronous BDS indexer"]
  BDS -->|Read blocks and results| Node
  State --> Snapshots["Export and snapshot tools"]
  ABCI --> Metrics["Metrics"]
  Dashboard["Optional dashboard"] --> RPC["Node RPC and application queries"]
  CLI["xian-cli and xian-stack"] --> Entrypoints["xian-abci entrypoints"]
```

The two processes talk over a private Unix socket. The native VM
(`xian-tech-vm-core`) is a required dependency: it executes blocks and is the
one implementation of transaction admission (CheckTx, PrepareProposal,
ProcessProposal and FinalizeBlock). It includes the native MatRiCT verifier for
private XIAN.

Deployed validators run the Python application by default. A Rust application
that can replay, propose and simulate blocks lives in
[native-app](https://github.com/xian-technology/xian-abci/blob/main/native-app/README.md).

## Quick Start

You need Python 3.14, [uv](https://docs.astral.sh/uv/) and a sibling checkout of
[`xian-contracting`](https://github.com/xian-technology/xian-contracting).

```bash
uv sync --group dev
uv run xian-abci --help
```

The easiest way to run the node is a local network from
[`xian-stack`](https://github.com/xian-technology/xian-stack), which builds both
processes and creates a fresh genesis.

## Commands

| Command | Purpose |
| --- | --- |
| `xian-abci` | run the application process for a Malachite node |
| `xian-dashboard` | run the optional dashboard |
| `xian-export-state` | export committed state |
| `xian-state-snapshot` | list, export, verify or import offline state snapshots |
| `xian-bds-reindex` | backfill the local BDS index from a node RPC |
| `xian-bds-snapshot` | export and import BDS snapshots |
| `xian-bds-spool` | drain or compact the queue of blocks that wait for indexing |

Run each one with `uv run <command> --help`.

## Running the Processes Directly

Pass the same private socket path to both processes:

```bash
uv run xian-abci --malachite-home /path/to/node-home --socket /path/to/private/abci.sock
```

The application reads `config/genesis.json` and the optional `config/xian.toml`
from the node home, and stores committed state in its `xian/` directory. Metrics
are opt-in through `xian.toml`. Exporters that share a host each need their own
`metrics_port`.

Malachite starts from a fresh genesis. The node can include verified duplicate
votes in decided blocks and apply the configured evidence penalties. The
[Malachite node guide](https://github.com/xian-technology/xian-abci/blob/main/malachite-node/README.md) covers proof collection and
clock rules.

### Transaction admission during a storage fault

If the Python application cannot read committed state, the node reports a
temporary request failure. Retry with the same signed bytes. A pending
transaction keeps its nonce until it expires, commits or fails a later check.

### Estimating transaction fees

A [completed simulation](https://github.com/xian-technology/xian-abci/blob/main/docs/API.md#simulation)
includes the fee in XIAN and the committed fee policy. Check the mode before
reserving funds. Free metered chains still require a chi budget.

### Matching VM build

This node requires `xvm-host-api-3`. At startup the application checks the
native interfaces, even when the execution and admission revisions match.
Install the matching VM and rebuild native replay tools before restarting.
The LMDB format is unchanged. In a source checkout, rebuild the binding
from the sibling repo:

```bash
uv sync --locked --reinstall-package xian-tech-vm-core
```

### Private transfers

Fresh networks start with private transfers disabled. The MatRiCT genesis
profile opts into native private XIAN with strict accounts, paid metering and
ML-DSA-65 validators. Replay or recovery of a network with the historical BN254
pool needs the immutable release that network ran.

## Principles

- **Deterministic chain execution.** The ABCI handlers, transaction execution,
  rewards, validators and query behavior must give the same result on every node.
- **Backend, not UX.** Operator-facing lifecycle commands belong in
  [`xian-cli`](https://github.com/xian-technology/xian-cli). This repo exposes
  importable helpers and backend-oriented commands only.
- **Universal node runtime.** No network-specific genesis files, seeds or
  snapshots. Committed chain assets live in
  [`xian-configs`](https://github.com/xian-technology/xian-configs).
- **Contract semantics live elsewhere.** Changes to contract execution belong in
  [`xian-contracting`](https://github.com/xian-technology/xian-contracting).
- **No orchestration.** Containers and local networks belong in
  [`xian-stack`](https://github.com/xian-technology/xian-stack).

## Key Directories

- `src/xian/` — the application
  - `methods/` — ABCI request handlers (CheckTx, proposal checks, FinalizeBlock,
    Commit, Query)
  - `services/` — BDS indexing and offline application snapshots
  - `cli/` — backend and developer entrypoints around importable helpers
  - `dashboard/` — the optional operator dashboard
  - `tools/` — one-off upgrade data and state-patch payloads; put reusable code
    in importable helpers under `src/xian/` instead
- `src/abci/` — private Unix socket server and protocol glue
- `malachite-node/` — Rust consensus host, transaction queue and client RPC
- `native-app/` — the Rust application: replay, proposals, queries, simulation
- `protos/` — ABCI schemas shared by the Rust host and the Python application;
  `build_proto.py` regenerates the checked-in Python stubs
- `scripts/` — validation and manual benchmark entrypoints
- `tests/` — unit, ABCI-method, integration, governance, tools and system tests
- `docs/` — architecture, API surface, safety invariants, snapshots and backlog

## Validation

Full validation, used for releases:

```bash
./scripts/validate-release.sh
```

It uses Python 3.14 by default (override with `XIAN_ABCI_VALIDATE_PYTHON`) and
runs two scripts:

- `./scripts/validate-repo.sh` — protobuf regeneration and stale-stub checks,
  lint, formatting and the full Python test suite, with the transaction
  admission parity corpus (`tests/unit/test_admission_parity.py`)
- `./scripts/validate-malachite.sh` — Rust formatting, Clippy and tests for the
  locked Malachite node crate

`./scripts/validate-replay.sh` checks the Rust application in `native-app/`.

Full validation also needs sibling checkouts of `xian-contracts`, `xian-configs` and
`xian-stack`.

Faster local loops:

```bash
uv run ruff check .
uv run ruff format --check .
uv run pytest
uv run pytest tests/unit/test_node_setup.py
```

CI provides PostgreSQL 18.7 for the BDS tests. To mirror that, expose Postgres
at `postgresql://postgres:1234@localhost:5432/xian`, with a fresh database or a
snapshot that matches the runtime schema. CI also runs admission and block
replay against a fresh, non-editable install from `uv.lock`.

## Related Docs

- [AGENTS.md](https://github.com/xian-technology/xian-abci/blob/main/AGENTS.md) — guidance for AI agents and contributors
- [docs/README.md](https://github.com/xian-technology/xian-abci/blob/main/docs/README.md) — index of internal design notes
- [docs/ARCHITECTURE.md](https://github.com/xian-technology/xian-abci/blob/main/docs/ARCHITECTURE.md) — components and dependency direction
- [docs/BACKLOG.md](https://github.com/xian-technology/xian-abci/blob/main/docs/BACKLOG.md) — open work and follow-ups
- [docs/API.md](https://github.com/xian-technology/xian-abci/blob/main/docs/API.md) — ABCI and helper API surface
- [docs/SAFETY_INVARIANTS.md](https://github.com/xian-technology/xian-abci/blob/main/docs/SAFETY_INVARIANTS.md) — invariants the runtime must preserve
- [docs/SNAPSHOTS_AND_PRUNING.md](https://github.com/xian-technology/xian-abci/blob/main/docs/SNAPSHOTS_AND_PRUNING.md) — snapshot, pruning and BDS retention model
- [docs/CHAIN_ASSETS.md](https://github.com/xian-technology/xian-abci/blob/main/docs/CHAIN_ASSETS.md) — split between this repo and `xian-configs`
- [docs/TIME_SEMANTICS.md](https://github.com/xian-technology/xian-abci/blob/main/docs/TIME_SEMANTICS.md) — block-time and timestamp rules
- [docs/Governance.md](https://github.com/xian-technology/xian-abci/blob/main/docs/Governance.md) — on-chain governance behavior

## License

MIT, see [LICENSE](https://github.com/xian-technology/xian-abci/blob/main/LICENSE). Portions of the socket server come from
[py-abci](https://github.com/davebryson/py-abci) under Apache 2.0; see
[THIRD_PARTY_NOTICES.md](https://github.com/xian-technology/xian-abci/blob/main/THIRD_PARTY_NOTICES.md).
