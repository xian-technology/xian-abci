fn main() -> Result<(), Box<dyn std::error::Error>> {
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
