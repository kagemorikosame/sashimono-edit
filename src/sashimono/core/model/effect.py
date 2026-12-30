"""エフェクトとキーフレームアニメーション

パラメータは「静的な値」と「キーフレーム列」を区別せず、:class:`AnimatedValue` に
統一している キーフレームが 0 個なら静的値として振る舞うので、UI もレンダラも
分岐を持たずに済む
"""

from __future__ import annotations

import bisect
import functools
import itertools
import math
from dataclasses import dataclass, field, replace
from enum import Enum
from fractions import Fraction

from sashimono.core.model.easing import CURVES, ease, ease_range
from sashimono.core.model.ids import EffectId, new_effect_id

__all__ = [
    "AnimatedValue",
    "Effect",
    "Interpolation",
    "Keyframe",
    "ParamValue",
]


class Interpolation(Enum):
    """キーフレーム間の補間方法

    AviUtl の「移動方法」に対応させる ``HOLD`` が瞬間移動、``LINEAR`` が直線移動、
    ``BEZIER`` が曲線移動にあたる イージング 3 種は頻出なので、毎回ベジェの制御点を
    指定させずに済むよう名前を与えている
    """

    HOLD = "hold"
    LINEAR = "linear"
    EASE_IN = "ease_in"
    EASE_OUT = "ease_out"
    EASE_IN_OUT = "ease_in_out"
    BEZIER = "bezier"


# イージング名から CSS と同じ形の 3 次ベジェ制御点へ
_EASING_CONTROL_POINTS: dict[Interpolation, tuple[float, float, float, float]] = {
    Interpolation.EASE_IN: (0.42, 0.0, 1.0, 1.0),
    Interpolation.EASE_OUT: (0.0, 0.0, 0.58, 1.0),
    Interpolation.EASE_IN_OUT: (0.42, 0.0, 0.58, 1.0),
}


@dataclass(frozen=True, slots=True)
class Keyframe:
    """1 つのキーフレーム

    ``frame`` はクリップ先頭からの相対フレーム タイムライン絶対位置ではないのは、
    クリップを移動してもアニメーションが崩れないようにするため
    """

    frame: int
    value: float
    interpolation: Interpolation = Interpolation.LINEAR
    #: BEZIER のときの制御点 (x1, y1, x2, y2) それ以外では無視される
    control_points: tuple[float, float, float, float] | None = None
    #: イージング 3 種のときの曲線の名前（``back`` ``expo`` など） 空なら CSS と同じ曲線
    #: YMM4 の移動方法（``Back_InOut`` など）は曲線ごとに形が違う 3 種の曲線へ丸めると、
    #: 行き過ぎて戻る動きが消え、ローテンショントランジションの回り方が最大 30 度ずれた
    curve: str = ""

    def __post_init__(self) -> None:
        if self.interpolation is Interpolation.BEZIER and self.control_points is None:
            raise ValueError("BEZIER には control_points が必要")
        if self.curve and self.curve not in CURVES:
            raise ValueError(f"未知の曲線: {self.curve!r}")
        if self.curve and self.interpolation not in _CURVE_MODES:
            # 直線や瞬間移動では曲線を読まない 持たせると、効かない名前がファイルに残り、
            # 読んだ人が「Back で動くはず」と取り違える
            raise ValueError(f"曲線の名前はイージングの点にだけ付く: {self.interpolation.value}")


