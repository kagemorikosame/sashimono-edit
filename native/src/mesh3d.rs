//! カメラ制御（#592）で撮る立体の形を作る 立方体・球体・簡易変形の面・ランダム小物配置・モデルファイル
//!
//! どれも頂点を 1 つずつ並べた三角形の列（索引を使わない）にして、呼ぶ側が用意した配列へ書く
//! 1 つの頂点は [`STRIDE`] 個の f32 で、位置 xyz・面の向き xyz・絵の位置 uv・色 rgba の順
//! 空間は `engine/camera3d.py` と同じ Y が下向き・Z が奥 uv は絵の左上が 0 で、v は下へ増える
//!
//! 決まりは AviUtl2 に描かせて測った（`engine/shapes3d.py` の冒頭に書いた）
//! ここは形を作るだけで、描くのは GLSL（`engine/gpu/scene3d.py`）
//!
//! モデルファイル（OBJ）は利用者が置いたファイルを読む 壊れた行は飛ばし、頂点の番号が範囲の外を
//! 指す・三角形が多すぎる物は [`ObjError`] で断る panic は書かない（Python のプロセスごと落ちる）

use std::collections::{HashMap, HashSet};
use std::f64::consts::{PI, TAU};

use pyo3::buffer::PyBuffer;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;

use crate::buffers::writable;

/// 1 つの頂点の数の個数
pub const STRIDE: usize = 12;

/// モデルファイルの三角形の上限 1 つの頂点が 48 バイトなので、これで 1 億 4 千万バイトほど
/// 越える物は断る 黙って読むと、描くたびに数百 MB を GPU へ送り直してプレビューが止まる
pub const MAX_TRIANGLES: usize = 1_000_000;

type Vec3 = [f64; 3];

fn sub(a: Vec3, b: Vec3) -> Vec3 {
    [a[0] - b[0], a[1] - b[1], a[2] - b[2]]
}

fn cross(a: Vec3, b: Vec3) -> Vec3 {
    [
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    ]
}

fn unit(v: Vec3) -> Vec3 {
    let length = (v[0] * v[0] + v[1] * v[1] + v[2] * v[2]).sqrt();
    if length < 1e-12 {
        // 潰れた三角形 向きが決まらないので正面（カメラの方）を向けておく
        [0.0, 0.0, -1.0]
    } else {
        [v[0] / length, v[1] / length, v[2] / length]
    }
}

/// 頂点を書き足す入れ物 呼ぶ側の配列の長さを越えて書かない
struct Writer<'a> {
    out: &'a mut [f32],
    at: usize,
}

impl Writer<'_> {
    fn vertex(&mut self, p: Vec3, n: Vec3, uv: [f64; 2], color: [f32; 4]) {
        let end = self.at + STRIDE;
        if end > self.out.len() {
            return;
        }
        let slot = &mut self.out[self.at..end];
        for (k, value) in p.iter().chain(n.iter()).chain(uv.iter()).enumerate() {
            slot[k] = *value as f32;
        }
        slot[8..12].copy_from_slice(&color);
        self.at = end;
    }

    /// 平らな三角形 面の向きは 3 点から求める
    ///
    /// 向きは立方体（[`cube`]）と同じ決まりで、Y 下向きの空間で画面に時計回りに並べた 3 点が
    /// カメラ（Z の負）の方を向く 逆にすると、既定の簡易変形と小物のひし形が裏を向き、
    /// 「裏面を描かない」で正面の絵が消える（#654 の CodeRabbit）
    fn flat(&mut self, points: [Vec3; 3], uvs: [[f64; 2]; 3], color: [f32; 4]) {
        let normal = unit(cross(sub(points[2], points[0]), sub(points[1], points[0])));
        for (p, uv) in points.iter().zip(uvs) {
            self.vertex(*p, normal, uv, color);
        }
    }
}

const WHITE: [f32; 4] = [1.0, 1.0, 1.0, 1.0];

/// 立方体の頂点の数
pub const CUBE_VERTICES: usize = 36;

/// 1 辺 `2 × size` の立方体 6 つの面のどれにも絵を 1 枚ずつ貼る
///
/// 面ごとの絵の向きは AviUtl2 に面を正面へ回して描かせた向き 正面・後ろ・左・右・下は絵の
/// まま、上（Y の負）の面だけが 180 度回っていた（X 軸回転 90 度で白い角が右下に来た）
pub fn cube(size: f64, out: &mut [f32]) {
    let s = size;
    let mut w = Writer { out, at: 0 };
    // 面ごとに 左上・右上・右下・左下 の空間の位置（その面を外から見たときの絵の向き）
    let faces: [[Vec3; 4]; 6] = [
        // 正面（Z の負 カメラの方）
        [[-s, -s, -s], [s, -s, -s], [s, s, -s], [-s, s, -s]],
        // 後ろ（Y 軸で 180 度回して正面へ来る向き）
        [[s, -s, s], [-s, -s, s], [-s, s, s], [s, s, s]],
        // 左（X の負）
        [[-s, -s, s], [-s, -s, -s], [-s, s, -s], [-s, s, s]],
        // 右（X の正）
        [[s, -s, -s], [s, -s, s], [s, s, s], [s, s, -s]],
        // 上（Y の負） 絵が 180 度回る
        [[s, -s, -s], [-s, -s, -s], [-s, -s, s], [s, -s, s]],
        // 下（Y の正）
        [[-s, s, -s], [s, s, -s], [s, s, s], [-s, s, s]],
    ];
    let uv = [[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]];
    for corners in faces {
        // 外向きの面の向きは、左上→左下と左上→右上の外積（Y 下向きの空間で外を向く）
        let normal = unit(cross(
            sub(corners[3], corners[0]),
            sub(corners[1], corners[0]),
        ));
        for index in [0, 1, 2, 0, 2, 3] {
            w.vertex(corners[index], normal, uv[index], WHITE);
        }
    }
}

