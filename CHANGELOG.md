# Changelog

The headings set the next version, see the
[changelog rules](https://github.com/xian-technology/xian-meta/blob/main/docs/REPO_CONVENTIONS.md#changelog).
Earlier releases are on [GitHub](https://github.com/xian-technology/xian-abci/releases).

## Unreleased

### Fixed

- State patches can't write records only the node writes, such as the nonce of
  an account. A nonce that is no number could stop a proposer that still had a
  transaction of that account pending.
- The native application refuses a transaction whose sender has a balance that
  is no number, like the Python application. Before, it ended.
- A node that can't read its fee policy or runtime features at startup exits
  with status 1 instead of 0.
- `/bds_status` says that the index has an old format and has to be reset. Before,
  it pointed to Postgres.

## 0.14.0 - 2026-12-25

### Changed

- Nodes run execution revision 23 and admission revision 11. All validators of
  a network have to switch together.
- A block now reports what the chain itself changes: penalties, rebalances,
  time records and patches. The index stores them with the origin `system`, so
  a jailed validator no longer looks active there.
- State patches can't write the validator record of the node, or time records
  that would stop the chain. This includes the clock for staking deadlines.
- One sender can hold at most 64 transactions and 512 KiB in the transaction
  pool once it is half full.
- RPC connections, open replies and request sizes have fixed limits, listed in
  the README of `malachite-node`. A JSON-RPC request takes at most 16
  parameters without nested values.
- `contract_methods` lists only the functions a transaction can call.
- A genesis in which the deployer account holds a role is refused, because
  nobody can sign for that account.

### Fixed

- A voted `rebalance_interval` of any size can no longer stop the chain.
- After all validators restart together, the first block usually takes less
  than three seconds instead of up to eleven.
- The relay and the remote signer keep running when they run out of file
  handles.
- Token names from the index no longer carry quotation marks.
- `/token_balances` writes small balances in full, `0.00000001` instead of
  `1E-8`.
- `/dex_candles` ignores a `start` or `end` too large to be a date, like any
  other value that is no date, instead of failing.
- The dashboard lists the state variables of a contract.
- The dashboard finds state keys that contain a quotation mark or a backslash.
- One dashboard client with a malformed filter no longer cuts off the events
  of all others.
- Simulating a contract submission with a name that is not text gives the
  result a block would give.
- Startup errors name the file, setting or address that is wrong, and what to
  do when a node refuses its key or home.
