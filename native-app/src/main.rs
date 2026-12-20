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
        [command, genesis, home] if command == "init-snapshot" => {
            xian_replay::prepare_snapshot(Path::new(genesis), Path::new(home))
        }
        [command, home] if command == "check-home" => xian_replay::check_home(Path::new(home)),
        [command, path] if command == "--inspect-malachite-lmdb" => {
            let report = xian_replay::inspection::inspect(Path::new(path))?;
            println!("{}", serde_json::to_string(&report)?);
            Ok(())
        }
        _ => bail!(
            "usage: xian-replay (init|init-snapshot) GENESIS HOME | \
             xian-replay [serve|check-home] HOME | xian-replay --inspect-malachite-lmdb PATH"
        ),
    }
}
