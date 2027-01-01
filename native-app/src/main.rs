use anyhow::{Result, bail};
use std::path::Path;
use xian_vm_core::protocols::PROTOCOL_STOP_EXIT_CODE;

fn main() -> Result<()> {
    xian_vm_core::validator::enable_payment_worker();
    let result = run();
    // A height this build cannot run ends every command the same way, so
    // supervisors and operators can tell an upgrade stop from a failure.
    if let Some(stop) = result
        .as_ref()
        .err()
        .and_then(xian_replay::protocol::stop_of)
    {
        eprintln!("ERROR {stop}");
        std::process::exit(PROTOCOL_STOP_EXIT_CODE);
    }
    result
}

fn run() -> Result<()> {
    let args: Vec<_> = std::env::args_os().skip(1).collect();
    match args.as_slice() {
        [command] if command == "--private-payment-worker" => {
            xian_vm_core::validator::run_payment_worker()?;
            Ok(())
        }
        [command] if command == "--version" => {
            print!("{}", xian_replay::version());
            Ok(())
        }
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
             xian-replay [serve|check-home] HOME | xian-replay --inspect-malachite-lmdb PATH | \
             xian-replay --version"
        ),
    }
}
