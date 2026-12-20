# xian-abci

`xian-abci` provides the Xian application runtime and the Rust Malachite node
for fresh local chains. The application owns deterministic chain execution,
ABCI request handling, state export and offline snapshots, and node services
such as BDS indexing and metrics.

The PyPI package `xian-tech-abci` installs the `xian-abci` application process,
the dashboard, and backend tools. The Rust `xian-malachite` binary runs
consensus and serves the client RPC. The `xian-stack` images
package both processes from the same revision.

For certified checkpoint validation and private candidate testing with
matching sibling source checkouts, see [native replay, proposals, queries and
simulation](native-app/README.md). Deployed validators still use the Python
application.

## Runtime Shape

```mermaid
flowchart LR
  Node["Rust Malachite node and transaction queue"] -->|Private Unix socket| ABCI["ABCI handlers"]
  ABCI --> Executor["Transaction processor"]
  Executor --> VM["Rust xian-vm-core: execution, fees and rewards"]
  Executor --> State["Chain state"]
  ABCI -->|commit notification| BDS["Asynchronous BDS indexer"]
  BDS -->|Read blocks and results| Node
  State --> Snapshots["Export and snapshot tools"]
  ABCI --> Metrics["Metrics"]
  Dashboard["Optional dashboard"] --> RPC["Node RPC and application queries"]
  CLI["xian-cli and xian-stack"] --> Entrypoints["xian-abci entrypoints"]
```

## Quick Start

Bootstrap the development environment with `uv`:

```bash
UV_CACHE_DIR=/tmp/uv-cache uv sync --group dev
```

Inspect the available command surface:

```bash
uv run xian-abci --help
uv run xian-dashboard --help
uv run xian-export-state --help
uv run xian-state-snapshot --help
uv run xian-bds-reindex --help
uv run xian-bds-snapshot --help
uv run xian-bds-spool --help
```

The native VM (`xian-tech-vm-core`) is a required dependency: it executes
blocks and is the one transaction admission implementation (CheckTx,
PrepareProposal, ProcessProposal and FinalizeBlock). It includes the native
MatRiCT verifier. Fresh networks start with private transfers disabled. The
MatRiCT genesis profile opts into native private XIAN with strict accounts,
paid metering, and ML-DSA-65 validators. The historical BN254 pool requires
the immutable release used by its original network for replay or recovery.

Use the VM build paired with this node. The Python application checks the
native interfaces during startup, even when execution and admission
revisions match. If it reports a missing operation, install the matching
build before restarting. For a source checkout, rebuild the binding from
the matching sibling with `uv sync --locked --reinstall-package xian-tech-vm-core`.

Use [`xian-stack`](../xian-stack) to build the node and start a local Malachite
network. The private application process reads `config/genesis.json` and the
optional `config/xian.toml` from the node home and stores committed state in its
`xian/` directory. Metrics are opt-in through `xian.toml`, with a distinct
`metrics_port` for each exporter on a shared host. When running the processes
directly, pass the same private Unix socket path to both processes:

```bash
uv run xian-abci --malachite-home /path/to/node-home --socket /path/to/private/abci.sock
```

Malachite starts from a fresh genesis. The node can include verified duplicate
votes in decided blocks and apply the configured evidence penalties. See the
[Malachite node guide](malachite-node/README.md) for proof collection and clock
rules.

## Principles

- **Deterministic chain execution.** The ABCI handlers, transaction execution,
  rewards, validators, and query behavior live here and must be deterministic
  across nodes.
- **Backend, not UX.** Operator-facing lifecycle commands belong in
  [`xian-cli`](../xian-cli). This repo exposes importable helpers and
  backend-oriented CLIs only.
- **Universal node runtime.** No network-specific genesis files, seeds, or
  snapshots. Committed chain assets live in
  [`xian-configs`](../xian-configs).