/// 球の頂点の数（経度の分け目 × 緯度の分け目 × 6）
pub fn sphere_vertices(segments: usize, rings: usize) -> usize {
    segments * rings * 6
}

/// 半径 `radius` の球 絵を経度と緯度で巻く
///
/// AviUtl2 に描かせた向き 正面（Z の負）が絵の左右の端の継ぎ目で、右（X の正）へ回ると
/// 絵の 1/4、後ろが真ん中 上の極が絵の上の端
pub fn sphere(radius: f64, segments: usize, rings: usize, out: &mut [f32]) {
    let mut w = Writer { out, at: 0 };
    let point = |i: usize, j: usize| -> (Vec3, [f64; 2]) {
        let u = i as f64 / segments as f64;
        let v = j as f64 / rings as f64;
        let longitude = u * TAU;
        let latitude = v * PI;
        let normal = [
            latitude.sin() * longitude.sin(),
            -latitude.cos(),
            -latitude.sin() * longitude.cos(),
        ];
        (
            [normal[0] * radius, normal[1] * radius, normal[2] * radius],
            [u, v],
        )
    };
    for j in 0..rings {
        for i in 0..segments {
            let quad = [
                point(i, j),
                point(i + 1, j),
                point(i + 1, j + 1),
                point(i, j + 1),
            ];
            for index in [0, 1, 2, 0, 2, 3] {
                let (p, uv) = quad[index];
                w.vertex(p, unit(p), uv, WHITE);
            }
        }
    }
}

/// 簡易変形の面の頂点の数
pub fn patch_vertices(divisions: usize) -> usize {
    divisions * divisions * 6
}

/// 四隅（左上・右上・右下・左下 空間の位置）を結ぶ面 分割数ごとに双線形で割る
///
/// AviUtl2 の簡易変形は分割数 1 で三角形 2 枚の折れ目が見え、30 では折れ目が消えた
pub fn patch(corners: [Vec3; 4], divisions: usize, out: &mut [f32]) {
    let mut w = Writer { out, at: 0 };
    let at = |u: f64, v: f64| -> Vec3 {
        let mut p = [0.0; 3];
        for (k, slot) in p.iter_mut().enumerate() {
            let top = corners[0][k] * (1.0 - u) + corners[1][k] * u;
            let bottom = corners[3][k] * (1.0 - u) + corners[2][k] * u;
            *slot = top * (1.0 - v) + bottom * v;
        }
        p
    };
    let d = divisions as f64;
    for j in 0..divisions {
        for i in 0..divisions {
            let (u0, u1) = (i as f64 / d, (i + 1) as f64 / d);
            let (v0, v1) = (j as f64 / d, (j + 1) as f64 / d);
            let uvs = [[u0, v0], [u1, v0], [u1, v1], [u0, v1]];
            let points = uvs.map(|[u, v]| at(u, v));
            // 折れ目は右上と左下を結ぶ線（AviUtl2 の分割数 1 の絵と同じ向き）
            w.flat(
                [points[0], points[1], points[3]],
                [uvs[0], uvs[1], uvs[3]],
                WHITE,
            );
            w.flat(
                [points[1], points[2], points[3]],
                [uvs[1], uvs[2], uvs[3]],
                WHITE,
            );
        }
    }
}

/// ランダム小物配置の形
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Prop {
    Sphere,
    Triangle,
    Square,
    Star,
    Shard,
    Cube,
    Diamond,
}

impl Prop {
    pub fn from_index(index: u32) -> Option<Prop> {
        Some(match index {
            0 => Prop::Sphere,
            1 => Prop::Triangle,
            2 => Prop::Square,
            3 => Prop::Star,
            4 => Prop::Shard,
            5 => Prop::Cube,
            6 => Prop::Diamond,
            _ => return None,
        })
    }

    /// 1 つの小物の頂点の数
    pub fn vertices(self) -> usize {
        match self {
            Prop::Sphere => sphere_vertices(PROP_SEGMENTS, PROP_RINGS),
            Prop::Triangle | Prop::Shard => 3,
            Prop::Square => 6,
            Prop::Star => 30,
            Prop::Cube => CUBE_VERTICES,
            Prop::Diamond => 24,
        }
    }
}

/// 小物の球の細かさ 小さく撮る物なので粗くてよい 1000 個置いても頂点は 43 万
const PROP_SEGMENTS: usize = 12;
const PROP_RINGS: usize = 6;

/// 乱数（splitmix64） 同じ種からはいつも同じ並び（プレビューと書き出しで配置がそろう）
struct Random(u64);

impl Random {
    fn next(&mut self) -> f64 {
        self.0 = self.0.wrapping_add(0x9E37_79B9_7F4A_7C15);
        let mut z = self.0;
        z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
        z ^= z >> 31;
        (z >> 11) as f64 / (1u64 << 53) as f64
    }

    fn signed(&mut self) -> f64 {
        self.next() * 2.0 - 1.0
    }
}

/// 色相 `hue`（0..1）の鮮やかな色 ランダム色の小物に使う
fn hue_color(hue: f64) -> [f32; 4] {
    let h = (hue.fract() + 1.0).fract() * 6.0;
    let x = 1.0 - ((h % 2.0) - 1.0).abs();
    let (r, g, b) = match h as u32 {
        0 => (1.0, x, 0.0),
        1 => (x, 1.0, 0.0),
        2 => (0.0, 1.0, x),
        3 => (0.0, x, 1.0),
        4 => (x, 0.0, 1.0),
        _ => (1.0, 0.0, x),
    };
    // AviUtl2 のランダム色は白みのある明るい色だった（原色そのままより淡い）
    let pale = |c: f64| (0.25 + 0.75 * c) as f32;
    [pale(r), pale(g), pale(b), 1.0]
}

