fn main() -> Result<(), Box<dyn std::error::Error>> {
    release_version()?;
    println!("cargo:rerun-if-changed=../protos");
    let includes = ["../protos".into(), protoc_bin_vendored::include_path()?];
    prost_build::Config::new()
        // Keep receipt payloads as slices of the input when decoding a block.
        .bytes([".xian.malachite.v1.ExecTxResult.data"])
        .protoc_executable(protoc_bin_vendored::protoc_bin_path()?)
        .compile_protos(
            &["../protos/abci/malachite/v1/application.proto"],
            &includes,
        )?;
    Ok(())
}

/// Both programs carry the version of the xian-abci release they are built from.
fn release_version() -> Result<(), Box<dyn std::error::Error>> {
    println!("cargo:rerun-if-changed=../src/abci/__init__.py");
    let source = std::fs::read_to_string("../src/abci/__init__.py")?;
    let version = source
        .lines()
        .find_map(|line| line.strip_prefix("__version__ = \"")?.strip_suffix('"'))
        .ok_or("missing abci.__version__")?;
    println!("cargo:rustc-env=XIAN_ABCI_VERSION={version}");
    Ok(())
}