@dataclass(frozen=True, slots=True)
class AnimatedValue:
    """時間で変化しうる数値パラメータ

    キーフレームが空なら :attr:`static` を返し続ける 1 個以上あるときは
    :attr:`static` は無視され、キーフレーム列から補間される
    """

    static: float = 0.0
    keyframes: tuple[Keyframe, ...] = ()

    def __post_init__(self) -> None:
        frames = [k.frame for k in self.keyframes]
        if frames != sorted(frames):
            raise ValueError("キーフレームは frame の昇順でなければならない")
        if len(set(frames)) != len(frames):
            raise ValueError("同じ frame に複数のキーフレームを置けない")

    @property
    def is_animated(self) -> bool:
        return len(self.keyframes) > 0

    def at(self, frame: float) -> float:
        """クリップ先頭から ``frame`` 番目での値

        フレームの間（小数）も引ける 移動軌跡は半フレームずつ前後を見て、
        先端の向きを決める（整数に丸めると、速い動きで向きが 1 フレーム遅れる）

        最初のキーフレームより前、最後のキーフレームより後では、それぞれ端の値で
        頭打ちになる（外挿しない） 外挿すると、クリップをトリムしただけで
        画面外に飛んでいくような挙動になるため
        """
        if not self.keyframes:
            return self.static

        first = self.keyframes[0]
        if frame <= first.frame:
            return first.value
        last = self.keyframes[-1]
        if frame >= last.frame:
            return last.value

        left, right = self._surrounding(frame)
        if left.interpolation is Interpolation.HOLD:
            return left.value

        span = right.frame - left.frame
        progress = _progress(frame, left.frame, span)
        eased = _ease(progress, left.interpolation, left.control_points, left.curve)
        return left.value + (right.value - left.value) * eased

    def bounds(
        self, start: float, end: float, *, between: bool = False, drift: float = 0.0
    ) -> tuple[float, float]:
        """``start`` から ``end`` まで（両端を含む整数のフレーム）で取る値の一番小さい物と大きい物

        補間の行き過ぎ（back の曲線や、制御点が 0..1 の外のベジェ）でキーの外へ出た値も囲む
        区間の外のキーの値は入れない（クリップの外で動く値で、見えている所の幅を広げない）
        手間は幅に掛かるキーの数に比例し、フレームの数によらない
        フレームごとに :meth:`at` で読むと、
        長いクリップに多くのキーがあるとき フレームの数 x キーの数 の手間になる
        曲線の山は式から出すので、点の間の山も取り逃さない 返す幅は整数のフレームの値より
        わずかに広いことがある（連続した曲線の幅で囲むため）
        ``between`` なら、フレームの間（小数）で :meth:`at` が取る値も必ず囲む 既定の幅は、
        右のキーとその 1 つ手前のフレームの間の山を含まない
        ``drift`` は 1 フレームごとに足す量で、``at(frame) + drift * frame`` の幅を返す 粒の
        消える時刻（生まれた時刻 + 寿命）のように、値と時刻が打ち消し合う和は、別々に幅を出して
        足すと広くなり過ぎる ``between`` と一緒に使う（端は小数でもよい）
        """
        if drift != 0.0:
            return self._drifting_bounds(start, end, drift)
        if not self.keyframes:
            return self.static, self.static
        first, last = self.keyframes[0], self.keyframes[-1]
        found: list[float] = []
        # キーの外は端のキーの値のまま
        if start < first.frame:
            found.append(first.value)
        if end > last.frame:
            found.append(last.value)
        if len(self.keyframes) == 1:
            found.append(first.value)
        for left, right in itertools.pairwise(self._keys_around(start, end)):
            low_frame, high_frame = max(start, left.frame), min(end, right.frame)
            if low_frame > high_frame:
                continue
            # 幅の中のキーの所は、そのキーの値を読む（:meth:`at` と同じ） 補間の式で組み直すと、
            # 1e20 から 1 へ動く直線の終わりが ``1e20 + (1 - 1e20)`` の丸めで 0 になる
            if low_frame == left.frame:
                found.append(left.value)
            if high_frame == right.frame:
                found.append(right.value)
                # 右のキーの所は :meth:`at` もキーの値を返す 式はその手前のフレームまでで囲む
                # 進み具合 1 を式で読むと、丸めで実際には取らない値（上の 0）が幅に入る
                # フレームの間も見るときは、その丸めの分だけ広くなっても手前の山を落とさない
                if not between:
                    high_frame -= 1
                if high_frame < low_frame:
                    continue
            if left.interpolation is Interpolation.HOLD:
                # 右のキーの手前は、:meth:`at` と同じく左の値を保つ 進み具合へ直すと、遠いキーから
                # の区間では丸めで 1 になり、保っている間を右の値と読んで実際の値を外す
                found.append(left.value)
                continue
            span = right.frame - left.frame
            low, high = _eased_range(
                left.interpolation,
                left.control_points,
                left.curve,
                _progress(low_frame, left.frame, span),
                _progress(high_frame, left.frame, span),
            )
            found.extend(
                (_blend(left.value, right.value, low), _blend(left.value, right.value, high))
            )
        return _enclosing(found)

    def _keys_around(self, start: float, end: float) -> tuple[Keyframe, ...]:
        """``start`` から ``end`` までに掛かる区間の両端のキー 端がキーと重なる時は両隣の区間も入る

        粒の側は幅を半分ずつにして何度も幅を聞くので、毎回すべてのキーを回ると、中間点の多い
        作品でキーの数だけ遅くなる
        """
        keys = self.keyframes
        nearest = max(bisect.bisect_left(keys, start, key=_frame_of) - 1, 0)
        return keys[nearest : bisect.bisect_right(keys, end, key=_frame_of) + 1]

    def _drifting_bounds(self, start: float, end: float, drift: float) -> tuple[float, float]:
        """``at(frame) + drift * frame`` の幅（:meth:`bounds` の ``drift``）"""
        keys = self.keyframes
        found: list[float] = []
        # キーの外は端のキーの値のまま
        if not keys or start < keys[0].frame:
            level = keys[0].value if keys else self.static
            until = min(end, keys[0].frame) if keys else end
            found += [level + drift * start, level + drift * until]
        if keys and end >= keys[-1].frame:
            found += [keys[-1].value + drift * f for f in (max(start, keys[-1].frame), end)]
        for left, right in itertools.pairwise(self._keys_around(start, end)):
            low, high = max(start, left.frame), min(end, right.frame)
            if low <= high:
                found += _drifting_segment(left, right, low, high, drift)
        return _enclosing(found)

    def with_keyframe_at(self, frame: int) -> AnimatedValue:
        """``frame`` に点を足し、どのフレームの値も足す前と変えない値

        タイムラインの線の Ctrl+クリックで使う 線の上に点を打っただけで形が変わると、
        フェードの途中へ点を足して後半だけ直す、ということができない
        新しい点の値は足す前のその位置の値 区間の途中へ足すときは、左の点の出方で分ける
        - 直線 そのまま 2 本の直線になる
        - 瞬間移動 新しい点も瞬間移動にする（左の値のまま次の点まで止まる）
        - イージング 3 種とベジェ 曲線を新しい点で 2 つに切り（de Casteljau）、左右の点に
          切った後の制御点を持たせる
        - 名前付きの曲線（``back`` など） 切れる形ではないので、左の点の出方を引き継ぐ
          この区間だけは形が変わる
        すでに点のあるフレームなら何も変えない
        """
        level = self.at(frame)
        if any(k.frame == frame for k in self.keyframes):
            return self
        added = Keyframe(frame=frame, value=level)
        keyframes = list(self.keyframes)
        # 最初の点より前と最後の点より後は値が端で止まっている 同じ値の点を足しても形は変わらない
        if self.keyframes and self.keyframes[0].frame < frame < self.keyframes[-1].frame:
            left, right = self._surrounding(frame)
            index = keyframes.index(left)
            progress = (frame - left.frame) / (right.frame - left.frame)
            keyframes[index], added = _split_segment(left, added, progress)
        keyframes.append(added)
        return AnimatedValue(
            static=self.static, keyframes=tuple(sorted(keyframes, key=lambda k: k.frame))
        )

    def split_at(self, cut: int) -> tuple[AnimatedValue, AnimatedValue]:
        """クリップを頭から ``cut`` フレームの所で割ったときの（前, 後ろ）の値

        キーはクリップの頭から数えるので、後ろのクリップのキーは ``cut`` だけ前へずらす
        ずらさないと、後ろのクリップにも前と同じ位置付近に同じキーが入り、タイムライン上の
        動きが割る前と変わる（利用者の報告）

        割る所をまたぐ区間は、形を変えない点を足して切る（:meth:`with_keyframe_at`）
        前は最後のフレーム（``cut - 1``）に、後ろは頭（0）に足す どちらのフレームの値も
        割る前と同じになる（イージングとベジェは曲線を切るので形も同じ 名前付きの曲線だけは
        切れる形ではないので、その区間の形が少し変わる）
        それぞれの範囲の外に出たキーは捨てる 残すと、描く所の無い点がグラフだけに残る
        キーが片側にしか無ければ、もう片側は端の値の動かない値にする
        """
        if not self.keyframes:
            return self, self
        last = cut - 1
        if all(k.frame <= last for k in self.keyframes):
            before = self
        elif all(k.frame > last for k in self.keyframes):
            before = AnimatedValue(static=self.at(0))
        else:
            cut_before = self.with_keyframe_at(last)
            before = AnimatedValue(
                static=self.static,
                keyframes=tuple(k for k in cut_before.keyframes if k.frame <= last),
            )
        if all(k.frame >= cut for k in self.keyframes):
            after_keys = self.keyframes
        elif all(k.frame < cut for k in self.keyframes):
            return before, AnimatedValue(static=self.at(cut))
        else:
            after_keys = tuple(k for k in self.with_keyframe_at(cut).keyframes if k.frame >= cut)
        after = AnimatedValue(
            static=self.static,
            keyframes=tuple(replace(k, frame=k.frame - cut) for k in after_keys),
        )
        return before, after

    def _surrounding(self, frame: float) -> tuple[Keyframe, Keyframe]:
        """``frame`` を挟む 2 つのキーフレームを返す"""
        # 二分探索で引く 読み込みで焼いた動きは 1 時間で数千点を越え、頭から探すと
        # フレームごとに読む所（部分フィルタの範囲など）が点の数だけ遅くなる
        # 端の判定は呼ぶ側が先に済ませているので、必ず両隣がある
        index = bisect.bisect_right(self.keyframes, frame, key=_frame_of)
        return self.keyframes[index - 1], self.keyframes[index]


