mod abci;
mod backend;
mod chain;
mod config;
mod consensus;
mod gossip;
mod host;
mod mempool;
mod rpc;
mod store;

use anyhow::Result;
use clap::Parser;
use std::path::PathBuf;

#[derive(Parser)]
struct Args {
    #[arg(long)]
    config: PathBuf,
}

#[tokio::main]
async fn main() -> Result<()> {
    tracing_subscriber::fmt()
        .with_env_filter(tracing_subscriber::EnvFilter::from_default_env())
        .init();
    let args = Args::parse();
    host::run(config::Settings::read(&args.config)?).await
}
