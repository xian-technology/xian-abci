# Xian TCP security upgrade

Malachite 0.9.0 selects libp2p-noise directly in its TCP swarm builder.
This path patch starts from the MIT-licensed libp2p-noise 0.47.0 source
(crates.io SHA-256 7895a7bf90479291bff16ffddca81f539fc59d62c17b3cce17620cf75abaa6fd).
The upstream files retain their copyright and license notices.

Xian adds xian.rs, dependencies and the outer authenticated TLS connection
in lib.rs. The existing Noise exchange runs inside TLS and must return the
peer ID bound to the authenticated TLS public key. The two profiles advertise
different protocol names. Recheck the swarm builder, the dependency tree and
both directions of a real network on every Malachite or libp2p update.

Xian also adds the silence limit in io.rs. The Malachite network layer pings
each peer every 5 seconds but only logs a failed ping. A connection that
delivers nothing for 20 seconds therefore ends here with an error, and the
network layer dials the peer again. Compare the limit with the ping interval
on every Malachite update.