def _enclosing(found: list[float]) -> tuple[float, float]:
    """``found`` を囲む幅 桁があふれて比べられない数が混ざれば、どの値も含む無限大の幅"""
    if any(map(math.isnan, found)):
        return -math.inf, math.inf
    return min(found), max(found)


def _frame_of(key: Keyframe) -> int:
    return key.frame


def _progress(frame: float, origin: int, span: int) -> float:
    """``origin`` から ``span`` フレームの区間の、``frame`` での進み具合"""
    try:
        return (frame - origin) / span
    except OverflowError:
        # 保存形式はキーの時刻に大きな整数を許す 端数の時刻（モーションブラーが読む）と
        # 引くと整数が浮動小数点へ直され、両端は有限でも差が範囲を超えて溢れる
        # 分数で引けば溢れない 溢れない区間の値は上の式のまま変えない
        return float((Fraction(frame) - origin) / span)


#: イージング 3 種と、名前付きの曲線の向き
_CURVE_MODES: dict[Interpolation, str] = {
    Interpolation.EASE_IN: "in",
    Interpolation.EASE_OUT: "out",
    Interpolation.EASE_IN_OUT: "inout",
}


def _ease(
    progress: float,
    interpolation: Interpolation,
    control_points: tuple[float, float, float, float] | None,
    curve: str = "",
) -> float:
    """0..1 の進捗を補間曲線に通す"""
    if interpolation is Interpolation.LINEAR:
        return progress
    mode = _CURVE_MODES.get(interpolation)
    if curve and mode is not None:
        return ease(progress, curve, mode)
    if interpolation is Interpolation.BEZIER:
        if control_points is None:
            raise ValueError("BEZIER には control_points が必要")
        points = control_points
    else:
        points = _EASING_CONTROL_POINTS[interpolation]
    return _cubic_bezier(progress, *points)


