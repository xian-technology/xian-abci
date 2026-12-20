use anyhow::{Result, bail};
use std::path::Path;

fn main() -> Result<()> {
    let args: Vec<_> = std::env::args_os().skip(1).collect();
    match args.as_slice() {
        [command, home] if command == "serve" => xian_replay::serve(Path::new(home)),
        [home] => xian_replay::run(Path::new(home)),
        [command, genesis, home] if command == "init" => {
            xian_replay::create(Path::new(genesis), Path::new(home))
        }
        _ => bail!("usage: xian-replay init GENESIS HOME | xian-replay [serve] HOME"),
    }
}
