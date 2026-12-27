mod abci;
mod backend;
mod chain;
mod compact;
mod config;
mod consensus;
mod gossip;
mod host;
mod mempool;
mod peer_tls;
mod peer_wait;
mod protocol;
mod recovery;
mod rpc;
mod signing_fence;
mod snapshot;
mod store;
mod sync_watch;
mod wal;

use anyhow::{Context, Result};
use clap::{Parser, Subcommand};
use std::path::PathBuf;
use tracing_subscriber::EnvFilter;

#[derive(Parser)]
#[command(version)]
struct Args {
    #[arg(long)]
    config: Option<PathBuf>,
    #[command(subcommand)]
    command: Option<Command>,
}

#[derive(Subcommand)]
enum Command {
    /// Generate private seed material and report its public identity.
    Keygen {
        #[arg(long)]
        output: PathBuf,
        /// Generate a validator seed for ed25519 or ml_dsa_65. Omit for networking.
        #[arg(long, value_parser = config::parse_suite)]
        suite: Option<consensus::SignatureSuite>,
    },
    /// Generate a dedicated ML-DSA-65 peer seed and report its SPKI pin.
    PeerKeygen {
        #[arg(long)]
        output: PathBuf,
    },
    /// Stage a new validator key and report its public identity for genesis.
    SignerKeygen {
        #[arg(long)]
        home: PathBuf,
        #[arg(long, value_parser = config::parse_suite)]
        suite: consensus::SignatureSuite,
    },
    /// Bind the staged key and signing journal to the agreed genesis and peer.
    SignerInit(consensus::SignerHome),
    /// Serve one validator over a private Unix socket.
    SignerServe(consensus::SignerHome),
    /// Validate genesis and node identities without starting services.
    CheckConfig,
    /// Check a stopped store without opening its signing material or writing files.
    InspectStore,
    /// Export committed public chain history from a stopped node.
    CheckpointExport {
        #[arg(long)]
        output: PathBuf,
    },
    /// Replay trusted public chain history into a new replica.
    CheckpointRestore {
        #[arg(long)]
        archive: PathBuf,
        #[arg(long)]
        height: u64,
        #[arg(long, value_parser = decode_hash)]
        block_hash: [u8; 32],
        #[arg(long, value_parser = decode_hash)]
        app_hash: [u8; 32],
        #[arg(long, value_parser = decode_hash)]
        sha256: [u8; 32],
    },
    /// Bundle stopped stores and the certified successor from an archival replica.
    SnapshotExport {
        #[arg(long)]
        output: PathBuf,
        #[arg(long)]
        app_home: PathBuf,
        #[arg(long, required_unless_present = "witness", conflicts_with = "witness")]
        witness_config: Option<PathBuf>,
        #[arg(long)]
        witness: Option<PathBuf>,
        #[arg(long, default_value = "xian-abci")]
        app_bin: PathBuf,
    },
    /// Export the signed successor for a snapshot on a different host.
    SnapshotWitness {
        #[arg(long)]
        snapshot_height: u64,
        #[arg(long)]
        output: PathBuf,
    },
    /// Verify and install a certified state snapshot into a stopped fresh replica.
    SnapshotRestore {
        #[arg(long)]
        archive: PathBuf,
        #[arg(long)]
        app_home: PathBuf,
        #[arg(long, default_value = "xian-abci")]
        app_bin: PathBuf,
        #[arg(long)]
        height: u64,
        #[arg(long, value_parser = decode_hash)]
        block_hash: [u8; 32],
        #[arg(long, value_parser = decode_hash)]
        app_hash: [u8; 32],
        #[arg(long, value_parser = decode_hash)]
        sha256: [u8; 32],
    },
    /// Remove expired receipt history from a stopped, non-signing replica.
    PruneHistory {
        #[arg(long)]
        retain_from: u64,
        /// Confirm a separate archival source retains the history being removed.
        #[arg(long)]
        archive_confirmed: bool,
        /// Validate the requested floor without modifying the stopped store.
        #[arg(long, conflicts_with = "archive_confirmed")]
        dry_run: bool,
    },
}

fn decode_hash(value: &str) -> Result<[u8; 32], hex::FromHexError> {
    let mut hash = [0; 32];
    hex::decode_to_slice(value, &mut hash)?;
    Ok(hash)
}

