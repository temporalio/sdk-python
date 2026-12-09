use std::{env, fs};

use anyhow::{Context, Result, ensure};
use wit_component::{ComponentEncoder, LibraryInfo};

fn main() -> Result<()> {
    let args = env::args_os().skip(1).collect::<Vec<_>>();
    ensure!(
        args.len() == 3,
        "usage: componentize ADAPTER.wasm WASPY.wasm OUTPUT.wasm"
    );
    let adapter = fs::read(&args[0]).context("read activation adapter")?;
    let waspy = fs::read(&args[1]).context("read Waspy core module")?;
    let component = ComponentEncoder::default()
        .module(&adapter)?
        .library(
            "waspy",
            &waspy,
            LibraryInfo {
                instantiate_after_shims: false,
                arguments: vec![],
            },
        )?
        .validate(true)
        .encode()?;
    fs::write(&args[2], component).context("write workflow component")
}
