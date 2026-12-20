// Use the same schema and prost settings as the consensus client.
mod node {
    include!("../malachite-node/build.rs");

    pub fn generate() -> Result<(), Box<dyn std::error::Error>> {
        main()
    }
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    node::generate()?;
    // ResponseInfo.version follows the owning package without importing it.
    println!("cargo:rerun-if-changed=../src/abci/__init__.py");
    let source = std::fs::read_to_string("../src/abci/__init__.py")?;
    let version = source
        .lines()
        .find_map(|line| line.strip_prefix("__version__ = \"")?.strip_suffix('"'))
        .ok_or("missing abci.__version__")?;
    println!("cargo:rustc-env=XIAN_ABCI_VERSION={version}");
    Ok(())
}