/// 軸 `axis`（単位）の周りに `angle` だけ回す 3x3（行）
fn turn(axis: Vec3, angle: f64) -> [Vec3; 3] {
    let (s, c) = angle.sin_cos();
    let t = 1.0 - c;
    let [x, y, z] = axis;
    [
        [t * x * x + c, t * x * y - s * z, t * x * z + s * y],
        [t * x * y + s * z, t * y * y + c, t * y * z - s * x],
        [t * x * z - s * y, t * y * z + s * x, t * z * z + c],
    ]
}

fn apply(m: &[Vec3; 3], v: Vec3) -> Vec3 {
    [
        m[0][0] * v[0] + m[0][1] * v[1] + m[0][2] * v[2],
        m[1][0] * v[0] + m[1][1] * v[1] + m[1][2] * v[2],
        m[2][0] * v[0] + m[2][1] * v[1] + m[2][2] * v[2],
    ]
}

/// ランダム小物配置の設定
pub struct Props {
    pub count: usize,
    pub range: f64,
    pub size: f64,
    /// 1 秒に回る角度（度）
    pub spin: f64,
    pub seconds: f64,
    pub shape: Prop,
    pub color: [f32; 4],
    pub random_color: bool,
    pub seed: u64,
}

/// 1 つの小物の形（中心が原点 大きさ 1）を `w` へ書く 位置と向きは `place` で写す
fn prop_shape(
    shape: Prop,
    random: &mut Random,
    color: [f32; 4],
    place: &dyn Fn(Vec3) -> Vec3,
    spin: &dyn Fn(Vec3) -> Vec3,
    w: &mut Writer<'_>,
) {
    let flat = |w: &mut Writer<'_>, points: &[Vec3]| {
        for triangle in points.as_chunks::<3>().0 {
            w.flat(
                [place(triangle[0]), place(triangle[1]), place(triangle[2])],
                [[0.0, 0.0]; 3],
                color,
            );
        }
    };
    match shape {
        Prop::Sphere => {
            for j in 0..PROP_RINGS {
                for i in 0..PROP_SEGMENTS {
                    let corner = |i: usize, j: usize| -> Vec3 {
                        let longitude = i as f64 / PROP_SEGMENTS as f64 * TAU;
                        let latitude = j as f64 / PROP_RINGS as f64 * PI;
                        [
                            latitude.sin() * longitude.sin(),
                            -latitude.cos(),
                            -latitude.sin() * longitude.cos(),
                        ]
                    };
                    let quad = [
                        corner(i, j),
                        corner(i + 1, j),
                        corner(i + 1, j + 1),
                        corner(i, j + 1),
                    ];
                    for index in [0, 1, 2, 0, 2, 3] {
                        let p = quad[index];
                        w.vertex(place(p), spin(p), [0.0, 0.0], color);
                    }
                }
            }
        }
        Prop::Triangle => {
            let r = 1.0;
            let corner = |k: f64| -> Vec3 {
                let a = -PI / 2.0 + k * TAU / 3.0;
                [r * a.cos(), r * a.sin(), 0.0]
            };
            flat(w, &[corner(0.0), corner(1.0), corner(2.0)]);
        }
        Prop::Square => {
            let (a, b, c, d) = (
                [-1.0, -1.0, 0.0],
                [1.0, -1.0, 0.0],
                [1.0, 1.0, 0.0],
                [-1.0, 1.0, 0.0],
            );
            flat(w, &[a, b, c, a, c, d]);
        }
        Prop::Star => {
            let mut points = Vec::with_capacity(30);
            for k in 0..10 {
                let radius = |k: usize| if k.is_multiple_of(2) { 1.0 } else { 0.4 };
                let angle = |k: usize| -PI / 2.0 + k as f64 * PI / 5.0;
                let a = angle(k);
                let b = angle(k + 1);
                points.push([0.0, 0.0, 0.0]);
                points.push([radius(k) * a.cos(), radius(k) * a.sin(), 0.0]);
                points.push([radius(k + 1) * b.cos(), radius(k + 1) * b.sin(), 0.0]);
            }
            flat(w, &points);
        }
        Prop::Shard => {
            // 破片 尖った三角形の形を 1 つずつ変える
            let mut corner = |base: f64| -> Vec3 {
                let a = base + random.signed() * 0.6;
                let r = 0.5 + random.next() * 0.8;
                [r * a.cos(), r * a.sin(), 0.0]
            };
            let points = [corner(0.0), corner(TAU / 3.0), corner(2.0 * TAU / 3.0)];
            flat(w, &points);
        }
        Prop::Cube => {
            let mut buffer = [0.0_f32; CUBE_VERTICES * STRIDE];
            cube(1.0, &mut buffer);
            for vertex in buffer.as_chunks::<STRIDE>().0 {
                let p = [
                    f64::from(vertex[0]),
                    f64::from(vertex[1]),
                    f64::from(vertex[2]),
                ];
                let n = [
                    f64::from(vertex[3]),
                    f64::from(vertex[4]),
                    f64::from(vertex[5]),
                ];
                w.vertex(place(p), spin(n), [0.0, 0.0], color);
            }
        }
        Prop::Diamond => {
            // ひし形 縦に長い 8 面の両錐（AviUtl2 では 2 段の明るさの菱形に見えた）
            let top = [0.0, -1.6, 0.0];
            let bottom = [0.0, 1.6, 0.0];
            let ring = [
                [-1.0, 0.0, 0.0],
                [0.0, 0.0, -0.35],
                [1.0, 0.0, 0.0],
                [0.0, 0.0, 0.35],
            ];
            let mut points = Vec::with_capacity(24);
            for k in 0..4 {
                let a = ring[k];
                let b = ring[(k + 1) % 4];
                points.extend_from_slice(&[top, b, a, bottom, a, b]);
            }
            flat(w, &points);
        }
    }
}