def _cubic_bezier(x: float, x1: float, y1: float, x2: float, y2: float) -> float:
    """CSS の ``cubic-bezier()`` と同じ曲線 ``x`` に対する ``y`` を返す

    始点 (0,0) と終点 (1,1) は固定 曲線は媒介変数 t で定義されているので、
    まず ``x`` を与える t を求め、その t での y を返す
    """
    t = _solve_bezier_t(x, x1, x2)
    return _bezier_axis(t, y1, y2)


def _bezier_axis(t: float, p1: float, p2: float) -> float:
    """(0, p1, p2, 1) を制御点とする 3 次ベジェの t における値"""
    inv = 1.0 - t
    return 3.0 * inv * inv * t * p1 + 3.0 * inv * t * t * p2 + t * t * t


#: :func:`_solve_bezier_t` が返す t の、x の誤差の上限 二分法は 32 回で t を 2^-32 まで詰め、
#: 制御点の x が 0..1 なら x の傾きは 3 以下なので、必ずここに届く
_SOLVED = 1e-7


def _solve_bezier_t(x: float, x1: float, x2: float) -> float:
    """``_bezier_axis(t, x1, x2) == x`` となる t を求める

    ニュートン法で数回詰めてから二分法で仕上げる ニュートン法だけだと微分が
    0 に近い区間（制御点が端に張り付いた曲線）で発散するため、保険が要る
    """
    monotonic = 0.0 <= x1 <= 1.0 and 0.0 <= x2 <= 1.0
    t = x
    for _ in range(8):
        error = _bezier_axis(t, x1, x2) - x
        if abs(error) < _SOLVED:
            if monotonic and not 0.0 <= t <= 1.0:
                # 0..1 の外にも同じ x になる t がありうる 幅を出す側（:func:`_solved_times`）は
                # 0..1 の解だけを見るので、二分法でその中の解を取り直す
                break
            return t
        derivative = _bezier_axis_derivative(t, x1, x2)
        if abs(derivative) < 1e-7:
            break
        t -= error / derivative

    low, high = 0.0, 1.0
    t = x
    for _ in range(32):
        value = _bezier_axis(t, x1, x2)
        if abs(value - x) < _SOLVED:
            break
        if value < x:
            low = t
        else:
            high = t
        t = (low + high) / 2.0
    return t


