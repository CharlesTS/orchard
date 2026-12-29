//! Slint's software renderer lacks native backdrop blur. Freeze only the
//! workspace underneath a modal. Never capture an account or editor view.
use crate::Orchard;
use image::{ImageBuffer, Rgba, imageops};
use slint::{ComponentHandle, Image, Rgba8Pixel, SharedPixelBuffer};
use std::rc::Rc;

pub fn bind(w: &Orchard, runtime: &tokio::runtime::Handle) {
    let window = w.as_weak();
    let runtime = runtime.clone();
    let sequence = Rc::new(std::cell::Cell::new(0_u64));
    w.on_frost(move || {
        let Some(w) = window.upgrade() else { return };
        if w.get_dialog() != 0 || w.get_busy() {
            return;
        }
        let size = w.window().size();
        let dark = w.get_dark();
        let generation = sequence.get().wrapping_add(1);
        sequence.set(generation);
        // Cap temporary buffers on multi-monitor and high-DPI desktops.
        if u64::from(size.width) * u64::from(size.height) > 4_500_000 {
            return;
        }
        let Ok(frame) = w.window().take_snapshot() else {
            return;
        };
        let scale = w.window().scale_factor();
        let top = (49.0 * scale).round() as u32;
        let job = runtime.spawn_blocking(move || {
            let (width, height) = (frame.width(), frame.height());
            let raster = ImageBuffer::<Rgba<u8>, _>::from_raw(width, height, frame.as_bytes())?;
            let body = imageops::crop_imm(&raster, 0, top, width, height.checked_sub(top)?);
            let step = (3.0 * scale).round().max(2.0) as u32;
            let small = imageops::thumbnail(&*body, width / step, (height - top) / step);
            let blur = imageops::fast_blur(&small, 1.35);
            Some(SharedPixelBuffer::<Rgba8Pixel>::clone_from_slice(
                blur.as_raw(),
                blur.width(),
                blur.height(),
            ))
        });
        let window = window.clone();
        let sequence = sequence.clone();
        let _ = slint::spawn_local(async move {
            if let Ok(Some(pixels)) = job.await
                && generation == sequence.get()
                && let Some(w) = window.upgrade()
                && w.window().size() == size
                && w.get_dark() == dark
                && !matches!(w.get_dialog(), 0 | 11)
                && !w.get_busy()
            {
                w.set_frosted(Image::from_rgba8(pixels));
            }
        });
    });
}