/// ランダム小物配置 `out` は `count × shape.vertices()` 個の頂点
///
/// 置き場は中心から各軸 ±`range` の立方体の中に一様（AviUtl2 で 範囲 400 の物が画面いっぱいに散った） 大きさは差し渡し `size` 回る向きは
/// 小物ごとに決め、`spin` 度/秒で回す 統計（数・大きさ・明るさ）を AviUtl2 の絵に合わせた
pub fn props(settings: &Props, out: &mut [f32]) {
    let mut random = Random(settings.seed ^ 0x5A5A_1234_ABCD_0001);
    let mut w = Writer { out, at: 0 };
    let half = settings.range;
    for _ in 0..settings.count {
        let centre = [
            random.signed() * half,
            random.signed() * half,
            random.signed() * half,
        ];
        // サイズは差し渡し（AviUtl2 で サイズ 100 の球が直径 100 画素だった） 大きさは揃え、
        // 遠近だけで大小が付く
        let scale = settings.size / 2.0;
        let axis = unit([random.signed(), random.signed(), random.signed()]);
        let start = random.next() * TAU;
        let speed = (0.5 + random.next()) * settings.spin.to_radians();
        let rotation = turn(axis, start + speed * settings.seconds);
        let color = if settings.random_color {
            hue_color(random.next())
        } else {
            settings.color
        };
        let place = |p: Vec3| -> Vec3 {
            let q = apply(&rotation, p);
            [
                centre[0] + q[0] * scale,
                centre[1] + q[1] * scale,
                centre[2] + q[2] * scale,
            ]
        };
        let spin = |n: Vec3| -> Vec3 { apply(&rotation, n) };
        prop_shape(settings.shape, &mut random, color, &place, &spin, &mut w);
    }
}

/// OBJ を読めなかった理由
#[derive(Debug, PartialEq, Eq)]
pub enum ObjError {
    TooMany(usize),
    Index(String),
}

impl std::fmt::Display for ObjError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            ObjError::TooMany(count) => {
                write!(f, "三角形が多すぎる（{count} 個 上限 {MAX_TRIANGLES}）")
            }
            ObjError::Index(text) => write!(f, "頂点の番号が範囲の外: {text}"),
        }
    }
}

/// 面の 1 つの角（位置・絵の位置・向きの番号 0 から 無ければ None）
type Corner = (usize, Option<usize>, Option<usize>);

/// OBJ を読んだ物 頂点は元の座標（倍率を掛ける前）
#[derive(Default)]
pub struct Obj {
    positions: Vec<Vec3>,
    uvs: Vec<[f64; 2]>,
    normals: Vec<Vec3>,
    /// 三角形ごとの 3 つの角と材質の番号（0 は材質無し 1.. は `materials` の順）
    triangles: Vec<([Corner; 3], usize)>,
    /// 使った材質の名前（最初に使った順）
    pub materials: Vec<String>,
    /// mtllib の名前
    pub libraries: Vec<String>,
}

impl Obj {
    pub fn triangle_count(&self) -> usize {
        self.triangles.len()
    }
}

/// 番号 1 つ（1 から 負は後ろから）を 0 からの番号へ 範囲の外は None
fn resolve(text: &str, count: usize) -> Option<usize> {
    let number: i64 = text.parse().ok()?;
    let index = if number > 0 {
        usize::try_from(number - 1).ok()?
    } else if number < 0 {
        let back = usize::try_from(-number).ok()?;
        count.checked_sub(back)?
    } else {
        return None;
    };
    (index < count).then_some(index)
}

fn numbers<const N: usize>(parts: &mut std::str::SplitWhitespace<'_>) -> Option<[f64; N]> {
    let mut values = [0.0; N];
    for slot in &mut values {
        let value: f64 = parts.next()?.parse().ok()?;
        if !value.is_finite() {
            return None;
        }
        *slot = value;
    }
    Some(values)
}

