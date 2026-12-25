//! 仮想バッファへ三角形を描く（#593 で `compat/aviutl/raster.py` の `draw_triangle` から移した）
//!
//! AviUtl2 本体の 図形ワイプ(シーンチェンジ) は 1 コマに 600 を越える四角形を仮想バッファへ
//! 描く numpy の版は三角形ごとに囲む矩形の配列を 20 本ほど作っては捨てるので、小さな三角形の
//! 数だけ手間が積もり、1 コマに 50ms かかった ここでは画素ごとに 1 度だけ通す
//!
//! 決まりは Python の版と同じ（画素の真ん中で中を決め、辺の上は上と左の辺だけを含める・
//! 絵は最近傍で読み端の外は端の色・重ね方は「通常」） 形の計算は f64、重ねる計算は f32 で
//! numpy の版と同じ順に掛けるので、同じ値になる 重ね方が「通常」でない物は Python の版が描く

use pyo3::buffer::PyBuffer;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

use crate::buffers::{readable, separate, writable};

/// 辺の上にちょうど乗っているとみなす幅（Python の版の `_ON_EDGE`）
const ON_EDGE: f64 = 1e-9;

/// 三角形の頂点ごとの色の付け方
pub enum Paint<'a> {
    /// 絵を貼る `texture` は（高さ, 幅, 4）の並び `uvs` は頂点ごとの 0〜1 の位置
    Texture {
        texture: &'a [u8],
        width: usize,
        height: usize,
        uvs: [[f64; 2]; 3],
    },
    /// 頂点の色で塗る 0〜1 の乗算済みアルファ
    Colors([[f64; 4]; 3]),
}

fn edge(start: [f64; 2], end: [f64; 2], x: f64, y: f64) -> f64 {
    let value = (end[0] - start[0]) * (y - start[1]) - (end[1] - start[1]) * (x - start[0]);
    if value.abs() < ON_EDGE { 0.0 } else { value }
}

fn top_left(start: [f64; 2], end: [f64; 2]) -> bool {
    let (dx, dy) = (end[0] - start[0], end[1] - start[1]);
    (dy == 0.0 && dx > 0.0) || dy < 0.0
}

/// 0〜255 の画素 `target` へ、ストレートの色 `color` を不透明度 `coverage` で「通常」で重ねる
fn over(target: &mut [u8], color: [u8; 4], coverage: f32) {
    let below = [
        f32::from(target[0]) / 255.0,
        f32::from(target[1]) / 255.0,
        f32::from(target[2]) / 255.0,
        f32::from(target[3]) / 255.0,
    ];
    let above = [
        f32::from(color[0]) / 255.0,
        f32::from(color[1]) / 255.0,
        f32::from(color[2]) / 255.0,
        f32::from(color[3]) / 255.0,
    ];
    let a_top = above[3] * coverage;
    let a_bottom = below[3];
    let rest = a_bottom * (1.0 - a_top);
    let total = a_top + rest;
    for channel in 0..3 {
        let value = if total > 0.0 {
            (above[channel] * a_top + below[channel] * rest) / total
        } else {
            0.0
        };
        target[channel] = to_byte(value);
    }
    target[3] = to_byte(total);
}

fn to_byte(value: f32) -> u8 {
    // numpy の rint と同じく、ちょうど半分は偶数へ寄せる
    (value * 255.0).round_ties_even().clamp(0.0, 255.0) as u8
}

