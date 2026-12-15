# Transitive dependency replacements

The node pins Malachite and libcrux. Their resolved graph still selects
three unmaintained packages. The path patches in the parent Cargo.toml
keep the node and Linux image on the same inputs. Remove each patch once
the upstream graph no longer needs it. Keep the Cargo lockfile, release
revision and Docker build context together.

| Local package | Change | Upstream source |
| --- | --- | --- |
| humantime-serde 1.1.1 | Xian adapter re-exporting the two duration serde functions Malachite uses from awhile 0.9.0 | No upstream source copied |
| netlink-packet-core 0.8.2 | Use pastey 0.2.3 under the existing macro import name for Linux interface discovery | crates.io SHA-256 `b897d7bd4f0af82e68d40d0344cf37e97f9c97ddf74a098de3e4da05e96ca395` |
| hax-lib-macros 0.3.7 | Use proc-macro-error3 3.1.1 with syn2 for diagnostics when compiling with cfg(hax) | crates.io SHA-256 `28da835a5f153e9f3d0cc1f42ee605a1cfa9093c93348193793d60a1b0908b51` |

For the two upstream packages retain the published src tree, README and
license. Keep the normalized manifest with publishing disabled and omit
the netlink examples and their development dependency. In the Hax sources
replace the diagnostics crate path and mark the changed files. Hax is a
formal extraction configuration outside the node runtime.

## Check for retirement candidates

From the xian-abci root, run `python3 scripts/check_malachite_patches.py`
with Python 3.11+, Cargo and cargo-audit (tested with 0.23.0). The check
needs network access to refresh registry and advisory data. It removes one
compatibility patch at a time in a temporary copy, resolves a fresh lockfile
and audits it without compiling packages or editing the checkout. The local
`libp2p-noise` transport must remain the only Noise source.

The first trial keeps the manifest pins. If it finds no clean candidate,
a second trial allows a newer Malachite or libcrux release. Both trials can
change transitive versions. Neither trial changes the shipped lockfile.

- `KEEP` means the original unmaintained dependency still appears.
- `REVIEW` means the resolution passed the audit. Review the version changes
  and API compatibility before proposing removal.
- `BLOCKED` means another advisory or warning requires investigation.
- `ERROR` means the trial could not complete. Both errors and blocked
  trials produce a nonzero exit status.

For a candidate, remove only that patch and its directory on a review branch,
apply any required parent upgrade, and regenerate the lockfile. Check the
Stack image build context if the last compatibility patch goes away.

When updating these dependencies, check `cargo tree --locked --target all`
and `cargo audit --deny warnings`, run the node validation suite and build
the Linux image. Compare the source with the checksum-verified crate archive.
The release commit authenticates local patch content. Cargo.lock does not
include checksums for path dependencies.