#[tokio::main]
async fn main() -> Result<()> {
    let filter = match std::env::var_os("RUST_LOG") {
        Some(_) => EnvFilter::from_default_env(),
        // The warnings of this node are for its operator, those of the engine are not.
        None => EnvFilter::new("error,xian_malachite=warn"),
    };
    tracing_subscriber::fmt().with_env_filter(filter).init();
    let result = run(Args::parse()).await;
    // The application cannot run the next height: exit like it does, so a
    // supervisor sees the upgrade stop whichever process ends first.
    if let Some(stop) = result.as_ref().err().and_then(protocol::stop_of) {
        tracing::error!("{stop}; install a release that supports the scheduled protocol");
        std::process::exit(protocol::PROTOCOL_STOP_EXIT_CODE);
    }
    result
}

async fn run(args: Args) -> Result<()> {
    match &args.command {
        Some(Command::Keygen { output, suite }) => {
            println!("{}", config::generate_seed(output, *suite)?);
            return Ok(());
        }
        Some(Command::PeerKeygen { output }) => {
            config::generate_seed(output, None)?;
            let seed = config::read_seed(output)?;
            let pin = libp2p_noise::xian::Identity::from_seed(&seed)?.pin();
            println!(
                "{}",
                serde_json::json!({"key_file":output,"peer_tls_pin":hex::encode(pin)})
            );
            return Ok(());
        }
        Some(Command::SignerInit(home)) => {
            println!("{}", consensus::signer_init(home)?);
            return Ok(());
        }
        Some(Command::SignerKeygen { home, suite }) => {
            println!("{}", consensus::signer_keygen(home, *suite)?);
            return Ok(());
        }
        Some(Command::SignerServe(home)) => return consensus::signer_serve(home).await,
        _ => {}
    }
    let settings = config::Settings::read(&args.config.context("--config is required")?)?;
    match args.command {
        None => host::run(settings).await,
        Some(Command::InspectStore) => {
            println!("{}", store::inspect_store(&settings)?);
            Ok(())
        }
        Some(Command::CheckConfig) => {
            let genesis = config::Genesis::read(&settings.genesis_path)?;
            let suite = genesis.validators.suite();
            let keys = settings.keys(suite)?;
            println!(
                "{}",
                serde_json::json!({
                    "chain_id": genesis.chain_id,
                    "genesis_domain": hex::encode(genesis.domain),
                    "peer_tls_pin": settings.transport(&keys, &genesis)?.pin,
                    "peer_id": keys.network.public().to_peer_id().to_string(),
                    "validator_address": keys.validator_address().map(|address| address.to_string()),
                    "validator_suite": suite.genesis_name(),
                })
            );
            Ok(())
        }
        Some(Command::CheckpointExport { output }) => {
            println!("{}", recovery::export(&settings, &output)?);
            Ok(())
        }
        Some(Command::CheckpointRestore {
            archive,
            height,
            block_hash,
            app_hash,
            sha256,
        }) => {
            let trust = recovery::Trust {
                height,
                block_hash,
                app_hash,
                sha256,
            };
            println!("{}", recovery::restore(&settings, &archive, trust).await?);
            Ok(())
        }
        Some(Command::SnapshotExport {
            output,
            app_home,
            witness_config,
            witness,
            app_bin,
        }) => {
            let witness_config = witness_config
                .as_deref()
                .map(config::Settings::read)
                .transpose()?;
            println!(
                "{}",
                snapshot::export(
                    &settings,
                    &app_home,
                    witness.as_deref(),
                    witness_config.as_ref(),
                    &app_bin,
                    &output
                )
                .await?
            );
            Ok(())
        }
        Some(Command::SnapshotWitness {
            snapshot_height,
            output,
        }) => snapshot::Witness::from_store(&settings, snapshot_height)?.write(&output),
        Some(Command::SnapshotRestore {
            archive,
            app_home,
            app_bin,
            height,
            block_hash,
            app_hash,
            sha256,
        }) => {
            let trust = recovery::Trust {
                height,
                block_hash,
                app_hash,
                sha256,
            };
            println!(
                "{}",
                snapshot::restore(&settings, &app_home, &app_bin, &archive, trust).await?
            );
            Ok(())
        }
        Some(Command::PruneHistory {
            retain_from,
            archive_confirmed,
            dry_run,
        }) => {
            anyhow::ensure!(
                archive_confirmed || dry_run,
                "verify the separate archive before pruning and pass --archive-confirmed"
            );
            println!(
                "{}",
                store::prune_history(&settings, retain_from, dry_run).await?
            );
            Ok(())
        }
        Some(
            Command::PeerKeygen { .. }
            | Command::Keygen { .. }
            | Command::SignerKeygen { .. }
            | Command::SignerInit(_)
            | Command::SignerServe(_),
        ) => {
            unreachable!()
        }
    }
}
