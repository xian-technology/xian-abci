mod abci;
mod backend;
mod chain;
mod config;
mod consensus;
mod gossip;
mod host;
mod mempool;
mod recovery;
mod rpc;
mod signing_fence;
mod store;

use anyhow::{Context, Result};
use clap::{Parser, Subcommand};
use std::path::PathBuf;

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
    /// Validate genesis and node identities without starting services.
    CheckConfig,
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
}

fn decode_hash(value: &str) -> Result<[u8; 32], hex::FromHexError> {
    let mut hash = [0; 32];
    hex::decode_to_slice(value, &mut hash)?;
    Ok(hash)
}

#[tokio::main]
async fn main() -> Result<()> {
    tracing_subscriber::fmt()
        .with_env_filter(tracing_subscriber::EnvFilter::from_default_env())
        .init();
    let args = Args::parse();
    if let Some(Command::Keygen { output, suite }) = args.command {
        println!("{}", config::generate_seed(&output, suite)?);
        return Ok(());
    }
    let settings = config::Settings::read(&args.config.context("--config is required")?)?;
    match args.command {
        None => host::run(settings).await,
        Some(Command::CheckConfig) => {
            let genesis = config::Genesis::read(&settings.genesis_path)?;
            let suite = genesis.validators.suite();
            let keys = settings.keys(suite)?;
            println!(
                "{}",
                serde_json::json!({
                    "chain_id": genesis.chain_id,
                    "genesis_domain": hex::encode(genesis.domain),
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
        Some(Command::Keygen { .. }) => unreachable!(),
    }
}