/// OBJ の文を読む 知らない行・数の読めない行は飛ばす
pub fn parse_obj(data: &[u8]) -> Result<Obj, ObjError> {
    let text = String::from_utf8_lossy(data);
    let mut obj = Obj::default();
    let mut names: HashMap<String, usize> = HashMap::new();
    // 同じ MTL を何度書かれても 1 度だけ持つ 持つと、三角形 1 つの OBJ に `mtllib m.mtl` を
    // 10 万行書くだけで、読むたびに同じ MTL を 10 万回開いて読む（#654 の CodeRabbit）
    let mut libraries: HashSet<String> = HashSet::new();
    let mut material = 0usize;
    for line in text.lines() {
        let line = line.split('#').next().unwrap_or("");
        let mut parts = line.split_whitespace();
        let Some(head) = parts.next() else { continue };
        match head {
            "v" => {
                if let Some(p) = numbers::<3>(&mut parts) {
                    obj.positions.push(p);
                }
            }
            "vt" => {
                if let Some(uv) = numbers::<2>(&mut parts) {
                    obj.uvs.push(uv);
                }
            }
            "vn" => {
                if let Some(n) = numbers::<3>(&mut parts) {
                    obj.normals.push(n);
                }
            }
            "f" => {
                let mut corners: Vec<Corner> = Vec::new();
                for token in parts {
                    // 角を読んで足す前に、この面から割れる三角形（角の数 - 2）を足して上限を超えないかを
                    // 見る 角を全部積んでから見ると、1 行に角を 5,000 万並べた OBJ（ファイルの大きさの
                    // 上限の内）で、断る前に角の入れ物が大きく膨らむ（#654 の CodeRabbit）
                    if corners.len() >= 2 && obj.triangles.len() + corners.len() - 1 > MAX_TRIANGLES
                    {
                        return Err(ObjError::TooMany(obj.triangles.len() + corners.len() - 1));
                    }
                    let mut fields = token.split('/');
                    let position = fields.next().unwrap_or("");
                    let Some(p) = resolve(position, obj.positions.len()) else {
                        return Err(ObjError::Index(token.to_string()));
                    };
                    let uv = match fields.next() {
                        Some(t) if !t.is_empty() => Some(
                            resolve(t, obj.uvs.len())
                                .ok_or_else(|| ObjError::Index(token.to_string()))?,
                        ),
                        _ => None,
                    };
                    let normal = match fields.next() {
                        Some(t) if !t.is_empty() => Some(
                            resolve(t, obj.normals.len())
                                .ok_or_else(|| ObjError::Index(token.to_string()))?,
                        ),
                        _ => None,
                    };
                    corners.push((p, uv, normal));
                }
                // 多角形は 1 つ目の角から扇に割る（凸な面を前提にする OBJ の書き出しの多くと同じ）
                for k in 1..corners.len().saturating_sub(1) {
                    if obj.triangles.len() >= MAX_TRIANGLES {
                        return Err(ObjError::TooMany(obj.triangles.len() + 1));
                    }
                    obj.triangles
                        .push(([corners[0], corners[k], corners[k + 1]], material));
                }
            }
            "usemtl" => {
                let name = parts.collect::<Vec<_>>().join(" ");
                let next = obj.materials.len() + 1;
                material = *names.entry(name.clone()).or_insert_with(|| {
                    obj.materials.push(name);
                    next
                });
            }
            "mtllib" => {
                let name = parts.collect::<Vec<_>>().join(" ");
                if !name.is_empty() && libraries.insert(name.clone()) {
                    obj.libraries.push(name);
                }
            }
            _ => {}
        }
    }
    Ok(obj)
}

/// 材質 1 つ（MTL の newmtl ごと）
#[derive(Debug, Clone, PartialEq)]
pub struct Material {
    pub name: String,
    pub color: [f32; 4],
    pub texture: Option<String>,
}

/// MTL の文を読む 使うのは拡散の色（Kd）・不透明度（d と Tr）・拡散の絵（map_Kd）だけ
pub fn parse_mtl(data: &[u8]) -> Vec<Material> {
    let text = String::from_utf8_lossy(data);
    let mut found: Vec<Material> = Vec::new();
    for line in text.lines() {
        let line = line.split('#').next().unwrap_or("").trim();
        let mut parts = line.split_whitespace();
        let Some(head) = parts.next() else { continue };
        if head == "newmtl" {
            found.push(Material {
                name: parts.collect::<Vec<_>>().join(" "),
                color: [1.0, 1.0, 1.0, 1.0],
                texture: None,
            });
            continue;
        }
        let Some(current) = found.last_mut() else {
            continue;
        };
        match head {
            "Kd" => {
                if let Some([r, g, b]) = numbers::<3>(&mut parts) {
                    current.color[0] = r.clamp(0.0, 1.0) as f32;
                    current.color[1] = g.clamp(0.0, 1.0) as f32;
                    current.color[2] = b.clamp(0.0, 1.0) as f32;
                }
            }
            "d" => {
                if let Some([d]) = numbers::<1>(&mut parts) {
                    current.color[3] = d.clamp(0.0, 1.0) as f32;
                }
            }
            "Tr" => {
                if let Some([t]) = numbers::<1>(&mut parts) {
                    current.color[3] = (1.0 - t).clamp(0.0, 1.0) as f32;
                }
            }
            "map_Kd" => {
                // 選択肢（-s 1 1 1 など）の後ろの最後の語がファイルの名前
                let words: Vec<&str> = parts.collect();
                if let Some(name) = words.last() {
                    current.texture = Some((*name).to_string());
                }
            }
            _ => {}
        }
    }
    found
}