- **Contract semantics live elsewhere.** Changes to contract execution
  semantics belong in [`xian-contracting`](../xian-contracting), not here.
- **No Compose / orchestration.** Container lifecycle and local-stack
  orchestration belong in [`xian-stack`](../xian-stack).

Local `uv` development requires a sibling checkout of
`../xian-contracting`. Full validation also uses sibling checkouts of
`../xian-contracts`, `../xian-configs`, and `../xian-stack`.

## Key Directories

- `src/xian/` — repo-owned node runtime: ABCI handlers, services, utilities,
  and CLI entrypoints.
  - `methods/` — ABCI request handlers (CheckTx, proposal checks, FinalizeBlock,
    Commit, Query).
  - `services/` — background services such as the simulator and BDS support.
  - `cli/` — backend and developer entrypoints (export-state,
    BDS helpers, …) wrapping importable helpers.
  - `tools/` — one-off upgrade data and state-patch payloads. Treated as a
    transition area; new code should live as importable helpers under
    `src/xian/`.
  - `dashboard/` — the optional operator dashboard.
- `malachite-node/` — Rust consensus host, transaction queue and client RPC.
- `src/abci/` — private Unix socket server and protocol glue.
- `protos/` — ABCI protobuf schemas shared by the Rust host and Python application.
- `build_proto.py` — regenerates checked-in protobuf Python stubs under `src/`.
- `scripts/` — repo-level validation and manual benchmark entrypoints.
- `tests/` — unit, ABCI-method, integration, governance, tools, and system
  coverage.
- `docs/` — architecture notes, API surface, safety invariants, snapshots /
  pruning model, governance, and backlog.

## Validation

Preferred full validation entrypoint, used for releases:

```bash
./scripts/validate-release.sh
```

It defaults to Python `3.14` (override with `XIAN_ABCI_VALIDATE_PYTHON`) and
runs:

- `./scripts/validate-repo.sh`, including protobuf regeneration and stale-stub
  checks, lint, formatting, and the full node test suite (with the transaction
  admission parity corpus, `tests/unit/test_admission_parity.py`)
- `./scripts/validate-malachite.sh`, including Rust formatting, Clippy, and
  tests for the locked Malachite node crate

Faster local loops:

```bash
UV_CACHE_DIR=/tmp/uv-cache uv run ruff check .
UV_CACHE_DIR=/tmp/uv-cache uv run ruff format --check .
UV_CACHE_DIR=/tmp/uv-cache uv run pytest
UV_CACHE_DIR=/tmp/uv-cache uv run pytest tests/unit/test_node_setup.py
```

Use a fresh BDS database or a snapshot matching the runtime schema.
CI provisions PostgreSQL 18.7 for the BDS-backed paths. To mirror that locally, expose
Postgres at `postgres://postgres:1234@localhost:5432/xian`.
CI also runs admission and block replay against a fresh, non-editable install
from `uv.lock`, alongside the editable development build.

## Related Docs

- [AGENTS.md](AGENTS.md) — repo-specific guidance for AI agents and contributors
- [docs/README.md](docs/README.md) — index of internal design notes
- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — major components and dependency direction
- [docs/BACKLOG.md](docs/BACKLOG.md) — open work and follow-ups
- [docs/API.md](docs/API.md) — ABCI and helper API surface
- [docs/SAFETY_INVARIANTS.md](docs/SAFETY_INVARIANTS.md) — invariants the runtime must preserve
- [docs/SNAPSHOTS_AND_PRUNING.md](docs/SNAPSHOTS_AND_PRUNING.md) — snapshot, pruning, and BDS retention model
- [docs/CHAIN_ASSETS.md](docs/CHAIN_ASSETS.md) — split between this repo and `xian-configs`
- [docs/TIME_SEMANTICS.md](docs/TIME_SEMANTICS.md) — block-time and timestamp rules
- [docs/Governance.md](docs/Governance.md) — on-chain governance behavior