/// 三角形を 1 つ描く `points` は仮想バッファの座標（真ん中が原点、下が正）
pub fn triangle(
    buffer: &mut [u8],
    width: usize,
    height: usize,
    points: [[f64; 2]; 3],
    paint: &Paint<'_>,
    alpha: f64,
) {
    let shift = [width as f64 / 2.0, height as f64 / 2.0];
    let mut pts = points.map(|p| [p[0] + shift[0], p[1] + shift[1]]);
    let xs = pts.map(|p| p[0]);
    let ys = pts.map(|p| p[1]);
    let low = |values: [f64; 3]| values.iter().copied().fold(f64::INFINITY, f64::min);
    let high = |values: [f64; 3]| values.iter().copied().fold(f64::NEG_INFINITY, f64::max);
    let x_min = (low(xs).floor().max(0.0)) as usize;
    let x_max = high(xs).ceil().min(width as f64);
    let y_min = (low(ys).floor().max(0.0)) as usize;
    let y_max = high(ys).ceil().min(height as f64);
    if x_max <= x_min as f64 || y_max <= y_min as f64 {
        return;
    }
    let (x_max, y_max) = (x_max as usize, y_max as usize);

    let [[ax, ay], [bx, by], [cx, cy]] = pts;
    let mut area = (bx - ax) * (cy - ay) - (by - ay) * (cx - ax);
    if area.abs() < 1e-12 {
        return;
    }
    let mut order = [0, 1, 2];
    if area < 0.0 {
        // 向きをそろえる（下が正の座標で時計回り） 上と左の辺の決まりは向きが要る
        order = [0, 2, 1];
        pts = [pts[0], pts[2], pts[1]];
        area = -area;
    }
    let edges: [([f64; 2], [f64; 2], bool); 3] = std::array::from_fn(|i| {
        let (start, end) = (pts[(i + 1) % 3], pts[(i + 2) % 3]);
        (start, end, top_left(start, end))
    });

    for row in y_min..y_max {
        let y = row as f64 + 0.5;
        for column in x_min..x_max {
            let x = column as f64 + 0.5;
            let mut weights = [0.0_f64; 3];
            let mut inside = true;
            for (i, (start, end, include)) in edges.iter().enumerate() {
                let value = edge(*start, *end, x, y);
                weights[i] = value / area;
                inside &= value > 0.0 || (value == 0.0 && *include);
            }
            if !inside {
                continue;
            }
            let (color, coverage) = match paint {
                Paint::Texture {
                    texture,
                    width: tw,
                    height: th,
                    uvs,
                } => {
                    let uv = order.map(|i| uvs[i]);
                    let u = weights[0] * uv[0][0] + weights[1] * uv[1][0] + weights[2] * uv[2][0];
                    let v = weights[0] * uv[0][1] + weights[1] * uv[1][1] + weights[2] * uv[2][1];
                    let tx = (u * *tw as f64).floor().clamp(0.0, (*tw - 1) as f64) as usize;
                    let ty = (v * *th as f64).floor().clamp(0.0, (*th - 1) as f64) as usize;
                    let at = (ty * tw + tx) * 4;
                    let texel = [
                        texture[at],
                        texture[at + 1],
                        texture[at + 2],
                        texture[at + 3],
                    ];
                    (texel, alpha as f32)
                }
                Paint::Colors(colors) => {
                    let rgba = order.map(|i| colors[i]);
                    let mixed: [f64; 4] = std::array::from_fn(|k| {
                        weights[0] * rgba[0][k] + weights[1] * rgba[1][k] + weights[2] * rgba[2][k]
                    });
                    let a = mixed[3].clamp(0.0, 1.0);
                    // Python の版は 0〜255 で切ってから uint8 へ（小数は切り捨て）
                    let channel = |k: usize| {
                        let straight = if a > 0.0 { mixed[k] / a } else { 0.0 };
                        (straight * 255.0).clamp(0.0, 255.0) as u8
                    };
                    (
                        [channel(0), channel(1), channel(2), 255],
                        (a * alpha) as f32,
                    )
                }
            };
            let at = (row * width + column) * 4;
            over(&mut buffer[at..at + 4], color, coverage);
        }
    }
}

/// 重ねる絵（高さ, 幅, 4）の並びと大きさ
#[derive(Clone, Copy)]
pub struct Picture<'a> {
    pub pixels: &'a [u8],
    pub width: usize,
    pub height: usize,
}

