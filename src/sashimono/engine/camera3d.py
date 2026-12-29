"""カメラ制御（#592）の数式だけの部分 GL を使わない

カメラ制御が受け持つクリップは、1 本ずつ効果を掛けた絵を 1 枚の板にし、変形（固定の配置）の
値で 3D の空間へ置いて、カメラから撮る ここではその「板をどこへ置くか」と「カメラから
どう写すか」を 4x4 の行列で求める 描くのは :mod:`sashimono.engine.gpu.scene3d`

空間の向きは AviUtl2 の描画パラメータに合わせる（:mod:`sashimono.engine.gpu.projection` と同じ）
原点は画面の中央、X は右、**Y は下**、Z は奥が正 クリップの設定（変形もカメラも）は Y が
上向きなので、ここへ入る所で符号を返す 空間の中まで上向きにすると、回転の向き
（``rotate`` の Z は画面で時計回り）を全部書き直すことになる

既定のカメラ（Z -1024 から原点を見る 視野角 0）は、変形の Z と同じ遠近（距離 1024）になる
AviUtl2 に描かせて、カメラ制御の有る無しで同じ板が画素まで同じ絵になることを確かめた
視野角は画面の高さに対する縦の角度（60 度で板が 0.30 倍 計算と一致した）
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from fractions import Fraction

import numpy as np

from sashimono.compat.aviutl import crt
from sashimono.core.model import AnimatedValue, Effect, ParamValue
from sashimono.core.timebase import FrameRate
from sashimono.effects.space import CAMERA_OPTION, DOLLY_ZOOM, ORBIT, SHAKE
from sashimono.engine.gpu.projection import CAMERA_DISTANCE, rotate

__all__ = [
    "FAR",
    "NEAR",
    "CameraView",
    "camera_view",
    "facing_turn",
    "flat_effects",
    "placed_points",
    "plane_option",
    "plane_pivot",
    "plane_pose",
    "untilted",
]

#: 写す奥行きの範囲（画素） カメラと目標の欄は ±10 万まで動くので、端から端でも収まる値
#: 近い側は、カメラのすぐ前の点で拡大率が発散しないための下限（projection の _NEAREST と同じ）
NEAR = 1.0
FAR = 1_000_000.0
#: AviUtl2 の近い側の限りは、画面までの距離（:attr:`CameraView.focal`）のこの割合 手前の物は
#: 描かない（#664 の r13 r14 視野角 0 で 51.15 は消え 51.25 は写り、60 度で 15.55 と 15.6、
#: 90 度で 8.9 と 9.0 どれも距離の 1/20 の前後） 遠い側は ±10 万の端から端の斜め（約 35 万）
#: でも写ったので、:data:`FAR` のままでよい
_AVIUTL_NEAR = 1.0 / 20.0
#: AviUtl2 と同じ効き方の近い側の限りの上限 止まる範囲の端から端の斜め（約 35 万）より先で、
#: :data:`FAR` より手前
_AVIUTL_FARTHEST_NEAR = FAR / 2.0

#: 目標サイズ固定視野角で狭められる下限（度） 0 にすると距離が無限になる
_NARROWEST = 0.1

#: 空間の上の向き Y は下向きが正
_UP = (0.0, -1.0, 0.0)

#: AviUtl2 の手ぶれの乱数の細かさ -1000..1000 の整数を選び、振幅と角度の 1/1000 を掛けた
#: （#671 角度 100 の傾きが 0.1 度の刻みにそろった）
_SHAKE_STEPS = 1000
#: AviUtl2 の手ぶれの点での速さ 前後の差を混ぜた値のこの数倍（#671）
_SHAKE_PACE = 1.5
#: AviUtl2 と同じ効き方で、これより短い向きは長さ 0 と見る 2 乗が倍精度の下限を割る長さ
#: （1e-160 ほど）は長さが 0 か粗い値になり、それで割ると向きが崩れるか 0 で割って落ちる
#: 単精度へ丸めた位置の差は 0 でなければ 1e-45 より長いので、描けるコマの向きは変わらない
_VANISHING = 1e-60
#: 回した上がカメラの前とこれより近い（右の長さと前の長さの比）時は、右を前と直角に直す
#: 平行でも丸めの誤差で右が 1e-16 ほど残り、AviUtl2 はその残りの向きに描いた（#671 の r17） 残りは
#: 前と直角とは限らず、そのまま使うと絵が歪む（PR #673 の CodeRabbit の指摘 0.36 ずれた）
#: これより離れていれば、前から外れる大きさは 1e-16 をこの値で割った 1e-10 ほどに収まる
_LEANING = 1e-6

#: 変形（固定の配置）のエフェクトの種類
_TRANSFORM = "transform"

#: 反転の効果の種類（固定の欄の 1 つ）
_FLIP = "flip"


def _number(params: Mapping[str, ParamValue], name: str, frame: int, default: float) -> float:
    value = params.get(name)
    if isinstance(value, AnimatedValue):
        result = value.at(frame)
    elif isinstance(value, bool) or not isinstance(value, int | float):
        return default
    else:
        result = float(value)
    return result if math.isfinite(result) else default


@dataclass(frozen=True, slots=True)
class CameraView:
    """1 コマのカメラ 位置と目標は Y 下向きの空間（画素）"""

    eye: tuple[float, float, float]
    target: tuple[float, float, float]
    roll: float
    fov: float
    width: float
    height: float
    #: 真上・真下の扱い（カメラ制御の効き方の欄） ``aviutl2`` は AviUtl2 から読んだ物（.aup2 と
    #: AviUtl2 の .object .exo）だけ AviUtl1 の .exo は測っていないので ``native`` と同じに描く
    #: 真上か真下をちょうど向いたコマは何も写さず、少しでも外れていれば上を選び直さない（#664）
    manner: str = "native"
    #: 画面の上にする空間の向き AviUtl2 と同じ効き方の目標中心回転だけが変える（カメラと一緒に
    #: 回す） 後ろの手ぶれで目標がずれた時に、回した上を元に傾きが決まる（#671）
    up: tuple[float, float, float] = _UP

    @property
    def blind(self) -> bool:
        """何も写さないコマか AviUtl2 と同じ効き方で、真上か真下をちょうど向いた時だけ

        AviUtl2 v2.1.6a は、カメラから目標への向きの横の成分（X と Z）がどちらもちょうど 0 だと
        受け持つ物を何も描かなかった（#664 の見本 c04 c05 c10 c12 t08 t09 d01 d04 f03 傾きと
        視野角を変えても同じ） 0.01 でもずれていれば描き（t01 t05 t12 と、Y 1000000 に X 0.01 の
        g02）、カメラと目標がちょうど重なれば奥を向いて描いた（c00 c01 f01 f05） 立体も描かず
        （h05）、受け持つ範囲の外の物はいつもどおり描いた（h01）
        手ぶれは振幅があると目標が横へずれるので描き、角度だけなら描かない（k01 k02）
        目標中心回転で上も一緒に回った時は、回した上と同じ向きかで見る 既定のカメラを垂直に
        90 度回して真上へ来ても、AviUtl2 は描いた（#671 の v90）
        """
        if self.manner != "aviutl2":
            return False
        dx, dy, dz = (float(value) for value in self._aim())
        aim = (dx, dy, dz)
        return any(aim) and _length(_cross(aim, self.up)) < _VANISHING

    def _aim(self) -> np.ndarray:
        """カメラから目標への向き（長さはそのまま）

        AviUtl2 と同じ効き方は、位置を単精度へ丸めてから引く 回転 の端数（1e-14 ほど）は、
        0 の周りでは残って向きを決めるのに、10 から 110 の 回転 で 10 に重ねた目標はちょうど
        重なったときと同じ奥を写した（#664 の r10 sx_10_110 など 7 本） 単精度の 10 の刻みは
        1e-6 ほどで、端数は丸めで消える
        """
        exact = np.asarray(self.target, dtype=np.float64) - np.asarray(self.eye, dtype=np.float64)
        if self.manner != "aviutl2":
            return exact
        bounds = float(np.finfo(np.float32).max)
        if any(abs(value) > bounds for value in (*self.eye, *self.target)):
            # 単精度に入らない位置（.exo の 40 桁の値）は無限になり、向きと画素の座標が数でなく
            # なる そのときは倍精度のまま引く 上限へ寄せると位置と目標が重なり、向きを失う
            # （PR #670 の CodeRabbit の指摘 AviUtl2 の位置は ±100000 で止まるので届かない）
            return exact
        eye = np.asarray(self.eye, dtype=np.float32).astype(np.float64)
        target = np.asarray(self.target, dtype=np.float32).astype(np.float64)
        return target - eye

    @property
    def near(self) -> float:
        """これより手前は写さない距離（画素） AviUtl2 と同じ効き方だけ画面までの距離で決まる"""
        if self.manner == "aviutl2":
            # 丸めの分だけ手前へ寄せる 視野角 90 は tan の端数で限りが 9 の 2e-15 先になり、
            # AviUtl2 が写したちょうど 9 の物を消す
            near = max(NEAR, self.focal * _AVIUTL_NEAR * (1.0 - 1e-9))
            # 視野角がとても狭いと遠い側の限りを越え、奥行きの区間が裏返る（PR #670 の CodeRabbit
            # の指摘） AviUtl2 の位置は ±100000 で止まるので、カメラから届く物は遠くても約 35 万
            # 限りをそれより先へ置けば、届く物はどれも写らず、AviUtl2 で写る物も変わらない
            return min(near, _AVIUTL_FARTHEST_NEAR)
        return NEAR

    def shot_depth(self, ahead: float) -> float:
        """撮り終えた絵を戻す板の奥行き ``ahead`` は撮った物の中心の奥行き

        カメラの後ろや近すぎる所は画面の面の距離に置く（写り方は同じ 前後だけが変わる）
        近い側の限り（AviUtl2 と同じ効き方は画面までの距離の 1/20）より手前に置くと切れる
        視野角がとても狭いと画面の面が遠い側の限りを越え、絵が丸ごと消えるので、その時は
        近い側と遠い側の間に置く（PR #670 の CodeRabbit の指摘）
        """
        near = self.near
        if ahead > near:
            return ahead
        focal = self.focal
        if focal < FAR:
            return focal
        return (near + FAR) / 2.0

    @property
    def focal(self) -> float:
        """画面までの距離（画素） 視野角 0 は既定の 1024"""
        if self.fov <= 0.0:
            return CAMERA_DISTANCE
        half = math.radians(min(self.fov, 179.0)) / 2.0
        return self.height / 2.0 / math.tan(half)

    def basis(self) -> np.ndarray:
        """カメラの右・下・前の 3 本（行） 真上や真下を見ても崩れないように上を選び直す"""
        forward = self._aim()
        length = float(np.linalg.norm(forward))
        # AviUtl2 と同じ効き方は、ちょうど重なった時だけ奥を向く 回転 の端数（1e-14 ほど）だけ
        # ずれた所でも、ずれた向きを見た（#664 の r10 X を 0 から 100 へ 0 度 回転 は +X の面）
        coincide = length == 0.0 if self.manner == "aviutl2" else length < 1e-9
        forward = np.array([0.0, 0.0, 1.0]) if coincide else forward / length
        # 画面の上は Y が負の向き 真上・真下を見るときは奥を上の代わりにする
        up = np.array(self.up)
        right = np.cross(forward, up)
        # AviUtl2 と同じ効き方は、横へ少しでもずれていれば上を選び直さない 真上から X へ 0.01
        # ずらすと、印がずらした向きに合わせて回った（#664 の o01〜o06 o09） 選び直すと、
        # 真上の近くで向きが 90 度ずれる 標準は今までどおり真上の手前から選び直す
        if self.manner == "aviutl2" and self.up != _UP and float(np.linalg.norm(right)) < _LEANING:
            # 上が元のままなら外積に丸めが入らず、割合で 1e-15 のずれでもちょうど直角になる
            aim = (0.0, 0.0, 1.0) if coincide else tuple(float(value) for value in self._aim())
            right = np.array(_remaining(aim, self.up))
        near = (
            float(np.linalg.norm(right)) < _VANISHING
            if self.manner == "aviutl2"
            else abs(float(np.dot(forward, up))) > 0.999999
        )
        if near:
            up = np.array([0.0, 0.0, 1.0])
            right = np.cross(forward, up)
            if float(np.linalg.norm(right)) < _VANISHING:
                # 奥を向いていて、上も奥か手前を向いている 目標中心回転で上が倒れた後に、
                # カメラが目標へ重なると起きる（PR #673 の CodeRabbit の指摘） 奥のままだと
                # 右の長さが 0 になり、組が数でなくなる 標準はここへ真上と真下でしか来ないので、
                # 奥とは平行にならない
                right = np.cross(forward, np.array([1.0, 0.0, 0.0]))
        right /= float(np.linalg.norm(right))
        down = np.cross(forward, right)
        if self.roll:
            # 傾き 正で画面の絵が時計回りに回る（AviUtl2 の 傾き 30 で、右に置いた板が
            # 右下へ回った） 絵を時計回りに回すには、カメラの右と下を逆へ回す
            angle = math.radians(self.roll)
            c, s = math.cos(angle), math.sin(angle)
            right, down = c * right - s * down, s * right + c * down
        return np.stack([right, down, forward])

    def view_matrix(self) -> np.ndarray:
        """空間の点をカメラの向き（右・下・前）へ 4x4"""
        rows = self.basis()
        eye = np.asarray(self.eye, dtype=np.float64)
        matrix = np.eye(4)
        matrix[:3, :3] = rows
        matrix[:3, 3] = -rows @ eye
        return matrix

    def clip_matrix(self) -> np.ndarray:
        """カメラの向きの点を GL のクリップ空間へ 4x4 Y は GL の上向きへ返す

        奥行き（z）は近い側の限り（:attr:`near`）..FAR を -1..1 へ 描く側は前後の比べに、
        別に求めた線形の奥行きを使う
        """
        focal = self.focal
        matrix = np.zeros((4, 4))
        matrix[0, 0] = 2.0 * focal / self.width
        matrix[1, 1] = -2.0 * focal / self.height
        near = self.near
        matrix[2, 2] = (FAR + near) / (FAR - near)
        matrix[2, 3] = -2.0 * FAR * near / (FAR - near)
        matrix[3, 2] = 1.0
        return matrix

    def project(self, point: Sequence[float]) -> tuple[float, float] | None:
        """空間の点を画面の画素へ（左上が原点 Y 下向き） カメラの後ろは ``None``"""
        x, y, z = (self.view_matrix() @ np.array([*point, 1.0]))[:3]
        if z < self.near:
            return None
        focal = self.focal
        return self.width / 2.0 + focal * x / z, self.height / 2.0 + focal * y / z


#: フレームレートを渡さない時の数え方（描く所はどれも作品のフレームレートを渡す）
_DEFAULT_RATE = FrameRate(30)


def camera_view(
    params: Mapping[str, ParamValue],
    frame: int,
    resolution: tuple[int, int],
    effects: Sequence[Effect] = (),
    *,
    rate: FrameRate = _DEFAULT_RATE,
    start: int = 0,
) -> CameraView:
    """カメラ制御のクリップの欄から、``frame``（クリップの頭から）のカメラ

    ``effects`` はカメラ制御のクリップの効果 カメラを動かす物（目標中心回転・目標サイズ
    固定視野角・手ぶれ）を並びの順に当てる ほかの種類は見ない
    ``rate`` と ``start``（クリップの頭のフレーム）は AviUtl2 と同じ効き方の手ぶれだけが使う
    点の間隔を秒で数え、間隔 0 はシーンのフレームで乱数を選ぶため
    """

    def read(name: str, default: float) -> float:
        return _number(params, name, frame, default)

    view = CameraView(
        eye=(read("pos_x", 0.0), -read("pos_y", 0.0), read("pos_z", -CAMERA_DISTANCE)),
        target=(read("target_x", 0.0), -read("target_y", 0.0), read("target_z", 0.0)),
        roll=read("roll", 0.0),
        fov=max(0.0, read("fov", 0.0)),
        width=float(resolution[0]),
        height=float(resolution[1]),
        # AviUtl1 の .exo（効き方 aviutl）は測っていないので、今までの描き方のまま
        manner="aviutl2" if params.get("manner") == "aviutl2" else "native",
    )
    for effect in effects:
        if not effect.enabled:
            continue
        if effect.kind == ORBIT:
            turn = _orbit_aviutl2 if view.manner == "aviutl2" else _orbit
            view = turn(view, effect.params, frame)
        elif effect.kind == DOLLY_ZOOM:
            view = _dolly_zoom(view, _number(effect.params, "amount", frame, 0.0))
        elif effect.kind == SHAKE:
            if view.manner == "aviutl2":
                view = _shake_aviutl2(view, effect.params, frame, rate, start)
            else:
                view = _shake(view, effect.params, frame)
    return view


def _orbit(view: CameraView, params: Mapping[str, ParamValue], frame: int) -> CameraView:
    """目標中心回転 カメラを目標の周りに回し、目標との距離を足す

    水平は正でカメラが右へ、垂直は正で上へ回る（AviUtl2 で -30 と -20 を描かせ、奥の板が
    左下へずれた向きから決めた） 距離は負で目標へ寄る（-300 で手前の板が大きくなった）
    """
    horizontal = math.radians(_number(params, "horizontal", frame, 0.0))
    vertical = math.radians(_number(params, "vertical", frame, 0.0))
    target = np.asarray(view.target, dtype=np.float64)
    offset = np.asarray(view.eye, dtype=np.float64) - target
    length = float(np.linalg.norm(offset))
    if length < 1e-9:
        return view
    # 目標から見たカメラの向きを経度と緯度にして回す Y は下向き
    longitude = math.atan2(offset[0], -offset[2]) + horizontal
    # 極で止めずに角度のまま進める 垂直は ±3600 度まで選べるので、止めると 90 度を越えた値が
    # どれも真上になり、180 度で反対側へ回らず 360 度で元へ戻らない（#653 の CodeRabbit）
    # 真上と真下ではカメラの向きの組（:meth:`CameraView.basis`）が上を選び直す
    latitude = math.asin(max(-1.0, min(1.0, -offset[1] / length))) + vertical
    length = max(1.0, length + _number(params, "distance", frame, 0.0))
    eye = target + length * np.array(
        [
            math.cos(latitude) * math.sin(longitude),
            -math.sin(latitude),
            -math.cos(latitude) * math.cos(longitude),
        ]
    )
    return replace(view, eye=(float(eye[0]), float(eye[1]), float(eye[2])))


def _cross(a: Sequence[float], b: Sequence[float]) -> tuple[float, float, float]:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _length(vector: Sequence[float]) -> float:
    """長さ ``np.linalg.norm`` は OS の計算の部品で最後の桁が変わりうるので、足し算で求める"""
    return math.sqrt(sum(value * value for value in vector))


def _remaining(aim: Sequence[float], up: Sequence[float]) -> tuple[float, float, float]:
    """前とほとんど平行な上から決まる右（長さは揃えない） 前の向きの成分を除いて直角にする

    残りは丸めの誤差なので、numpy の部品（OS で掛け算と足し算のまとめ方が違う）を通すと、OS で
    画面の向きが変わる 掛け算と足し算を 1 つずつ行う Python の計算だけで求める
    """
    right = _cross(aim, up)
    whole = sum(value * value for value in aim)
    # 1 度では、除いた後に残る丸めの分だけまだ傾く
    for _ in range(2):
        along = sum(one * other for one, other in zip(right, aim, strict=True)) / whole
        x, y, z = (one - along * other for one, other in zip(right, aim, strict=True))
        right = (x, y, z)
    return right


def _turned(
    vector: Sequence[float], axis: Sequence[float], degrees: float
) -> tuple[float, float, float]:
    """``axis``（長さは問わない）の周りに回す 軸と同じ向きの物はちょうど動かさない

    経度と緯度を通すと、真上のカメラが cos(90 度) の端数で横へずれ、AviUtl2 が何も描かない
    コマ（#664 の k06 k07）を描いてしまう
    """
    length = _length(axis)
    unit = [value / length for value in axis]
    angle = math.radians(degrees)
    once = _cross(unit, vector)
    twice = _cross(unit, once)
    # 上を回した後に前と上が重なると、画面の向きは sin(180 度) の端数で決まる OS の部品だと
    # 最後のビットが違うので、どの OS でも同じ値になる物を使う
    s, c = crt.sin(angle), 1.0 - crt.cos(angle)
    x, y, z = (v + s * one + c * two for v, one, two in zip(vector, once, twice, strict=True))
    return x, y, z


def _orbit_aviutl2(view: CameraView, params: Mapping[str, ParamValue], frame: int) -> CameraView:
    """AviUtl2 と同じ効き方の目標中心回転 画面の上も一緒に回し、次の効果へ渡す

    距離を先に足し、カメラの右の軸で垂直に回してから、回す前の上の軸で水平に回す（#671 の
    r12 r15 r16 の見本がどれも 0.35 画素の内に重なった） 標準の効き方（:func:`_orbit`）は
    上をいつも空の側へ選び直すので、90 度を越えた垂直と、重ねた 2 つ目の回転と、後ろの
    手ぶれの傾きが AviUtl2 と変わる
    """
    offset = [eye - target for eye, target in zip(view.eye, view.target, strict=True)]
    length = _length(offset)
    grown = length + _number(params, "distance", frame, 0.0)
    if length < _VANISHING or abs(grown) < _VANISHING:
        # 距離でちょうど目標に重なる値は、AviUtl2 では回転ごと効かなかった（near1）
        return view
    # 目標を通り越す距離なら反対側へ出て、そこから回る（far）
    placed: tuple[float, ...] = tuple(value * (grown / length) for value in offset)
    up = view.up
    right = _cross([-value for value in placed], up)
    if _length(right) >= _VANISHING:
        # 真上と真下のカメラは右が決まらず、垂直に回しても動かなかった（above_v30 など） 上を回した
        # 後に手ぶれで重なった時は、丸めの誤差で残った右で回る（r18 の after30）
        vertical = _number(params, "vertical", frame, 0.0)
        # 右の軸の周りに正で回すと下へ行くので、上へ回すには返す
        placed = _turned(placed, right, -vertical)
        up = _turned(up, right, -vertical)
    horizontal = _number(params, "horizontal", frame, 0.0)
    x, y, z = _turned(placed, view.up, horizontal)
    target = view.target
    return replace(
        view,
        eye=(target[0] + x, target[1] + y, target[2] + z),
        up=_turned(up, view.up, horizontal),
    )


def _dolly_zoom(view: CameraView, amount: float) -> CameraView:
    """目標サイズ固定視野角 視野角を ``amount`` 度だけ変え、目標の面の大きさを保つ距離へ寄せる

    視野角 0（既定の遠近）は、画面の高さと 1024 画素の距離から求めた角度として足す
    """
    if amount == 0.0:
        return view
    before = view.focal
    angle = 2.0 * math.degrees(math.atan(view.height / 2.0 / before))
    angle = max(_NARROWEST, min(179.0, angle + amount))
    after = replace(view, fov=angle)
    target = np.asarray(view.target, dtype=np.float64)
    offset = np.asarray(view.eye, dtype=np.float64) - target
    eye = target + offset * (after.focal / before)
    return replace(after, eye=(float(eye[0]), float(eye[1]), float(eye[2])))


def _shake(view: CameraView, params: Mapping[str, ParamValue], frame: int) -> CameraView:
    """手ぶれ カメラと目標を同じだけ上下左右へずらし、傾きを揺らす

    揺れは間隔の 1/3 コマごとに乱数で決めた点を滑らかにつないだ物 AviUtl2 に 60 コマ
    描かせた振れ幅（振幅 20 で標準偏差 10 と 7）と、向きの変わる間隔（間隔 50 で 16 コマ
    ほど 間隔 10 で 4 コマほど）に合わせた 乱数の並びそのものは合わせない
    """
    amplitude = _number(params, "amplitude", frame, 10.0)
    angle = _number(params, "angle", frame, 0.1)
    interval = max(1.0, _number(params, "interval", frame, 50.0) / 3.0)
    seed = int(_number(params, "seed", frame, 0.0))
    dx = amplitude * _wobble(frame, interval, seed * 3 + 1)
    dy = amplitude * _wobble(frame, interval, seed * 3 + 2)
    roll = angle * _wobble(frame, interval, seed * 3 + 3)
    basis = view.basis()
    shift = basis[0] * dx + basis[1] * dy
    eye = np.asarray(view.eye, dtype=np.float64) + shift
    target = np.asarray(view.target, dtype=np.float64) + shift
    return replace(
        view,
        eye=(float(eye[0]), float(eye[1]), float(eye[2])),
        target=(float(target[0]), float(target[1]), float(target[2])),
        roll=view.roll + roll,
    )


def _shake_aviutl2(
    view: CameraView,
    params: Mapping[str, ParamValue],
    frame: int,
    rate: FrameRate,
    start: int,
) -> CameraView:
    """AviUtl2 と同じ効き方の手ぶれ カメラは動かさず、目標を X・Y・Z へずらして傾きを揺らす

    AviUtl2 v2.1.6a に描かせて測った（#671）

    - ``間隔`` は 1/100 秒 その間隔ごとに -1000..1000 の整数を X・Y・Z・傾きに 1 つずつ選び、
      1000 で割って振幅（画素）と角度（度）を掛ける 時刻はフレームの頭で数える
    - 点の間は 3 次の曲線（:func:`_shake_curve`） X・Y・Z は 1 つの組として速さを決める
    - 間隔 0 は、シーンのフレームごとに振幅と角度の中の整数を選び直す（端数は切り捨て）
    - 乱数はレイヤーごとに違い、同じレイヤーなら開始のフレームによらず同じ揺れになる 読み込みで
      ``乱数の種`` にレイヤーの番号を入れてある
    - 乱数の並びそのものは合わせない AviUtl2 がどの数を選ぶかの式は、描かせた絵からは
      決まらなかった 揺れの大きさ・速さ・滑らかさは同じで、どちらへ揺れるかだけが違う
    """
    amplitude = _number(params, "amplitude", frame, 10.0)
    angle = _number(params, "angle", frame, 0.1)
    interval = _number(params, "interval", frame, 50.0)
    seed = int(_number(params, "seed", frame, 0.0))
    if interval > 0.0:
        # 点の番号と間の位置は分数でちょうどに数える 29.97 の作品や長いクリップでも、
        # OS の計算の端数で隣の点へ移らない
        position = Fraction(frame * 100) / (rate.fps * Fraction(interval))
        index = math.floor(position)
        # 曲線は前後の点の、さらに 1 つ外まで読む
        points = [
            [_shake_pick(_SHAKE_STEPS, seed, axis, index + step) for axis in range(4)]
            for step in range(4)
        ]
        at = float(position - index)
        moved = _shake_curve([row[:3] for row in points], at)
        turned = _shake_curve([row[3:] for row in points], at)
        shift = [value * amplitude / _SHAKE_STEPS for value in moved]
        roll = turned[0] * angle / _SHAKE_STEPS
    else:
        # 行き過ぎる曲線で負になっても、選ぶ幅は同じ
        reach = abs(int(amplitude))
        shift = [float(_shake_pick(reach, seed, axis, start + frame)) for axis in range(3)]
        roll = float(_shake_pick(abs(int(angle)), seed, 3, start + frame))
    x, y, z = (value + step for value, step in zip(view.target, shift, strict=True))
    return replace(view, target=(x, y, z), roll=view.roll + roll)


def _shake_pick(reach: int, seed: int, axis: int, index: int) -> int:
    """-reach..reach の整数 同じ種・軸・番号ならいつも同じ値"""
    return _scramble(index, seed * 4 + axis) % (2 * reach + 1) - reach


def _shake_curve(points: Sequence[Sequence[int]], at: float) -> list[float]:
    """4 つの点の、2 つ目と 3 つ目の間の ``at``（0..1）の値

    点での速さは、前の差と後ろの差を互いの相手の長さで重み付けして混ぜた物の
    :data:`_SHAKE_PACE` 倍 1 つの軸だけなら、折り返す点で 0 になる（#671 の r11 で 33 本の
    点の並びの曲線を測り、読めた細かさ 1e-5 まで合った） Catmull-Rom だと折り返しで行き過ぎる
    """
    steps = [
        [after - before for before, after in zip(one, other, strict=True)]
        for one, other in itertools.pairwise(points)
    ]
    sizes = [_length(step) for step in steps]

    def pace(index: int) -> list[float]:
        before, after = sizes[index], sizes[index + 1]
        whole = before + after
        if whole == 0.0:
            return [0.0] * len(steps[index])
        return [
            _SHAKE_PACE * (after * one + before * other) / whole
            for one, other in zip(steps[index], steps[index + 1], strict=True)
        ]

    square = at * at
    cube = square * at
    return [
        (2.0 * cube - 3.0 * square + 1.0) * left
        + (cube - 2.0 * square + at) * out
        + (3.0 * square - 2.0 * cube) * right
        + (cube - square) * into
        for left, out, right, into in zip(points[1], pace(0), points[2], pace(1), strict=True)
    ]


def _wobble(frame: int, interval: float, stream: int) -> float:
    """-1..1 の滑らかな揺れ ``interval`` コマごとの乱数の点を 3 次でつなぐ"""
    position = frame / interval
    index = math.floor(position)
    t = position - index
    t = t * t * (3.0 - 2.0 * t)
    return _noise(index, stream) * (1.0 - t) + _noise(index + 1, stream) * t


def _noise(index: int, stream: int) -> float:
    """整数から -1..1 の値 同じ番号はいつも同じ値（書き出しとプレビューで揺れがそろう）"""
    return _scramble(index, stream) / 0xFFFFFFFF * 2.0 - 1.0


def _scramble(index: int, stream: int) -> int:
    """番号と流れから 32 bit の整数 整数だけで混ぜるので、どの OS でも同じ値になる"""
    value = (index * 0x9E3779B1 + stream * 0x85EBCA77) & 0xFFFFFFFF
    value ^= value >> 15
    value = (value * 0x2C1B3C6D) & 0xFFFFFFFF
    value ^= value >> 12
    value = (value * 0x297A2D39) & 0xFFFFFFFF
    value ^= value >> 15
    return value


def _axis_turn(axis: int, degrees: float) -> np.ndarray:
    """1 本の軸だけで回す 3x3 向きは :func:`~sashimono.engine.gpu.projection.rotate`"""
    angles = [0.0, 0.0, 0.0]
    angles[axis] = degrees
    basis = ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))
    return np.array([rotate(v, *angles) for v in basis], dtype=np.float64).T


def _rotation(rx: float, ry: float, rz: float, manner: str) -> np.ndarray:
    """板を回す 3x3 平面の回転（Z）を先に掛け、そのあと傾ける

    傾ける順は変形の効き方の欄（``manner``）で決まる 標準は X → Y で、平らに描く
    変形のシェーダ（``_TRANSFORM``）と同じ AviUtl2 と同じは Y → X（3 軸とも 30 度の四角を
    描かせて、この順だけが画素まで重なった）
    """
    turn = _axis_turn(2, rz)
    order = (1, 0) if manner == "aviutl" else (0, 1)
    for axis in order:
        turn = _axis_turn(axis, (rx, ry)[axis]) @ turn
    return turn


def _anchor(
    params: Mapping[str, ParamValue],
    frame: int,
    box: tuple[float, float, float, float] | None,
    origin: tuple[float, float] | None = None,
) -> np.ndarray:
    """変形 1 つの支点（板の上の点 Y 下向き） 拡大と回転はこの点の周りに掛かる"""

    def choice(name: str) -> str:
        value = params.get(name)
        return value if isinstance(value, str) else "screen"

    left, top, right, bottom = box if box is not None else (0.0, 0.0, 0.0, 0.0)
    centre = ((left + right) / 2.0, (top + bottom) / 2.0)
    root = origin if origin is not None else centre
    base_x = {"left": left, "right": right, "center": centre[0], "origin": root[0]}.get(
        choice("pivot_h"), 0.0
    )
    # 縦の選択肢は上向きの言葉（上端は Y の小さい側 = 下向きの空間では top）
    base_y = {"top": top, "bottom": bottom, "middle": centre[1], "origin": root[1]}.get(
        choice("pivot_v"), 0.0
    )
    return np.array(
        [
            base_x + _number(params, "anchor_x", frame, 0.0),
            base_y - _number(params, "anchor_y", frame, 0.0),
            _number(params, "anchor_z", frame, 0.0),
        ]
    )


def _transform_matrix(
    params: Mapping[str, ParamValue],
    frame: int,
    box: tuple[float, float, float, float] | None,
    origin: tuple[float, float] | None = None,
    *,
    solid: bool = False,
) -> np.ndarray:
    """変形 1 つを 4x4 の行列へ 板の上の点（Y 下向き 画面の中央が原点）を空間へ

    ``solid`` なら奥行きにも全体の拡大を掛ける（立方体・球体・簡易変形・小物・モデル）

    シェーダ（``_TRANSFORM``）と同じ値の意味で、支点を引く → 拡大 → 回す → 支点と位置を足す
    ``box`` は絵が置かれた範囲（左・上・右・下 同じ座標 ``u_object`` 領域拡張で広がる） 中央や
    端を選ぶ支点と「中心を絵の中央の位置へ寄せる」で使う ``origin`` は原点を選ぶ支点
    （``u_origin`` 広げても動かない） 省けば ``box`` の中央
    """

    def read(name: str, default: float) -> float:
        return _number(params, name, frame, default)

    def choice(name: str) -> str:
        value = params.get(name)
        return value if isinstance(value, str) else "screen"

    left, top, right, bottom = box if box is not None else (0.0, 0.0, 0.0, 0.0)
    centre = ((left + right) / 2.0, (top + bottom) / 2.0)
    anchor = _anchor(params, frame, box, origin)
    position = np.array([read("pos_x", 0.0), -read("pos_y", 0.0), read("pos_z", 0.0)])
    if params.get("move_to_pivot") is True:
        # 選んだ中心が絵の元の中心へ来るように絵ごと動かす（シェーダと同じ） 奥行きも
        # 同じく、中心 Z の点が位置の Z へ来るように板を手前へ寄せる
        position[0] -= anchor[0] - centre[0]
        position[1] -= anchor[1] - centre[1]
        position[2] -= anchor[2]
    whole = max(read("scale", 100.0) / 100.0, 0.0001)
    scale = np.diag(
        [
            max(read("scale_x", 100.0) / 100.0, 0.0001) * whole,
            max(read("scale_y", 100.0) / 100.0, 0.0001) * whole,
            # 立体の奥行きは全体の拡大だけを掛ける 立方体や球体は拡大率どおりに縮む（AviUtl2 で
            # 拡大率 50 の立方体が奥行きも半分になった） 板は 1 のまま 板にも掛けると、中心 Z を
            # 持つ板の支点の奥行きまで縮み、中心 Z 100・拡大率 50 の板が 50 奥へずれて小さく写る
            # （#654 の CodeRabbit）
            whole if solid else 1.0,
        ]
    )
    manner = params.get("manner")
    turn = _rotation(
        read("rotation_x", 0.0),
        read("rotation_y", 0.0),
        read("rotation", 0.0),
        manner if isinstance(manner, str) else "native",
    )
    linear = turn @ scale
    matrix = np.eye(4)
    matrix[:3, :3] = linear
    matrix[:3, 3] = anchor + position - linear @ anchor
    return matrix


def flat_effects(effects: Sequence[Effect]) -> tuple[tuple[Effect, ...], tuple[Effect, ...]]:
    """エフェクトの並びを、板の絵を作る物と、板を 3D に置く物（固定の変形と、その後の反転）に分ける

    固定の変形は並びの最後（反転の後）に掛かり、絵を画面の中で動かすだけ 3D に置くときは
    その値を板の置き方に使い、絵からは外す 外さないと、動かした絵をもう一度動かす
    利用者が足した変形（固定でない物）は絵の中の動きとして残す

    最初の固定の変形より後ろの固定の反転（当てたグループ制御の物）も、掛ける順のまま置き方に
    回す 絵に残すと、子の配置より先にグループの反転が掛かり、右へ置いた子が左へ移らない
    （いつもの重ねでは、子を置いた後に絵の入れ物の中心を軸に裏返す）
    """
    first = next(
        (index for index, e in enumerate(effects) if e.fixed and e.kind == _TRANSFORM), len(effects)
    )

    def placed(index: int, effect: Effect) -> bool:
        return effect.fixed and (
            effect.kind == _TRANSFORM or (effect.kind == _FLIP and index > first)
        )

    flat = tuple(e for index, e in enumerate(effects) if not placed(index, e))
    placing = tuple(e for index, e in enumerate(effects) if placed(index, e) and e.enabled)
    return flat, placing


def plane_pose(
    placing: Sequence[Effect],
    frame: int,
    box: tuple[float, float, float, float] | None = None,
    mirror: tuple[float, float, float, float] | None = None,
    *,
    solid: bool = False,
) -> np.ndarray:
    """固定の変形の並び（グループ制御の物を含む 近い物から）を 1 つの 4x4 にまとめる

    ``solid`` は奥行きを持つ立体を置く時（:func:`_transform_matrix`）

    1 つ目がクリップ自身の変形で、後ろほど外側（グループ制御）から掛かる
    ``box`` はエフェクトを掛ける前の入れ物で、原点を選ぶ支点（その中央 ``u_origin``）を決める
    ``mirror`` はエフェクトを掛けた後の入れ物（領域拡張で広がる ``u_object``）で、中央や端を
    選ぶ支点と反転の軸を決める 省けば ``box`` いつもの重ねのシェーダと同じ分け方 前の入れ物で
    中央を決めると、右へ広げて 180 度回した絵が広げた分だけずれる
    """
    grown = mirror if mirror is not None else box
    origin = ((box[0] + box[2]) / 2.0, (box[1] + box[3]) / 2.0) if box is not None else None
    pose = np.eye(4)
    for effect in placing:
        step = (
            _flip_matrix(effect.params, grown)
            if effect.kind == _FLIP
            else _transform_matrix(effect.params, frame, grown, origin, solid=solid)
        )
        pose = step @ pose
    return pose


def plane_pivot(
    placing: Sequence[Effect],
    frame: int,
    box: tuple[float, float, float, float] | None = None,
    mirror: tuple[float, float, float, float] | None = None,
) -> tuple[float, float, float] | None:
    """固定の変形のうち 1 つ目（クリップ自身の物）の支点（板の上の点） 変形が無ければ ``None``

    外枠が拡大・回転の中心として見せる点 :func:`plane_pose` と同じ入れ物の分け方で決める
    """
    grown = mirror if mirror is not None else box
    origin = ((box[0] + box[2]) / 2.0, (box[1] + box[3]) / 2.0) if box is not None else None
    for effect in placing:
        if effect.kind == _TRANSFORM:
            anchor = _anchor(effect.params, frame, grown, origin)
            return (float(anchor[0]), float(anchor[1]), float(anchor[2]))
    return None


def placed_points(
    points: Sequence[tuple[float, float, float]],
    placing: Sequence[Effect],
    frame: int,
    box: tuple[float, float, float, float] | None = None,
    mirror: tuple[float, float, float, float] | None = None,
    *,
    facing: str = "standard",
    view: CameraView | None = None,
) -> list[np.ndarray]:
    """板の上の点を空間へ置く 初めの 4 つは板の四隅（向かせるときの中心をここから決める）

    描く側（板の置き場）と外枠（:func:`~sashimono.engine.render.outline.seen_by_camera`）が
    同じ物を通す 別々に置くと、カメラ制御オプションの向きや固定の変形の支点が枠と絵で食い違い、
    見えている板の端を押しても選べない所ができる（#653 の CodeRabbit）
    ``facing`` はカメラ制御オプションの向き 向かせるときは傾き（X 軸と Y 軸）を外して置いてから
    向きを決める（向かせるには ``view`` が要る）
    """
    turned = facing != "standard" and view is not None
    pose = plane_pose(untilted(placing) if turned else placing, frame, box, mirror)
    placed = [(pose @ np.array([x, y, z, 1.0]))[:3] for x, y, z in points]
    if turned and view is not None:
        centre = np.mean(placed[:4], axis=0)
        turn = facing_turn(facing, view, centre)
        placed = [centre + turn @ (point - centre) for point in placed]
    return placed


def untilted(placing: Sequence[Effect]) -> tuple[Effect, ...]:
    """固定の変形から X 軸と Y 軸の傾きを外した物 カメラの方を向かせるときに使う
    置き方に入る反転（:func:`~sashimono.engine.camera3d.flat_effects`）はそのまま
    """
    flat = AnimatedValue(0.0)
    return tuple(
        effect.with_param("rotation_x", flat).with_param("rotation_y", flat)
        if effect.kind == "transform"
        else effect
        for effect in placing
    )


def facing_turn(facing: str, view: CameraView, centre: np.ndarray) -> np.ndarray:
    """カメラの方を向かせる回転（3x3 列が板の右・下・奥） 画面に平行な板に掛ける

    横方向のみは縦の軸の周りだけで回し、縦横方向のみはカメラの位置の方へ向ける
    カメラの方を向くは、カメラの画面と平行にする（カメラの傾きにも合わせる）
    """
    if facing == "face":
        right, down, forward = view.basis()
        return np.stack([right, down, forward], axis=1)
    offset = centre - np.asarray(view.eye, dtype=np.float64)
    if facing == "yaw":
        offset = np.array([offset[0], 0.0, offset[2]])
    length = float(np.linalg.norm(offset))
    if length < 1e-9:
        return np.eye(3)
    forward = offset / length
    right = np.cross(np.array([0.0, 1.0, 0.0]), forward)
    if float(np.linalg.norm(right)) < 1e-9:
        # 縦横方向のみで真上か真下から見る時は、カメラの向きの組（:meth:`CameraView.basis`）と
        # 同じく奥を上の代わりにする 向きを決めずに返すと、板が寝たままで真上のカメラには線に
        # しか映らない（#653 の CodeRabbit） 横方向のみで縦の軸の上に来た時は上で返している
        right = np.cross(forward, np.array([0.0, 0.0, 1.0]))
    right /= float(np.linalg.norm(right))
    down = np.cross(forward, right)
    return np.stack([right, down, forward], axis=1)


def _flip_matrix(
    params: Mapping[str, ParamValue], box: tuple[float, float, float, float] | None
) -> np.ndarray:
    """反転 1 つを 4x4 の行列へ 絵の入れ物の中心を軸に裏返す（反転のシェーダと同じ）

    入れ物は変形で動かない（いつもの重ねでも、置いた後の反転は元の入れ物の中心で裏返す）
    """
    left, top, right, bottom = box if box is not None else (0.0, 0.0, 0.0, 0.0)
    matrix = np.eye(4)
    if params.get("horizontal") is True:
        matrix[0, 0] = -1.0
        matrix[0, 3] = left + right
    if params.get("vertical") is True:
        matrix[1, 1] = -1.0
        matrix[1, 3] = top + bottom
    return matrix


def plane_option(effects: Sequence[Effect], frame: int) -> tuple[str, bool]:
    """撮られるクリップのカメラ制御オプション（向き・裏面を描かないか） 無ければ既定"""
    del frame
    for effect in effects:
        if effect.enabled and effect.kind == CAMERA_OPTION:
            facing = effect.params.get("facing")
            return (
                facing if isinstance(facing, str) else "standard",
                effect.params.get("cull") is True,
            )
    return "standard", False
