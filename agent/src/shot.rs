//! GET /screenshot: capture of the virtual screen (or one window's rectangle) as a PNG.

use std::collections::HashMap;

use desktop_kit::capture::{self, Rect};
use desktop_kit::{image, window};

use crate::api::{bad, ApiErr, Reply, Res};

fn number(q: &HashMap<String, String>, key: &str) -> Res<Option<i64>> {
    q.get(key)
        .map(|v| {
            v.parse::<i64>()
                .map_err(|_| bad(format!("{key} must be an integer")))
        })
        .transpose()
}

/// The part of `r` that lies on the virtual screen.
fn clamp(r: Rect, v: Rect) -> Option<Rect> {
    let (x0, y0) = (r.x.max(v.x), r.y.max(v.y));
    let x1 = (r.x + r.width as i32).min(v.x + v.width as i32);
    let y1 = (r.y + r.height as i32).min(v.y + v.height as i32);
    (x1 > x0 && y1 > y0).then(|| Rect {
        x: x0,
        y: y0,
        width: (x1 - x0) as u32,
        height: (y1 - y0) as u32,
    })
}

pub fn screenshot(q: &HashMap<String, String>) -> Res<Reply> {
    let screen = capture::virtual_screen();
    let region = match number(q, "hwnd")? {
        None => screen,
        Some(id) => window::info(id)
            .ok()
            .and_then(|w| {
                let whole = Rect {
                    x: w.x,
                    y: w.y,
                    width: w.width.max(0) as u32,
                    height: w.height.max(0) as u32,
                };
                clamp(whole, screen)
            })
            .ok_or_else(|| ApiErr::msg(409, "the window is not on the screen (minimized?)"))?,
    };
    let mut frame = capture::grab(region)?;
    if let Some(max) = number(q, "max_width")?.filter(|&m| m > 0 && (m as u64) < frame.width as u64)
    {
        frame = image::downscale_box(&frame, max as u32);
    }
    let headers = vec![
        ("X-Origin-X", region.x.to_string()),
        ("X-Origin-Y", region.y.to_string()),
        (
            "X-Scale",
            format!("{:.6}", frame.width as f64 / region.width as f64),
        ),
    ];
    Ok(Reply::Png {
        data: image::encode_png(&frame)?,
        headers,
    })
}