/// 読んだ OBJ を頂点の列へ 材質の順に並べ、材質ごとの（始め, 数）を返す
///
/// `colors` は材質の番号ごとの色（0 は材質無し） `axes` は座標に掛ける倍率（Y を返し、
/// 座標系を調整するなら Z も返す） 向きの無い三角形は 3 点から向きを求める
pub fn obj_vertices(
    obj: &Obj,
    colors: &[[f32; 4]],
    axes: Vec3,
    out: &mut [f32],
) -> Vec<(usize, usize)> {
    let mut w = Writer { out, at: 0 };
    let mut ranges = Vec::with_capacity(colors.len());
    let map = |p: Vec3| [p[0] * axes[0], p[1] * axes[1], p[2] * axes[2]];
    // 倍率の符号だけを面の向きへ掛ける（大きさは揃えるので向きは長さ 1 のまま）
    let flip = |n: Vec3| {
        unit([
            n[0] * axes[0].signum(),
            n[1] * axes[1].signum(),
            n[2] * axes[2].signum(),
        ])
    };
    // 三角形は 1 度だけ材質ごとに分けてから書く 材質ごとに全部の三角形を見ると、usemtl と面を
    // 10 万ずつ交互に並べた OBJ（約 2 MB）で 100 億回の比べになる（#654 の CodeRabbit）
    let mut by_material: Vec<Vec<usize>> = vec![Vec::new(); colors.len()];
    for (index, (_, used)) in obj.triangles.iter().enumerate() {
        if let Some(list) = by_material.get_mut(*used) {
            list.push(index);
        }
    }
    for (color, indices) in colors.iter().zip(&by_material) {
        let start = w.at / STRIDE;
        for &index in indices {
            let (corners, _) = &obj.triangles[index];
            let original = corners.map(|(p, _, _)| obj.positions[p]);
            let points = original.map(map);
            // 向きの無い面は、写す前の OBJ の座標（反時計回りが表）で求めてから、`vn` と同じく
            // 符号だけを掛ける 写した後の 3 点で求めると、Y だけを返す読み方で `vn` のある面と
            // 表裏が逆になる（#654 の CodeRabbit）
            let face = flip(cross(
                sub(original[1], original[0]),
                sub(original[2], original[0]),
            ));
            for ((_, uv, normal), point) in corners.iter().zip(points) {
                let n = normal.map_or(face, |n| flip(obj.normals[n]));
                let uv = uv.map_or([0.0, 0.0], |t| obj.uvs[t]);
                w.vertex(point, n, uv, *color);
            }
        }
        ranges.push((start, w.at / STRIDE - start));
    }
    ranges
}

fn rows_of(buffer: &PyBuffer<f32>, vertices: usize, name: &str) -> PyResult<()> {
    if buffer.item_count() != vertices * STRIDE {
        return Err(PyValueError::new_err(format!(
            "{name} の長さが違う（頂点 {vertices} × {STRIDE} の f32 が要る）"
        )));
    }
    Ok(())
}

#[pyfunction]
fn mesh3d_cube(py: Python<'_>, size: f64, out: PyBuffer<f32>) -> PyResult<()> {
    rows_of(&out, CUBE_VERTICES, "out")?;
    let mut target = writable(&out, "out")?;
    // SAFETY: out はこの関数の終わりまで生きている PyBuffer で、target は writable が書ける
    // ことを確かめた唯一の切れ端（ほかにこの所を読み書きする切れ端は作らない）
    py.detach(move || cube(size, unsafe { target.slice_mut() }));
    Ok(())
}

#[pyfunction]
fn mesh3d_sphere(
    py: Python<'_>,
    radius: f64,
    segments: usize,
    rings: usize,
    out: PyBuffer<f32>,
) -> PyResult<()> {
    if segments < 3 || rings < 2 || segments > 1024 || rings > 1024 {
        return Err(PyValueError::new_err(
            "球の分け目は経度 3..1024・緯度 2..1024",
        ));
    }
    rows_of(&out, sphere_vertices(segments, rings), "out")?;
    let mut target = writable(&out, "out")?;
    // SAFETY: out はこの関数の終わりまで生きている PyBuffer で、target は writable が書ける
    // ことを確かめた唯一の切れ端（ほかにこの所を読み書きする切れ端は作らない）
    py.detach(move || sphere(radius, segments, rings, unsafe { target.slice_mut() }));
    Ok(())
}

#[pyfunction]
fn mesh3d_patch(
    py: Python<'_>,
    corners: [[f64; 3]; 4],
    divisions: usize,
    out: PyBuffer<f32>,
) -> PyResult<()> {
    if divisions == 0 || divisions > 256 {
        return Err(PyValueError::new_err("分割数は 1..256"));
    }
    rows_of(&out, patch_vertices(divisions), "out")?;
    let mut target = writable(&out, "out")?;
    // SAFETY: out はこの関数の終わりまで生きている PyBuffer で、target は writable が書ける
    // ことを確かめた唯一の切れ端（ほかにこの所を読み書きする切れ端は作らない）
    py.detach(move || patch(corners, divisions, unsafe { target.slice_mut() }));
    Ok(())
}