def _split_segment(left: Keyframe, added: Keyframe, progress: float) -> tuple[Keyframe, Keyframe]:
    """左の点から次の点までの区間を ``progress`` の所で切り、``(左の点, 足す点)`` を返す

    足す点の値は切る前のその位置の値（:meth:`AnimatedValue.at`）で渡される
    """
    if left.interpolation is Interpolation.LINEAR:
        return left, added
    if left.interpolation is Interpolation.HOLD:
        return left, replace(added, interpolation=Interpolation.HOLD)
    if left.curve:
        return left, replace(added, interpolation=left.interpolation, curve=left.curve)
    points = (
        left.control_points
        if left.interpolation is Interpolation.BEZIER and left.control_points is not None
        else _EASING_CONTROL_POINTS[left.interpolation]
    )
    x1, y1, x2, y2 = points
    t = _solve_bezier_t(progress, x1, x2)
    # de Casteljau で (0,0) (x1,y1) (x2,y2) (1,1) を t で 2 つに切る
    ax, ay = x1 * t, y1 * t
    bx, by = x1 + (x2 - x1) * t, y1 + (y2 - y1) * t
    cx, cy = x2 + (1.0 - x2) * t, y2 + (1.0 - y2) * t
    dx, dy = ax + (bx - ax) * t, ay + (by - ay) * t
    ex, ey = bx + (cx - bx) * t, by + (cy - by) * t
    mx, my = dx + (ex - dx) * t, dy + (ey - dy) * t
    if not (1e-6 < mx < 1 - 1e-6 and abs(my) > 1e-6 and abs(1.0 - my) > 1e-6):
        # 切った所で値が端と同じだと、縦を 0〜1 に引き伸ばせない 左の出方を引き継ぐ
        return left, replace(added, interpolation=left.interpolation, control_points=points)
    first = (ax / mx, ay / my, dx / mx, dy / my)
    second = (
        (ex - mx) / (1.0 - mx),
        (ey - my) / (1.0 - my),
        (cx - mx) / (1.0 - mx),
        (cy - my) / (1.0 - my),
    )
    return (
        replace(left, interpolation=Interpolation.BEZIER, control_points=first, curve=""),
        replace(added, interpolation=Interpolation.BEZIER, control_points=second),
    )


def _blend(start: float, end: float, eased: float) -> float:
    """``start`` から ``end`` へ ``eased`` だけ進んだ値（:meth:`AnimatedValue.at` と同じ式）

    進み具合が 1 でもキーの値に置き換えない 区間の中のフレームの進み具合が丸めで 1 になった
    時も、:meth:`AnimatedValue.at` は式の値（1e20 から 1 へなら 0）を返す 本当のキーの時刻の
    値は呼ぶ側がキーから足す 差が 0 で進み具合が無限大（囲めない曲線）なら NaN を返す
    :meth:`AnimatedValue.at` も途中で桁があふれると NaN になるので、始めの値だけの幅にせず、
    :func:`_enclosing` が無限大の幅へ広げる
    """
    if eased == 0.0:
        return start
    change = end - start
    if change == 0.0 and math.isfinite(eased):
        return start
    return start + change * eased


#: 曲線で囲んだ幅を広げる量（0..1 の進み具合で） :meth:`AnimatedValue.at` はベジェの t を
#: 1e-7 の誤差で解くので、端のフレームが山の向こう側をわずかに読むことがある
_RANGE_SLACK = 1e-6

#: この先のキーは、値と時刻の和を式で囲まず広めに見る float の端数がフレームの 1e-5 に届く所
_FAR_FRAME = 1 << 36

#: 和を作る時の丸めの誤差の割合 float の刻み（2.2e-16）の数回分
_ROUNDING = 1e-14