/// 絵を等倍で `(left, top)` から「通常」で重ねる（Python の版の `draw_image`）
/// 本体の リール回転(シーンチェンジ) が 1 コマに画面の大きさの絵を何枚も仮想バッファへ置く
pub fn image(
    buffer: &mut [u8],
    width: usize,
    height: usize,
    picture: &Picture<'_>,
    (left, top): (i64, i64),
    alpha: f32,
) {
    let Picture {
        pixels: picture,
        width: picture_width,
        height: picture_height,
    } = *picture;
    let x0 = left.max(0);
    let y0 = top.max(0);
    let x1 = (left + picture_width as i64).min(width as i64);
    let y1 = (top + picture_height as i64).min(height as i64);
    for row in y0..y1 {
        let source_row = (row - top) as usize;
        for column in x0..x1 {
            let source_column = (column - left) as usize;
            let from = (source_row * picture_width + source_column) * 4;
            let color = [
                picture[from],
                picture[from + 1],
                picture[from + 2],
                picture[from + 3],
            ];
            let at = (row as usize * width + column as usize) * 4;
            over(&mut buffer[at..at + 4], color, alpha);
        }
    }
}

/// [`image`] を Python から呼ぶ口
#[pyfunction]
fn raster_image(
    py: Python<'_>,
    buffer: PyBuffer<u8>,
    picture: PyBuffer<u8>,
    left: i64,
    top: i64,
    alpha: f64,
) -> PyResult<()> {
    let (height, width) = shape_rgba(&buffer, "buffer")?;
    let (picture_height, picture_width) = shape_rgba(&picture, "picture")?;
    let mut target = writable(&buffer, "buffer")?;
    let source = readable(&picture, "picture")?;
    separate(&source, &target)?;
    py.detach(move || {
        // SAFETY: どちらもこの関数の終わりまで生きている 重なりは separate で断った
        unsafe {
            let picture = Picture {
                pixels: source.slice(),
                width: picture_width,
                height: picture_height,
            };
            image(
                target.slice_mut(),
                width,
                height,
                &picture,
                (left, top),
                alpha as f32,
            );
        }
    });
    Ok(())
}

fn shape_rgba(buffer: &PyBuffer<u8>, name: &str) -> PyResult<(usize, usize)> {
    match buffer.shape() {
        [rows, columns, 4] => Ok((*rows, *columns)),
        other => Err(PyValueError::new_err(format!(
            "{name} は（高さ, 幅, 4）の配列にする: {other:?}"
        ))),
    }
}

/// [`triangle`] を Python から呼ぶ口 絵を貼るなら `texture` と `uvs`、塗るなら `colors`
#[pyfunction]
#[pyo3(signature = (buffer, points, alpha, texture=None, uvs=None, colors=None))]
fn raster_triangle(
    py: Python<'_>,
    buffer: PyBuffer<u8>,
    points: [[f64; 2]; 3],
    alpha: f64,
    texture: Option<PyBuffer<u8>>,
    uvs: Option<[[f64; 2]; 3]>,
    colors: Option<[[f64; 4]; 3]>,
) -> PyResult<()> {
    let (height, width) = shape_rgba(&buffer, "buffer")?;
    let mut target = writable(&buffer, "buffer")?;
    match (texture, uvs, colors) {
        (Some(texture), Some(uvs), None) => {
            let (th, tw) = shape_rgba(&texture, "texture")?;
            if th == 0 || tw == 0 {
                return Ok(());
            }
            let source = readable(&texture, "texture")?;
            separate(&source, &target)?;
            py.detach(move || {
                // SAFETY: どちらもこの関数の終わりまで生きている 重なりは separate で断った
                unsafe {
                    let paint = Paint::Texture {
                        texture: source.slice(),
                        width: tw,
                        height: th,
                        uvs,
                    };
                    triangle(target.slice_mut(), width, height, points, &paint, alpha);
                }
            });
            Ok(())
        }
        (None, None, Some(colors)) => {
            py.detach(move || {
                // SAFETY: buffer はこの関数の終わりまで生きている
                unsafe {
                    let paint = Paint::Colors(colors);
                    triangle(target.slice_mut(), width, height, points, &paint, alpha);
                }
            });
            Ok(())
        }
        _ => Err(PyValueError::new_err(
            "texture と uvs の組か colors のどちらか 1 つを渡す",
        )),
    }
}

pub fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_function(wrap_pyfunction!(raster_triangle, module)?)?;
    module.add_function(wrap_pyfunction!(raster_image, module)?)?;
    Ok(())
}