#[pyfunction]
fn mesh3d_prop_vertices(shape: u32) -> PyResult<usize> {
    Prop::from_index(shape)
        .map(Prop::vertices)
        .ok_or_else(|| PyValueError::new_err(format!("小物の形の番号が違う: {shape}")))
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
fn mesh3d_props(
    py: Python<'_>,
    count: usize,
    range: f64,
    size: f64,
    spin: f64,
    seconds: f64,
    shape: u32,
    color: [f32; 4],
    random_color: bool,
    seed: u64,
    out: PyBuffer<f32>,
) -> PyResult<()> {
    let shape = Prop::from_index(shape)
        .ok_or_else(|| PyValueError::new_err(format!("小物の形の番号が違う: {shape}")))?;
    let vertices = count
        .checked_mul(shape.vertices())
        .ok_or_else(|| PyValueError::new_err("小物が多すぎる"))?;
    rows_of(&out, vertices, "out")?;
    let mut target = writable(&out, "out")?;
    let settings = Props {
        count,
        range,
        size,
        spin,
        seconds,
        shape,
        color,
        random_color,
        seed,
    };
    // SAFETY: out はこの関数の終わりまで生きている PyBuffer で、target は writable が書ける
    // ことを確かめた唯一の切れ端（ほかにこの所を読み書きする切れ端は作らない）
    py.detach(move || props(&settings, unsafe { target.slice_mut() }));
    Ok(())
}

/// 読んだ OBJ を Python へ渡す入れ物 頂点を書くまで持つ
#[pyclass(frozen)]
struct ObjModel {
    obj: Obj,
}

#[pymethods]
impl ObjModel {
    /// 三角形の数
    #[getter]
    fn triangles(&self) -> usize {
        self.obj.triangle_count()
    }

    /// 使った材質の名前（最初に使った順 番号は 1 から）
    #[getter]
    fn materials(&self) -> Vec<String> {
        self.obj.materials.clone()
    }

    /// mtllib に書かれたファイルの名前
    #[getter]
    fn libraries(&self) -> Vec<String> {
        self.obj.libraries.clone()
    }

    /// 頂点を `out`（三角形 × 3 × STRIDE の f32）へ書き、材質ごとの（始め, 数）を返す
    fn fill(
        &self,
        py: Python<'_>,
        colors: Vec<[f32; 4]>,
        axes: [f64; 3],
        out: PyBuffer<f32>,
    ) -> PyResult<Vec<(usize, usize)>> {
        if colors.len() != self.obj.materials.len() + 1 {
            return Err(PyValueError::new_err(
                "色の数は材質の数 + 1（材質無しの分）",
            ));
        }
        rows_of(&out, self.obj.triangle_count() * 3, "out")?;
        let mut target = writable(&out, "out")?;
        let obj = &self.obj;
        // SAFETY: out はこの関数の終わりまで生きている PyBuffer で、target は writable が書ける
        // ことを確かめた唯一の切れ端（obj は自分の持ち物で out とは重ならない）
        Ok(py.detach(move || obj_vertices(obj, &colors, axes, unsafe { target.slice_mut() })))
    }
}

#[pyfunction]
fn mesh3d_parse_obj(py: Python<'_>, data: &[u8]) -> PyResult<ObjModel> {
    let data = data.to_vec();
    let obj = py
        .detach(move || parse_obj(&data))
        .map_err(|error| PyValueError::new_err(error.to_string()))?;
    Ok(ObjModel { obj })
}

/// MTL を読んで（名前, 色 rgba, 拡散の絵のファイル名）の並びを返す
#[pyfunction]
fn mesh3d_parse_mtl(data: &[u8]) -> Vec<(String, [f32; 4], Option<String>)> {
    parse_mtl(data)
        .into_iter()
        .map(|m| (m.name, m.color, m.texture))
        .collect()
}

pub fn register(module: &Bound<'_, PyModule>) -> PyResult<()> {
    module.add_class::<ObjModel>()?;
    module.add_function(wrap_pyfunction!(mesh3d_cube, module)?)?;
    module.add_function(wrap_pyfunction!(mesh3d_sphere, module)?)?;
    module.add_function(wrap_pyfunction!(mesh3d_patch, module)?)?;
    module.add_function(wrap_pyfunction!(mesh3d_prop_vertices, module)?)?;
    module.add_function(wrap_pyfunction!(mesh3d_props, module)?)?;
    module.add_function(wrap_pyfunction!(mesh3d_parse_obj, module)?)?;
    module.add_function(wrap_pyfunction!(mesh3d_parse_mtl, module)?)?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn faces_split_into_fans_and_negative_indices_count_back() {
        let obj = parse_obj(b"v 0 0 0\nv 1 0 0\nv 1 1 0\nv 0 1 0\nf -4 -3 -2 -1\n").unwrap();
        assert_eq!(obj.triangle_count(), 2);
    }

    #[test]
    fn an_index_outside_the_list_is_refused() {
        assert!(matches!(
            parse_obj(b"v 0 0 0\nf 1 2 3\n"),
            Err(ObjError::Index(_))
        ));
        assert!(matches!(
            parse_obj(b"v 0 0 0\nf 0 1 1\n"),
            Err(ObjError::Index(_))
        ));
    }

    #[test]
    fn broken_lines_are_skipped() {
        let obj = parse_obj(b"v 0 0\nv nan 0 0\nv 0 0 0\nvt x\nfoo bar\nf\n").unwrap();
        assert_eq!(obj.positions.len(), 1);
        assert_eq!(obj.triangle_count(), 0);
    }

    #[test]
    fn materials_keep_their_first_use_order() {
        let obj = parse_obj(
            b"mtllib a.mtl\nv 0 0 0\nv 1 0 0\nv 0 1 0\nusemtl b\nf 1 2 3\nusemtl a\nf 1 2 3\nusemtl b\nf 1 2 3\n",
        )
        .unwrap();
        assert_eq!(obj.materials, vec!["b", "a"]);
        assert_eq!(obj.libraries, vec!["a.mtl"]);
        let mut out = vec![0.0_f32; 9 * STRIDE];
        let ranges = obj_vertices(&obj, &[WHITE; 3], [1.0, 1.0, 1.0], &mut out);
        assert_eq!(ranges, vec![(0, 0), (0, 6), (6, 3)]);
    }

    #[test]
    fn a_face_past_the_triangle_limit_is_refused_before_all_its_corners_are_read() {
        // 上限を超える角の面は、残りの角を積む前に断る 壊れると、1 行に角を並べただけの OBJ で
        // 断る前に角の入れ物が膨らむ（後ろの読めない角まで読みに行って番号の誤りで断る）
        let mut text = String::from("v 0 0 0\nf ");
        text.push_str(&"1 ".repeat(MAX_TRIANGLES + 2));
        text.push_str("9\n");
        match parse_obj(text.as_bytes()) {
            Err(ObjError::TooMany(count)) => assert_eq!(count, MAX_TRIANGLES + 1),
            other => panic!(
                "上限で断っていない: {:?}",
                other.map(|obj| obj.triangle_count())
            ),
        }
    }

    #[test]
    fn each_material_range_holds_only_its_own_triangles() {
        // 材質ごとに分けて書いた範囲は、その材質の三角形だけを持つ 壊れると、OBJ の材質の色が
        // 別の面に付く
        let obj = parse_obj(
            b"v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\nusemtl a\nf 1 2 3\nusemtl b\nf 1 2 3\nusemtl a\nf 1 2 3\n",
        )
        .unwrap();
        let colors = [
            [0.0, 0.0, 0.0, 1.0],
            [1.0, 0.0, 0.0, 1.0],
            [0.0, 1.0, 0.0, 1.0],
        ];
        let mut out = vec![0.0_f32; 12 * STRIDE];
        let ranges = obj_vertices(&obj, &colors, [1.0, 1.0, 1.0], &mut out);
        assert_eq!(ranges, vec![(0, 3), (3, 6), (9, 3)]);
        for (material, (start, count)) in ranges.iter().enumerate() {
            for vertex in out[start * STRIDE..(start + count) * STRIDE].chunks_exact(STRIDE) {
                assert_eq!(vertex[STRIDE - 4..], colors[material]);
            }
        }
    }

    #[test]
    fn mtl_reads_colour_opacity_and_texture() {
        let found = parse_mtl(b"newmtl red\nKd 1 0 0\nd 0.5\nmap_Kd -s 1 1 1 tex.png\n");
        assert_eq!(found.len(), 1);
        assert_eq!(found[0].color, [1.0, 0.0, 0.0, 0.5]);
        assert_eq!(found[0].texture.as_deref(), Some("tex.png"));
    }

    #[test]
    fn cube_normals_point_outward() {
        let mut out = vec![0.0_f32; CUBE_VERTICES * STRIDE];
        cube(1.0, &mut out);
        for vertex in out.chunks_exact(STRIDE) {
            let dot = vertex[0] * vertex[3] + vertex[1] * vertex[4] + vertex[2] * vertex[5];
            assert!(dot > 0.0);
        }
    }

    #[test]
    fn the_same_library_is_kept_once() {
        // 同じ MTL を何度書いても 1 度だけ持つ 壊れると、行の数だけ同じ MTL を読む
        let obj = parse_obj(b"mtllib m.mtl\nmtllib m.mtl\nmtllib n.mtl\nmtllib m.mtl\n").unwrap();
        assert_eq!(obj.libraries, vec!["m.mtl", "n.mtl"]);
    }

    #[test]
    fn a_default_patch_faces_the_camera() {
        // 既定の簡易変形（Y 下向きの空間の左上・右上・右下・左下）はカメラ（Z の負）を向く
        // 壊れると、「裏面を描かない」で正面の絵が消える
        let corners = [
            [-100.0, -100.0, 0.0],
            [100.0, -100.0, 0.0],
            [100.0, 100.0, 0.0],
            [-100.0, 100.0, 0.0],
        ];
        let mut out = vec![0.0_f32; patch_vertices(2) * STRIDE];
        patch(corners, 2, &mut out);
        for vertex in out.chunks_exact(STRIDE) {
            assert!(vertex[5] < 0.0);
        }
    }

    #[test]
    fn diamond_props_point_outward() {
        // ひし形の小物の面は外を向く 壊れると、光の当たる側が内側になり、裏面を描かないと消える
        let settings = Props {
            count: 1,
            range: 0.0,
            size: 10.0,
            spin: 0.0,
            seconds: 0.0,
            shape: Prop::Diamond,
            color: WHITE,
            random_color: false,
            seed: 1,
        };
        let mut out = vec![0.0_f32; Prop::Diamond.vertices() * STRIDE];
        props(&settings, &mut out);
        let centre = out.chunks_exact(STRIDE).fold([0.0_f32; 3], |sum, v| {
            [sum[0] + v[0], sum[1] + v[1], sum[2] + v[2]]
        });
        let n = (out.len() / STRIDE) as f32;
        let centre = centre.map(|c| c / n);
        for vertex in out.chunks_exact(STRIDE) {
            let away = [
                vertex[0] - centre[0],
                vertex[1] - centre[1],
                vertex[2] - centre[2],
            ];
            let dot = away[0] * vertex[3] + away[1] * vertex[4] + away[2] * vertex[5];
            assert!(dot > 0.0);
        }
    }

    #[test]
    fn a_missing_normal_matches_the_written_one_after_flipping_y() {
        // 向きの無い面と、同じ向きの `vn` のある面は、Y を返して読んでも同じ向きになる
        // 壊れると、`vn` の有無で表裏が逆になる
        let written =
            parse_obj(b"v 0 0 0\nv 1 0 0\nv 0 1 0\nvn 0 0 1\nf 1//1 2//1 3//1\n").unwrap();
        let missing = parse_obj(b"v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n").unwrap();
        for axes in [[1.0, -1.0, 1.0], [1.0, -1.0, -1.0]] {
            let mut a = vec![0.0_f32; 3 * STRIDE];
            let mut b = vec![0.0_f32; 3 * STRIDE];
            obj_vertices(&written, &[WHITE], axes, &mut a);
            obj_vertices(&missing, &[WHITE], axes, &mut b);
            for (x, y) in a.chunks_exact(STRIDE).zip(b.chunks_exact(STRIDE)) {
                assert_eq!(x[3..6], y[3..6]);
            }
        }
    }

    #[test]
    fn props_fill_every_vertex_and_repeat_with_the_seed() {
        let settings = Props {
            count: 5,
            range: 100.0,
            size: 10.0,
            spin: 50.0,
            seconds: 1.0,
            shape: Prop::Star,
            color: WHITE,
            random_color: true,
            seed: 7,
        };
        let mut a = vec![f32::NAN; 5 * Prop::Star.vertices() * STRIDE];
        let mut b = a.clone();
        props(&settings, &mut a);
        props(&settings, &mut b);
        assert!(a.iter().all(|v| v.is_finite()));
        assert_eq!(a, b);
    }
}
