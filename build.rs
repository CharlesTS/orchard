use std::{env, error::Error, fs::File, path::Path};

fn icons(out: &Path) -> Result<(), Box<dyn Error>> {
    println!("cargo:rerun-if-changed=ui/orchard.png");
    let src = image::open("ui/orchard.png")?;
    let mut icon = ico::IconDir::new(ico::ResourceType::Icon);
    for size in [16, 24, 32, 48, 64, 128, 256] {
        let pixels = src
            .resize_exact(size, size, image::imageops::FilterType::Lanczos3)
            .to_rgba8();
        if size == 128 {
            pixels.save(out.join("orchard-window.png"))?;
        }
        let img = ico::IconImage::from_rgba_data(size, size, pixels.into_raw());
        icon.add_entry(ico::IconDirEntry::encode(&img)?);
    }
    if env::var("CARGO_CFG_TARGET_OS")? == "windows" {
        let path = out.join("orchard.ico");
        icon.write(File::create(&path)?)?;
        winresource::WindowsResource::new()
            .set_icon(path.to_str().ok_or("invalid output path")?)
            .set("ProductName", "Orchard")
            .set("FileDescription", "Orchard")
            .set("OriginalFilename", "Orchard.exe")
            .set("FileVersion", env!("CARGO_PKG_VERSION"))
            .set("ProductVersion", env!("CARGO_PKG_VERSION"))
            .compile()?;
    }
    Ok(())
}

fn main() -> Result<(), Box<dyn Error>> {
    let out = std::path::PathBuf::from(env::var("OUT_DIR")?);
    icons(&out)?;
    let config = slint_build::CompilerConfiguration::new()
        .with_include_paths(vec![out])
        .with_debug_info(env::var("PROFILE").as_deref() == Ok("debug"))
        .with_style("fluent".into());
    slint_build::compile_with_config("ui/app.slint", config)?;
    Ok(())
}