@functools.lru_cache(maxsize=1024)
def _eased_range(
    interpolation: Interpolation,
    control_points: tuple[float, float, float, float] | None,
    curve: str,
    low: float,
    high: float,
) -> tuple[float, float]:
    """進み具合 ``low`` から ``high`` までで、この補間が取る値（0 から 1 へ動くとき）の幅

    曲線の形と進み具合の幅ごとに覚える クリップの中に収まる区間は、どれも 0..1 で同じ答え
    x が t について増えないベジェは、実際の値を必ず含む広めの幅（:func:`_loose_bezier_range`）
    """
    if interpolation is Interpolation.HOLD:
        # 呼ぶ所（:meth:`AnimatedValue.bounds`）は右のキーの手前だけを渡すので、ずっと左の値
        # 進み具合では見ない 丸めで 1 になっても、まだ保っている間
        return 0.0, 0.0
    if interpolation is Interpolation.LINEAR:
        return low, high
    mode = _CURVE_MODES.get(interpolation)
    if curve and mode is not None:
        bottom, top = ease_range(curve, mode, low, high)
        return bottom - _RANGE_SLACK, top + _RANGE_SLACK
    if interpolation is Interpolation.BEZIER:
        if control_points is None:
            raise ValueError("BEZIER には control_points が必要")
        x1, y1, x2, y2 = control_points
    else:
        x1, y1, x2, y2 = _EASING_CONTROL_POINTS[interpolation]
    # x が t について増えない（制御点の x が 0..1 の外）と、解き方がどの t を返すか決まらない
    # フレームごとに読むと、長いクリップで手間と持つ量がフレームの数だけ増える
    if not (0.0 <= x1 <= 1.0 and 0.0 <= x2 <= 1.0):
        return _loose_bezier_range(x1, y1, x2, y2)
    return _solved_range(x1, y1, x2, y2, low, high)


@functools.lru_cache(maxsize=1024)
def _solved_times(x1: float, x2: float, low: float, high: float) -> tuple[float, float]:
    """進み具合 ``low`` から ``high`` までで :func:`_solve_bezier_t` が返しうる t の幅

    制御点の x は 0..1 の内 解いた t は 0..1 にあり、x の誤差は :data:`_SOLVED` の内 x(t) は
    0..1 で減らないので、x が ``low - 誤差`` に届かない t と ``high + 誤差`` を越えた t は返らない
    誤差を傾きで割って t へ直すと、x の平らな所（(1, y, 0, y) の真ん中や (0, y, 0, y) の頭）で
    無限になるので、届かない所まで t をずらして確かめる
    """
    error = _SOLVED * 1.01
    first, step = _solve_bezier_t(low, x1, x2), 1e-9
    while first > 0.0 and _bezier_axis(first, x1, x2) >= low - error:
        first, step = max(first - step, 0.0), step * 2.0
    last, step = _solve_bezier_t(high, x1, x2), 1e-9
    while last < 1.0 and _bezier_axis(last, x1, x2) <= high + error:
        last, step = min(last + step, 1.0), step * 2.0
    return first, last


def _solved_range(
    x1: float,
    y1: float,
    x2: float,
    y2: float,
    low: float,
    high: float,
    change: float = 1.0,
    passed: float = 0.0,
) -> tuple[float, float]:
    """``change`` * 補間の値 + ``passed`` * 進み具合 が、``low`` から ``high`` までで取る幅

    読む値は曲線の上の点なので、解きうる t の幅（:func:`_solved_times`）の端と、その中の山と谷で
    囲む 進み具合の幅で囲んで決まった余裕を足す形だと、t の誤差が y の制御点の大きさだけ
    増えて、外へはみ出す 制御点の x は 0..1 の内
    数として扱えない桁なら無限大の幅を返す（狭く見積もらない）
    """
    # 値も進み具合も同じ t の 3 次ベジェなので、和も 3 次ベジェ その傾きが 0 の所だけが山と谷
    p1, p2, last = change * y1 + passed * x1, change * y2 + passed * x2, change + passed
    # 打ち消し合う前の大きさ 丸めの誤差はこの大きさに比例する
    size = abs(change) * max(1.0, abs(y1), abs(y2)) + abs(passed)
    if not all(map(math.isfinite, (p1, p2, last, size))):
        return -math.inf, math.inf
    times = _solved_times(x1, x2, low, high)
    values = [
        change * _bezier_axis(t, y1, y2) + passed * _bezier_axis(t, x1, x2)
        for t in (*times, *_bezier_turns(p1, p2, *times, last=last))
    ]
    # 進み具合は曲線の x ではなく元の数を使うので、その差（解いた時の誤差）も足す
    # 山を探す式は係数の 1e-12 までしか見ない（:func:`_bezier_turns`）
    slack = _RANGE_SLACK * abs(change) + _SOLVED * 1.01 * abs(passed) + 3e-11 * size
    return min(values) - slack, max(values) + slack


