use anyhow::{Context, Result, ensure};
use std::path::PathBuf;

fn main() -> Result<()> {
    let mut args = std::env::args_os().skip(1);
    let home = PathBuf::from(args.next().context("usage: xian-replay SEED_HOME")?);
    ensure!(args.next().is_none(), "usage: xian-replay SEED_HOME");
    xian_replay::run(&home)
}