def _drifting_segment(
    left: Keyframe, right: Keyframe, low_frame: float, high_frame: float, drift: float
) -> tuple[float, float]:
    """``left`` から ``right`` の間で、値 + ``drift`` * フレーム が取る幅

    直線とベジェは和の山と谷を式から出す 名前の付いた曲線・x が t について増えないベジェ・
    桁外れに遠いキーは、値の幅と時刻の幅を足した広めの幅（狭くは見積もらない）
    """
    ends = (drift * low_frame, drift * high_frame)
    if left.interpolation is Interpolation.HOLD:
        return left.value + min(ends), left.value + max(ends)
    span = right.frame - left.frame
    low, high = (_progress(frame, left.frame, span) for frame in (low_frame, high_frame))
    change = right.value - left.value
    if left.interpolation is Interpolation.LINEAR or left.curve == "linear":
        values = [left.value + change * p + end for p, end in zip((low, high), ends, strict=True)]
        # 値と時刻が打ち消し合うと、間のフレームの丸めが端の丸めの外へ出る
        spare = _ROUNDING * (abs(left.value) + abs(change) + max(map(abs, ends)))
        return min(values) - spare, max(values) + spare
    points = left.control_points
    if left.interpolation is not Interpolation.BEZIER:
        points = None if left.curve else _EASING_CONTROL_POINTS[left.interpolation]
    # 桁外れに遠いキーでは、下の式の足し引きで時刻の桁が落ちる
    far = max(abs(left.frame), abs(right.frame)) > _FAR_FRAME
    if points is not None and not far and 0.0 <= points[0] <= 1.0 and 0.0 <= points[2] <= 1.0:
        origin, passed = left.value + drift * left.frame, drift * span
        bottom, top = _solved_range(*points, low, high, change, passed)
        spare = _ROUNDING * (abs(left.value) + abs(drift * left.frame) + abs(passed))
        return origin + bottom - spare, origin + top + spare
    eased = _eased_range(left.interpolation, left.control_points, left.curve, low, high)
    around = _enclosing([_blend(left.value, right.value, e) for e in eased])
    if not all(map(math.isfinite, around)):
        return -math.inf, math.inf
    spare = _ROUNDING * max(map(abs, (*around, *ends)))
    return min(around) + min(ends) - spare, max(around) + max(ends) + spare


def _loose_bezier_range(x1: float, y1: float, x2: float, y2: float) -> tuple[float, float]:
    """x が t について増えないベジェが、どの進み具合でも取りうる値を必ず含む幅

    解き方（:func:`_solve_bezier_t`）の返す t は、二分法なら 0..1、ニュートン法なら x(t) が
    進み具合（0..1）から 1e-7 の内 どちらも |x(t)| <= 2 の t に入る x(t) は t の 3 次式なので、
    その t は根の上限（Cauchy の式）の内に収まる その幅の y の山と谷と端で囲む 手間は決まった
    数で、区間のフレームの数によらない 囲めない桁なら無限大の幅を返す（狭く見積もらない）
    """
    reach = _bezier_reach(x1, x2)
    if not math.isfinite(reach):
        return -math.inf, math.inf
    ends = (-reach, reach)
    values = [_bezier_axis(t, y1, y2) for t in ends]
    values.extend(_bezier_axis(t, y1, y2) for t in _bezier_turns(y1, y2, *ends))
    if any(math.isnan(value) for value in values):
        return -math.inf, math.inf
    # 丸めの誤差は、いちばん遠い t で打ち消し合う前の項の大きさに比例する
    size = 3.0 * (1.0 + reach) ** 2 * reach * max(1.0, abs(y1), abs(y2))
    slack = _RANGE_SLACK + 1e-11 * size
    return min(values) - slack, max(values) + slack


def _bezier_reach(p1: float, p2: float) -> float:
    """(0, p1, p2, 1) の 3 次ベジェの値の絶対値が 2 以下になる t は、みなこの値の内（1 以上）

    値は A t^3 + B t^2 + C t（A = 1 + 3 p1 - 3 p2、B = 3 p2 - 6 p1、C = 3 p1） 一番高い次の
    0 でない係数で、根の上限 1 + max(|ほかの係数|, 2) / |その係数| を取る 制御点の桁で割って
    から係数を作る（1e308 の制御点で係数が溢れない 根の場所は割っても変わらない）
    """
    scale = max(1.0, abs(p1), abs(p2))
    s1, s2, one = p1 / scale, p2 / scale, 1.0 / scale
    terms = (one + 3.0 * s1 - 3.0 * s2, 3.0 * s2 - 6.0 * s1, 3.0 * s1)
    bound = 2.0 / scale
    for index, lead in enumerate(terms):
        if lead != 0.0:
            rest = max((abs(term) for term in terms[index + 1 :]), default=0.0)
            return max(1.0, 1.0 + max(rest, bound) / abs(lead))
    return math.inf


def _bezier_turns(
    p1: float, p2: float, low: float = 0.0, high: float = 1.0, *, last: float = 1.0
) -> list[float]:
    """(0, p1, p2, ``last``) の 3 次ベジェの傾きが 0 になる ``low``..``high`` の t

    傾きは 3 (a t^2 + b t + c) の形 a = 3 p1 - 3 p2 + ``last``、b = 2 (p2 - 2 p1)、c = p1
    係数は制御点の桁で割ってから作る（根の場所は変わらない） 割らずに作ると、1e308 の制御点で
    a と b が溢れて NaN と無限大になり、山を捨てる
    """
    scale = max(abs(last), abs(p1), abs(p2))
    if scale == 0.0:
        return []
    s1, s2 = p1 / scale, p2 / scale
    a = 3.0 * s1 - 3.0 * s2 + last / scale
    b = 2.0 * (s2 - 2.0 * s1)
    c = s1
    # 制御点はファイルから来るので桁が極端になりうる 一番大きい係数で割ってから解く
    # 割らないと b * b が溢れ、1 と 1e18 のような桁の違う項を足すところで 1 が消える
    scale = max(abs(a), abs(b), abs(c))
    if scale == 0.0 or not math.isfinite(scale):
        return []
    a, b, c = a / scale, b / scale, c / scale
    roots: list[float] = []
    if abs(a) < 1e-12:
        if abs(b) > 1e-12:
            roots.append(-c / b)
    else:
        discriminant = b * b - 4.0 * a * c
        if discriminant >= 0.0:
            # 根の公式をそのまま使うと -b と sqrt が打ち消し合う側の根が 0 に丸まる
            # 符号のそろう側で q を作り、もう 1 つは根の積 c / a から出す
            q = -0.5 * (b + math.copysign(math.sqrt(discriminant), b))
            roots.append(q / a)
            if q != 0.0:
                roots.append(c / q)
    return [t for t in roots if low <= t <= high]


def _bezier_axis_derivative(t: float, p1: float, p2: float) -> float:
    inv = 1.0 - t
    return 3.0 * inv * inv * p1 + 6.0 * inv * t * (p2 - p1) + 3.0 * t * t * (1.0 - p2)


#: エフェクトのパラメータに入りうる値
#: 数値は :class:`AnimatedValue`、それ以外は静的な設定項目
ParamValue = AnimatedValue | bool | int | str | tuple[float, ...]


@dataclass(frozen=True, slots=True)
class Effect:
    """クリップまたはトラックに適用される 1 つのエフェクト

    ``kind`` はエフェクトの種類を示す文字列 ID（例: ``"blur"``、
    ``"aviutl.script:震え@ふるえ"``） レンダラはこれを見て実装を引く
    AviUtl スクリプトも独自エフェクトも同じ器に載せるため、型ではなく ID にしている

    ``fixed`` はクリップが最初から持つ項目（YMM4 の描画・音声の欄にあたる）の印
    外すことと並べ替えることを命令の側で断る 無効にはできる 同じ種類を重ねて
    掛けたいときは、印の無いふつうのエフェクトとして足す
    """

    kind: str
    params: dict[str, ParamValue] = field(default_factory=dict)
    enabled: bool = True
    id: EffectId = field(default_factory=new_effect_id)
    fixed: bool = False

    def with_param(self, name: str, value: ParamValue) -> Effect:
        """パラメータを 1 つ差し替えた新しい :class:`Effect` を返す

        ``replace`` で作る 欄を並べて作り直すと、あとで足した欄（``fixed`` など）を
        書き忘れたときに、値を 1 つ触っただけで印が落ちる
        """
        return replace(self, params={**self.params, name: value})
