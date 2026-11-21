"""시간표 이미지 → 격자(요일 열·시각 선)와 색 블록 찾기 + 글자 인식.

대상: 에브리타임식 격자 시간표 캡처(밝은/어두운 화면), 학교 포털 표(timetable_portal).
EasyOCR의 글자 위치 찾기(CRAFT)는 CPU에서 한 장 8초 넘게 걸려 쓰지 않는다.
격자·블록·글자 줄 위치는 이미지 처리로 찾고, 그 줄들만 인식 모델에 한 번에 넘긴다.
이미지와 결과는 저장하지 않는다(요청 안 메모리에서만 사용).
"""

from __future__ import annotations

import io
import re
import logging
import threading
from dataclasses import dataclass

import numpy as np

from app.core.codes import Weekday
from app.services import timetable_portal
from app.services.timetable_layout import (
    Block, Box, DayColumn, HourMark, RecognizedClass, TextLine, to_classes,
)

logger = logging.getLogger("sai_ai")

MAX_SIDE = 2600          # 이보다 크면 줄여서 읽는다
MIN_SIDE = 1600          # 이보다 작으면 두 배로 키워 읽는다
BLOCK_DIFF = 40          # 배경과 이만큼(0~255) 다르면 블록·글자 픽셀 (격자선은 이보다 옅음)
PASTEL_DIFF = 10         # 연한 파스텔 블록(밝은 테마)도 잡기 위한 낮은 기준
PASTEL_FILL = 0.6        # 열 폭의 이 비율 넘게 연한 색이면 블록 행 (가로 격자선 행은 짧아서 버려짐)
EDGE_ZONE = 0.12         # 열 폭의 양쪽 이 비율 안에 블록 픽셀이 있으면 블록 행
COLOR_SPLIT = 30         # 위아래로 붙은 블록을 색으로 가를 때 색 차이
MIN_BLOCK_PX = 12
MIN_TEXT_CONTRAST = 80   # 인식용 흑백 그림에서 '완전히 검은 글자'로 볼 최소 색 차이
_JUNK = re.compile(r"^[\s{}\[\]|()<>~'`\".,;:]+|[\s{}\[\]|()<>~'`\";:]+$")  # 테두리·잡티가 글자로 읽힌 것


class InvalidImageError(ValueError):
    pass


@dataclass(frozen=True)
class OcrBox:
    box: Box
    text: str
    score: float

    @property
    def cx(self) -> float:
        return (self.box.left + self.box.right) / 2

    @property
    def cy(self) -> float:
        return (self.box.top + self.box.bottom) / 2


# ---------- 이미지 열기 ----------

def decode_image(data: bytes) -> np.ndarray:
    """바이트 → RGB 배열. HEIC도 연다."""
    from PIL import Image, UnidentifiedImageError
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
    except ImportError:  # HEIC만 못 열 뿐 나머지는 동작
        pass
    try:
        img = Image.open(io.BytesIO(data))
        img = img.convert("RGB")
    except (UnidentifiedImageError, OSError, ValueError) as e:
        raise InvalidImageError("이미지로 열 수 없습니다") from e
    scale = MAX_SIDE / max(img.size)
    if max(img.size) < MIN_SIDE:
        scale = 2.0  # 작은 이미지(포털 표 저장본 등)는 키워서 읽어야 글자가 덜 틀림
    if scale != 1:
        img = img.resize((round(img.width * scale), round(img.height * scale)))
    return np.asarray(img)


# ---------- 글자 인식 ----------

_reader = None
_reader_lock = threading.Lock()


def get_reader():
    """EasyOCR 모델은 무거우므로 프로세스당 한 번만 만든다."""
    global _reader
    with _reader_lock:
        if _reader is None:
            import easyocr
            _reader = easyocr.Reader(["ko", "en"], gpu=False, verbose=False)
        return _reader


def clean_canvas(rgb: np.ndarray, areas: list[tuple[Box, np.ndarray]]) -> np.ndarray:
    """인식용 흑백 그림: 각 영역에서 바탕색과 다른 정도를 진하기로 바꿔 '흰 바탕 검은 글자'로 만든다.

    어두운 화면·색 블록 위 흰 글씨를 그대로 넣으면 인식이 크게 떨어진다.
    """
    canvas = np.full(rgb.shape[:2], 255, dtype=np.uint8)
    for area, fill in areas:
        l, t, r, b = int(area.left), int(area.top), int(area.right), int(area.bottom)
        if r <= l or b <= t:
            continue
        d = _diff(rgb[t:b, l:r], fill).astype(float)
        # 긴 블록은 글자가 넓이의 1%도 안 돼 99번째 값이 바탕 잡티 수준이 된다 → 잡티까지 까맣게 칠해짐(근로 → 헌).
        # 글자 대비의 최소값을 둔다.
        peak = max(float(np.percentile(d, 99)), MIN_TEXT_CONTRAST)
        canvas[t:b, l:r] = (255 - np.clip(d * 255 / peak, 0, 255)).astype(np.uint8)
    return canvas


def read_crops(img: np.ndarray, crops: list[Box], allowlist: str | None = None) -> list[OcrBox]:
    """우리가 찾은 글자 줄 상자들을 한 번에 인식한다."""
    if not crops:
        return []
    rgb = img
    hl = [[int(c.left), int(c.right), int(c.top), int(c.bottom)] for c in crops]
    kwargs = {"allowlist": allowlist} if allowlist else {}
    res = get_reader().recognize(rgb, horizontal_list=hl, free_list=[], detail=1, paragraph=False, **kwargs)
    out = []
    pending: list[tuple[int, Box, str]] = []  # 글자 단위로 다시 볼 한글 줄
    for pts, text, score in res:
        xs = [p[0] for p in pts]
        ys = [p[1] for p in pts]
        box = Box(min(xs), min(ys), max(xs), max(ys))
        text = str(text)
        score = float(score)
        if img.ndim == 2 and not allowlist and CHAR_RECHECK and _all_hangul(text.strip()):
            text = text.strip()
            pending.append((len(out), box, text))
        if img.ndim == 2 and text.strip() and set(text) <= ASCII_LINE:
            text = rebuild_ascii_line(img, box, text)
        if img.ndim == 2 and ("1" in text or "7" in text):
            text = fix_one_seven(img, box, text)
        if img.ndim == 2:
            text = fix_missing_i(img, box, text)
        is_pending = bool(pending) and pending[-1][0] == len(out)
        if img.ndim == 2 and not is_pending and any(c in text for c in HANGUL_CONFUSIONS):
            fixed, unchecked = fix_hangul_confusions(img, box, text)
            score = _fixed_score(score, text, fixed, unchecked)
            text = fixed
        out.append(OcrBox(box, text, score))
    if pending:
        out = recheck_chars(img, out, pending)
        for idx, _, _ in pending:  # 글자 재인식 뒤에 획 모양 규칙(밍/망 등)을 적용한다
            o = out[idx]
            if any(c in o.text for c in HANGUL_CONFUSIONS):
                text, unchecked = fix_hangul_confusions(img, o.box, o.text)
                out[idx] = OcrBox(o.box, text, _fixed_score(o.score, o.text, text, unchecked))
    return out


# ---------- 글자 단위 확대 재인식 (11/21) ----------
CHAR_RECHECK = False      # 11/21 시험: 샘플 과목명 114/123 → 104(모든 글자 교체) / 114(헷갈리는 쌍만) 로 나아지지 않아 끔
CHAR_SCALE = 2.0          # 글자 하나를 이만큼 키워서 따로 읽는다
CHAR_MIN_SCORE = 0.5      # 따로 읽은 글자의 점수가 이 이상일 때만 바꾼다
# 글자 하나만 따로 읽으면 오히려 틀리는 글자도 많다(닉→낙, 팅→텅). 그래서 줄 단위 인식이 자주 틀리는
# 것으로 확인된 쌍(줄에서 읽은 글자, 따로 읽은 글자)일 때만 바꾼다.
CHAR_PAIRS = {("기", "미"), ("게", "에"), ("락", "략"), ("올", "을"), ("튼", "톤"), ("런", "턴"), ("컴", "템"),
              ("망", "밍"), ("님", "닝"), ("넉", "닉"), ("늬", "닉"), ("넉", "닉")}


def _all_hangul(text: str) -> bool:
    return bool(text) and all("가" <= c <= "힣" for c in text)


def _syllable_boxes(canvas: np.ndarray, box: Box, n: int) -> list[tuple[int, int, int, int]] | None:
    """한글 줄을 글자 n개로 자른 (x0, x1, y0, y1). 음절 폭이 거의 같아 잉크 폭을 n등분한다."""
    crop = canvas[int(box.top):int(box.bottom), int(box.left):int(box.right)] < 128
    cols = np.flatnonzero(crop.any(axis=0))
    rows = np.flatnonzero(crop.any(axis=1))
    if len(cols) == 0 or n == 0:
        return None
    x0, x1 = cols[0], cols[-1] + 1
    w = (x1 - x0) / n
    bx, by = int(box.left), int(box.top)
    return [(bx + int(x0 + i * w), bx + int(x0 + (i + 1) * w), by + int(rows[0]), by + int(rows[-1]) + 1) for i in range(n)]


def recheck_chars(canvas: np.ndarray, out: list[OcrBox], pending: list[tuple[int, Box, str]]) -> list[OcrBox]:
    """한글 줄의 글자를 하나씩 잘라 키워서 다시 읽고, 줄 단위로 읽은 글자와 다르면 바꾼다.

    줄 단위 인식은 앞뒤 글자의 영향을 받아(언어 모델처럼) 비슷한 글자를 확신하며 틀린다(미→기, 에→게).
    글자 하나만 크게 보여 주면 획 모양만 보고 읽는다. 전부 한 장의 그림에 붙여 한 번에 인식한다.
    """
    import cv2
    tiles, owners = [], []
    for idx, box, text in pending:
        boxes = _syllable_boxes(canvas, box, len(text))
        if not boxes:
            continue
        for ci, (x0, x1, y0, y1) in enumerate(boxes):
            pad = max(2, (y1 - y0) // 6)
            g = canvas[max(y0 - pad, 0):y1 + pad, max(x0 - pad, 0):x1 + pad]
            if g.size == 0:
                continue
            tiles.append(cv2.resize(g, None, fx=CHAR_SCALE, fy=CHAR_SCALE, interpolation=cv2.INTER_CUBIC))
            owners.append((idx, ci))
    if not tiles:
        return out
    h = max(t.shape[0] for t in tiles)
    gap = 20
    mosaic = np.full((h, sum(t.shape[1] + gap for t in tiles)), 255, dtype=np.uint8)
    hl, x = [], 0
    for t in tiles:
        mosaic[:t.shape[0], x:x + t.shape[1]] = t
        hl.append([x, x + t.shape[1], 0, t.shape[0]])
        x += t.shape[1] + gap
    res = get_reader().recognize(mosaic, horizontal_list=hl, free_list=[], detail=1, paragraph=False)
    by_x = sorted(res, key=lambda r: min(p[0] for p in r[0]))
    if len(by_x) != len(owners):
        return out
    texts = {idx: list(out[idx].text) for idx, _, _ in pending}
    for (idx, ci), (_, ch, sc) in zip(owners, by_x):
        ch = str(ch).strip()
        if (len(ch) == 1 and _all_hangul(ch) and float(sc) >= CHAR_MIN_SCORE and ci < len(texts[idx])
                and (texts[idx][ci], ch) in CHAR_PAIRS):
            texts[idx][ci] = ch
    return [OcrBox(o.box, "".join(texts[i]), o.score) if i in texts else o for i, o in enumerate(out)]


# ---------- 자주 헷갈리는 한글 (11/21) ----------
# 인식 모델이 이 앱 글꼴에서 확신하며 틀리는 글자 → 모양으로 확인할 원래 글자와 판단 함수.
# 모두 "모델이 읽은 글자에만 있는 획"이 실제로 있는지 본다. 없으면 원래 글자로 바꾼다.
#   망(ㅏ) vs 밍(ㅣ): 모음 세로 막대 오른쪽에 가로 획이 붙어 있는지
#   넉(ㅓ) vs 닉(ㅣ): 모음 세로 막대 왼쪽 가운데에 가로 획이 있는지
#   님(받침 ㅁ) vs 닝(받침 ㅇ): 받침 테두리 네 모서리에 잉크가 있는지(네모) 없는지(동그라미)
SUSPICIOUS_PENALTY = 0.7
SHAPE_FIXED_SCORE = 0.6   # 획 모양으로 확인해 고친 줄은 모델의 (틀린 글자에 대한) 낮은 점수 대신 최소 이 값


def _fixed_score(score: float, before: str, after: str, unchecked: bool) -> float:
    """모양으로 확인하지 못한 의심 글자가 남으면 낮추고, 모양으로 고쳤으면 최소값을 보장한다."""
    if unchecked:
        return score * SUSPICIOUS_PENALTY
    return max(score, SHAPE_FIXED_SCORE) if after != before else score


def _syllable_parts(ink: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """음절 한 글자 → (초성+모음 윗부분, 받침 아랫부분). 가운데 높이의 빈 가로줄에서 가른다."""
    h = ink.shape[0]
    rows = ink.any(axis=1)
    gaps = [y for y in range(int(h * 0.35), int(h * 0.85)) if not rows[y]]
    cut = gaps[len(gaps) // 2] if gaps else int(h * 0.55)
    return ink[:cut], ink[cut:]


def _vowel_bar(up: np.ndarray) -> tuple[int, int]:
    """윗부분에서 모음 세로 막대의 시작·끝 열 (오른쪽 절반에서 가장 진한 세로줄과 그 굵기)."""
    w = up.shape[1]
    cs = up.sum(axis=0)
    bx = max(range(int(w * 0.45), w), key=lambda x: cs[x])
    thr = 0.6 * cs[bx]
    bs = be = bx
    while bs - 1 >= 0 and cs[bs - 1] >= thr:
        bs -= 1
    while be + 1 < w and cs[be + 1] >= thr:
        be += 1
    return bs, be


def _has_right_tick(ink: np.ndarray) -> bool:   # ㅏ
    up, _ = _syllable_parts(ink)
    bs, be = _vowel_bar(up)
    return (up.shape[1] - be - 1) / max(be - bs + 1, 1) >= 0.5


def _has_left_tick(ink: np.ndarray) -> bool:    # ㅓ
    up, _ = _syllable_parts(ink)
    h, w = up.shape
    bs, _ = _vowel_bar(up)
    mid = up[int(h * 0.3):int(h * 0.7), max(bs - int(w * 0.18), 0):max(bs - 1, 0)]
    return mid.size > 0 and mid.mean() >= 0.2


def _square_final(ink: np.ndarray) -> bool:     # 받침 ㅁ
    _, low = _syllable_parts(ink)
    r = np.flatnonzero(low.any(axis=1))
    c = np.flatnonzero(low.any(axis=0))
    if not len(r) or not len(c):
        return True
    b = low[r[0]:r[-1] + 1, c[0]:c[-1] + 1]
    k = max(2, min(b.shape) // 6)
    return float(np.mean([b[:k, :k].mean(), b[:k, -k:].mean(), b[-k:, :k].mean(), b[-k:, -k:].mean()])) >= 0.35


def _one_right_tick(ink: np.ndarray) -> bool:   # ㅏ(한 획)인지, ㅑ(두 획)가 아닌지
    up, _ = _syllable_parts(ink)
    _, be = _vowel_bar(up)
    right = up[:, be + 2:]
    if right.size == 0:
        return True
    return len(_runs(right.any(axis=1), max_gap=1)) <= 1


def _initial_box(ink: np.ndarray) -> np.ndarray | None:
    """초성 자음 조각: 글자에서 세로 빈 줄로 나뉜 맨 왼쪽 조각(받침 없는 위쪽 부분)."""
    h, _ = ink.shape
    top = ink[: max(int(h * 0.7), 1)]
    runs = _runs(top.any(axis=0))
    if len(runs) < 2:   # 초성과 모음이 붙어 있으면 판단하지 않는다
        return None
    s, e = runs[0]
    part = top[:, s:e]
    r = np.flatnonzero(part.any(axis=1))
    return part[r[0]:r[-1] + 1] if len(r) else None


def _has_hole(b: np.ndarray) -> bool:
    """잉크로 둘러싸인 빈 곳(구멍)이 있는지. ㅇ·ㅁ은 있고 ㄱ은 없다."""
    import cv2
    white = np.pad(~b, 1, constant_values=True).astype(np.uint8)
    n, labels = cv2.connectedComponents(white, connectivity=4)
    outside = labels[0, 0]
    return any(lab != outside and (labels == lab).sum() >= 2 for lab in range(1, n))


def _angular_initial(ink: np.ndarray) -> bool:  # 초성 ㄱ(구멍 없음)인지, ㅇ(구멍 있음)이 아닌지
    b = _initial_box(ink)
    return True if b is None else not _has_hole(b)


def _open_left_side(ink: np.ndarray) -> bool:   # 초성 ㄱ(아래 가로획 없음)인지, ㅁ(아래 가로획 있음)이 아닌지
    # 실제 캡처에서 ㅁ의 왼쪽 세로획이 흐려져 ㄱ처럼 보이는 일이 있어, 아래 가로획으로 가른다
    b = _initial_box(ink)
    if b is None:
        return True
    k = max(2, b.shape[0] // 6)
    return float(b[-k:, :].mean()) < 0.5


def _has_up_tick(ink: np.ndarray) -> bool:      # ㅗ(가로획 위 가운데 짧은 세로획)인지, ㅡ가 아닌지
    h, w = ink.shape
    rows = ink.mean(axis=1)
    band = list(range(int(h * 0.25), int(h * 0.7)))
    if not band:
        return True
    bar = max(band, key=lambda y: rows[y])  # 가운데 높이에서 가장 넓은 가로줄 = 모음 가로획
    if rows[bar] < 0.6:
        return True
    top = bar
    while top - 1 >= 0 and rows[top - 1] >= 0.6 * rows[bar]:
        top -= 1
    # ㅗ의 짧은 세로획은 가로획에 붙어 있고, ㅡ 위의 ㅇ은 빈 줄을 두고 떨어져 있다.
    # 가로획 바로 위 두 줄의 가운데에 잉크가 붙어 있는지 본다.
    cx = slice(int(w * 0.4), int(w * 0.6))
    above = ink[max(top - 2, 0):top, cx]
    return above.size > 0 and bool(above.all(axis=0).any())


# 읽은 글자: (바꿀 글자, "정말 읽은 글자가 맞는지" 판단)
HANGUL_CONFUSIONS = {
    "망": ("밍", _has_right_tick),
    "넉": ("닉", _has_left_tick),
    "님": ("닝", _square_final),
    "락": ("략", _one_right_tick),     # 전략 → 전락 (11/21)
    "게": ("에", _angular_initial),    # 에이전트 → 게이전트
    "기": ("미", _open_left_side),     # 미래관 → 기래관
    "올": ("을", _has_up_tick),        # 영향을 → 영향올
    "튼": ("톤", lambda g: not _has_up_tick(g)),  # 캡스톤 → 캡스튼 (반대 방향: ㅗ를 ㅡ로 읽음)
}


def fix_hangul_confusions(canvas: np.ndarray, box: Box, text: str) -> tuple[str, bool]:
    """의심 글자(망·넉·님)를 글자 모양으로 확인해, 그 획이 없으면 원래 글자(밍·닉·닝)로 바꾼다.

    줄이 한글로만 되어 있을 때만 한다. 한글 음절은 폭이 거의 같아서 줄 폭을 글자 수로 나눠 자른다.
    반환: (고친 글자, 확인 못 한 의심 글자가 남았는지)
    """
    # 앞쪽 한글 부분만 본다. 뒤에 숫자·기호가 붙은 줄("미래관607")은 그 조각들을 끝에서 떼고 본다.
    n_kor = next((i for i, c in enumerate(text) if not ("가" <= c <= "힣")), len(text))
    rest = text[n_kor:]
    if n_kor == 0 or (rest and not set(rest) <= ASCII_LINE):
        return text, True
    chars = list(text[:n_kor])
    crop = canvas[int(box.top):int(box.bottom), int(box.left):int(box.right)] < 128
    cols = np.flatnonzero(crop.any(axis=0))
    rows = np.flatnonzero(crop.any(axis=1))
    if len(cols) == 0:
        return text, True
    x0, x1 = cols[0], cols[-1] + 1
    n_tail = len(rest.replace(" ", ""))
    if n_tail:
        runs = _runs(crop.any(axis=0))
        if len(runs) <= n_tail:
            return text, True
        x1 = runs[-n_tail][0]
    w = (x1 - x0) / len(chars)
    unchecked = False
    for i, c in enumerate(chars):
        if c not in HANGUL_CONFUSIONS:
            continue
        g = crop[rows[0]:rows[-1] + 1, int(x0 + i * w):int(x0 + (i + 1) * w)]
        gc = np.flatnonzero(g.any(axis=0))
        gr = np.flatnonzero(g.any(axis=1))
        if len(gc) < 4 or len(gr) < 8:
            unchecked = True
            continue
        g = g[gr[0]:gr[-1] + 1, gc[0]:gc[-1] + 1]
        alt, has_stroke = HANGUL_CONFUSIONS[c]
        if not has_stroke(g):
            chars[i] = alt
    return "".join(chars) + rest, unchecked


ASCII_LINE = set("0123456789,-_ ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz")


def _glyph_boxes(crop: np.ndarray) -> list[tuple[int, int, int, int]]:
    """세로 빈 줄로 나눈 글자 조각들의 (시작 x, 끝 x, 위 y, 높이)."""
    out = []
    for s, e in _runs(crop.any(axis=0)):
        r = np.flatnonzero(crop[:, s:e].any(axis=1))
        out.append((s, e, int(r[0]), int(r[-1] - r[0] + 1)))
    return out


def rebuild_ascii_line(canvas: np.ndarray, box: Box, text: str) -> str:
    """숫자·영문·기호만 있는 줄(강의실)을 글자 모양으로 다시 짠다 (11/21).

    모델이 쉼표를 빼먹거나(19-110,11 → 19-11011) 공백으로 읽는(19-112 13) 문제를 고친다.
    키 큰 조각 = 숫자·영문(순서대로 모델이 읽은 글자를 씀, 1·7은 폭으로 다시 판단),
    키 작은 조각: 납작하고 가운데 높이 = '-', 납작하고 바닥에 넓게 = '_', 그 밖(작은 점·꼬리) = ','.
    키 큰 조각 수가 모델이 읽은 숫자·영문 수와 같을 때만 고친다.
    """
    crop = canvas[int(box.top):int(box.bottom), int(box.left):int(box.right)] < 128
    if crop.size == 0:
        return text
    glyphs = _glyph_boxes(crop)
    if not glyphs:
        return text
    ink_top = min(g[2] for g in glyphs)
    ink_h = max(g[2] + g[3] for g in glyphs) - ink_top
    alnum = [c for c in text if c.isalnum()]
    tall = [g for g in glyphs if g[3] >= 0.6 * ink_h]
    if not alnum or len(tall) != len(alnum):
        return text
    out, it = [], iter(alnum)
    for s, e, y, h in glyphs:
        rel = (y - ink_top) / max(ink_h, 1)
        if h >= 0.6 * ink_h:
            c = next(it)
            if c in "17":
                c = "1" if (e - s) / h < ONE_RATIO else "7"
            out.append(c)
        else:
            w = e - s
            flat = w / max(h, 1) >= 1.5
            if flat and rel < 0.75:
                out.append("-")                      # 가운데 높이의 납작한 가로획
            elif flat and w >= 0.4 * ink_h:
                out.append("_")                      # 바닥의 넓은 가로획
            else:
                out.append(",")                      # 바닥의 작은 점·꼬리
    rebuilt = "".join(out)
    # 글자가 붙어 한 조각이 되면(4와 - 등) 기호가 빠질 수 있다. 모델이 읽은 기호를 잃게 되면 고치지 않는다.
    if any(rebuilt.count(sym) < text.count(sym) for sym in ",-_"):
        return text
    return rebuilt


def fix_missing_i(canvas: np.ndarray, box: Box, text: str) -> str:
    """영문 대문자로 끝나는 줄 끝의 가는 세로 막대(I)를 모델이 빼먹는다(AI → A). 있으면 붙인다."""
    if not text or not ("A" <= text[-1] <= "Z") or text[-1] == "I":
        return text
    crop = canvas[int(box.top):int(box.bottom), int(box.left):int(box.right)] < 128
    glyphs = _glyph_boxes(crop) if crop.size else []
    if len(glyphs) < 2:
        return text
    ink_h = max(g[2] + g[3] for g in glyphs) - min(g[2] for g in glyphs)
    s, e, _, h = glyphs[-1]
    ps, pe, _, ph = glyphs[-2]
    thin_last = (e - s) / max(h, 1) < 0.3 and h >= 0.6 * ink_h
    wide_prev = (pe - ps) / max(ph, 1) >= 0.5
    return text + "I" if thin_last and wide_prev else text


ONE_RATIO = 0.52  # 글자 폭/높이가 이보다 좁으면 1, 넓으면 7


def fix_one_seven(canvas: np.ndarray, box: Box, text: str) -> str:
    """인식 모델이 이 앱 글꼴의 1을 7로 자주 읽는다(19-110,11 → 19-770,77).

    흰 바탕 검은 글자 그림에서 글자 사이 빈 세로줄로 글자를 나눠, 글자 수가 읽은 글자 수와
    같을 때만 1·7 자리의 폭/높이로 다시 정한다. 1은 좁고(약 0.35) 7은 넓다(약 0.65).
    """
    crop = canvas[int(box.top):int(box.bottom), int(box.left):int(box.right)] < 128
    if crop.size == 0:
        return text
    glyphs = _runs(crop.any(axis=0))
    chars = [c for c in text if not c.isspace()]

    def decide(c: str, run: tuple[int, int]) -> str:
        if c not in "17":
            return c
        s, e = run
        rows = np.flatnonzero(crop[:, s:e].any(axis=1))
        h = rows[-1] - rows[0] + 1 if len(rows) else 0
        return ("1" if (e - s) / h < ONE_RATIO else "7") if h >= 8 else c

    if len(glyphs) == len(chars):
        fixed = [decide(c, g) for c, g in zip(chars, glyphs)]
    else:
        # 한글(나 = ㄴ+ㅏ)은 세로 빈 줄로 둘 이상 나뉘어 글자 수가 어긋난다.
        # 앞뒤의 숫자·기호 부분만 끝에서부터 맞춰 고친다 ("37-나601"의 601, "19-…"의 19)
        ascii_set = set("0123456789,-_")
        n_pre = next((i for i, c in enumerate(chars) if c not in ascii_set), len(chars))
        n_suf = next((i for i, c in enumerate(reversed(chars)) if c not in ascii_set), len(chars))
        fixed = list(chars)
        if n_pre + n_suf <= len(glyphs):
            for i in range(n_pre):
                fixed[i] = decide(chars[i], glyphs[i])
            for i in range(1, n_suf + 1):
                fixed[-i] = decide(chars[-i], glyphs[-i])
    it = iter(fixed)
    return "".join(next(it) if not ch.isspace() else ch for ch in text)


# ---------- 격자 ----------

def _diff(rgb: np.ndarray, color: np.ndarray) -> np.ndarray:
    return np.abs(rgb.astype(np.int16) - np.asarray(color).astype(np.int16)).max(axis=2)


def _peaks(counts: np.ndarray, min_count: float, merge: int = 4) -> list[int]:
    out: list[int] = []
    group: list[int] = []
    for i in np.flatnonzero(counts >= min_count):
        if group and i - group[-1] > merge:
            out.append(max(group, key=lambda j: counts[j]))
            group = []
        group.append(int(i))
    if group:
        out.append(max(group, key=lambda j: counts[j]))
    return out


def find_grid(rgb: np.ndarray, bg: np.ndarray) -> tuple[list[DayColumn], Box, tuple[int, int]]:
    """세로 격자선 → (요일 열, 시각 라벨 띠, 격자 위·아래 y).

    격자선은 배경보다 조금 다른 가는 선이라, 좌우 3px보다 조금 진한 픽셀(능선)을 세로로 센다.
    간격이 같은 선 사이가 요일 열이고, 그 왼쪽의 좁은 칸이 시각 라벨 띠.
    첫 열은 월요일로 본다(에브리타임은 월~금 고정, 토·일은 수업이 있을 때만 뒤에 붙음).
    """
    d = _diff(rgb, bg)
    h, w = d.shape
    ridge = np.zeros_like(d, dtype=bool)
    mid = d[:, 3:-3]
    lft, rgt = mid - d[:, :-6], mid - d[:, 6:]
    # 선은 양옆보다 진하거나(빈 칸 사이) 옅다(블록 사이). 어느 쪽이든 양옆과 같은 방향으로 3 이상 차이
    ridge[:, 3:-3] = (((lft >= 3) & (rgt >= 3)) | ((lft <= -3) & (rgt <= -3))) & (mid < 120)
    xs = _peaks(ridge.sum(axis=0), 0.2 * h)
    if len(xs) < 3:
        raise InvalidImageError("시간표 격자를 찾지 못했습니다")
    gaps = np.diff(xs)
    big = gaps[gaps > 0.08 * w]
    if len(big) == 0:
        raise InvalidImageError("시간표 격자를 찾지 못했습니다")
    col_w = float(np.median(big))
    best: list[int] = []
    run = [0]
    for i, g in enumerate(gaps):  # 같은 간격(±12%)이 가장 길게 이어지는 선들 = 요일 열 경계
        run = run + [i + 1] if abs(g - col_w) <= 0.12 * col_w else [i + 1]
        if len(run) > len(best):
            best = list(run)
    if not 2 <= len(best) <= 8:
        raise InvalidImageError("요일 열을 찾지 못했습니다")
    lines = [xs[i] for i in best]
    # 맨 오른쪽 열이 블록으로 거의 덮이면 바깥 테두리 선이 약해 빠진다.
    # 격자는 좌우 여백이 비슷하므로, 오른쪽에 한 열이 더 들어갈 자리가 있으면 채운다.
    left_margin = next((x for x in xs if x < lines[0] - 5), lines[0] - col_w * 0.4)
    while len(lines) < 8 and lines[-1] + 0.85 * col_w <= w - left_margin:
        lines.append(int(round(lines[-1] + col_w)))
    days = list(Weekday)
    cols = [DayColumn(days[i], float(lines[i]), float(lines[i + 1])) for i in range(len(lines) - 1)]
    # 격자 위·아래: 열 경계선 능선이 촘촘한 y 범위
    on_lines = ridge[:, lines].any(axis=1).astype(float)
    dense = np.convolve(on_lines, np.ones(41) / 41, mode="same") > 0.5
    ys = np.flatnonzero(dense)
    if len(ys) == 0:
        raise InvalidImageError("시간표 격자를 찾지 못했습니다")
    top, bottom = int(ys[0]), int(ys[-1])
    left_lines = [x for x in xs if x < lines[0] - 5]
    label_left = left_lines[-1] if left_lines else max(lines[0] - int(col_w * 0.4), 0)
    strip = Box(float(label_left) + 2, float(top), float(lines[0]) - 2, float(bottom))
    return cols, strip, (top, bottom)


def text_bands(rgb: np.ndarray, area: Box, fill: np.ndarray, min_h: int = 8,
               thresh: int = 60, gap: int = 3) -> list[Box]:
    """area 안에서 fill 색과 크게 다른 픽셀(글자)이 있는 가로 띠 → 글자 줄 상자."""
    l, t, r, b = int(area.left), int(area.top), int(area.right), int(area.bottom)
    if r - l < 4 or b - t < 4:
        return []
    m = _diff(rgb[t:b, l:r], fill) > thresh
    out = []
    for s, e in _runs(m.any(axis=1), max_gap=gap):
        if e - s < min_h:
            continue
        cols = np.flatnonzero(m[s:e].any(axis=0))
        pad = 3
        out.append(Box(l + max(cols[0] - pad, 0), t + max(s - pad, 0),
                       l + min(cols[-1] + pad, r - l), t + min(e + pad, b - t)))
    return out


def find_hour_labels(labels: list[tuple[str, float]]) -> list[tuple[int, float]]:
    """시각 라벨 (읽은 글자, 중심 y) → [(24시간 시각, 중심 y)].

    라벨은 같은 간격으로 한 시간씩 늘어난다. OCR이 몇 개를 틀려도(10→70) 되도록,
    간격으로 각 라벨의 순번을 정하고 '첫 시각'을 다수결로 고른다. 12시간 표기(12 다음 1)도 여기서 풀린다.
    """
    cand = sorted(((int(t), y) for t, y in ((t.strip(), y) for t, y in labels)
                   if t.isdigit() and len(t) <= 2), key=lambda x: x[1])
    if len(cand) < 2:
        raise InvalidImageError("시각 라벨을 찾지 못했습니다")
    gaps = np.diff([y for _, y in cand])
    gaps = gaps[gaps > 10]
    if len(gaps) == 0:
        raise InvalidImageError("시각 라벨을 찾지 못했습니다")
    hour_px = float(np.min(gaps[gaps > 0.6 * np.median(gaps)]))
    y0 = cand[0][1]
    ks = [int(round((y - y0) / hour_px)) for _, y in cand]
    votes: dict[int, int] = {}
    for (v, _), k in zip(cand, ks):
        for c in (v, v + 12):
            start = c - k
            if 0 <= start <= 23 and c <= 24:
                votes[start] = votes.get(start, 0) + 1
    if not votes:
        raise InvalidImageError("시각 라벨을 찾지 못했습니다")
    start = max(votes, key=lambda hh: (votes[hh], -abs(hh - 9)))
    if votes[start] < 2:
        raise InvalidImageError("시각 라벨이 맞지 않습니다")
    out, seen = [], set()
    for (v, y), k in zip(cand, ks):
        hh = start + k
        if hh <= 24 and k not in seen and (v == hh or v + 12 == hh):
            seen.add(k)
            out.append((hh, y))
    if len(out) < 2:
        raise InvalidImageError("시각 라벨이 맞지 않습니다")
    return out


def hour_marks(rgb: np.ndarray, labels: list[tuple[int, float]], cols: list[DayColumn], bg: np.ndarray) -> list[HourMark]:
    """라벨 중심에서 시각 선(칸 위쪽 선)까지의 거리를 가로 격자선으로 찾는다.

    앱마다 라벨이 칸 위쪽에 붙기도(에브리타임) 칸 가운데 있기도 해서, 라벨 한 칸 안에서
    가로 격자선과 가장 잘 겹치는 위치를 고른다.
    """
    hours = np.array([hh * 60 for hh, _ in labels], dtype=float)
    ys = np.array([y for _, y in labels], dtype=float)
    a, _ = np.polyfit(hours, ys, 1)
    hour_px = a * 60
    x0, x1 = int(cols[0].left), int(cols[-1].right)
    diff = _diff(rgb[:, x0:x1], bg)
    line = ((diff > 6) & (diff < 120)).mean(axis=1)  # 블록(진한 색)은 빼고 옅은 선만
    best_d, best_score = 0, -1.0
    for dd in range(-int(hour_px * 0.75), int(hour_px * 0.25) + 1):
        score = 0.0
        for y in ys:
            yy = int(round(y + dd))
            if 2 <= yy < len(line) - 2:
                score += line[yy - 2:yy + 3].max()
        if score > best_score:
            best_d, best_score = dd, score
    return [HourMark(int(hh // 60), float(y + best_d)) for hh, y in zip(hours, ys)]


# ---------- 블록 ----------

def find_blocks(rgb: np.ndarray, cols: list[DayColumn], marks: list[HourMark], bg: np.ndarray,
                bottom_limit: int) -> list[Box]:
    top = int(max(marks[0].y - 2, 0))
    bottom = int(min(bottom_limit, rgb.shape[0]))
    d = _diff(rgb, bg)
    diff = d > BLOCK_DIFF
    soft = d > PASTEL_DIFF
    out: list[Box] = []
    for col in cols:
        w = col.right - col.left
        l, r = int(col.left) + 2, int(col.right) - 2  # 격자선 바로 안쪽부터 (테두리만 있는 블록의 선을 놓치지 않게)
        zone = max(int(w * EDGE_ZONE), 3)
        sub = diff[top:bottom, l:r]
        # 진한 블록·테두리 블록: 양쪽 가장자리에 진한 픽셀 / 파스텔 블록: 열 폭 대부분이 연하게라도 다름
        is_block = (sub[:, :zone].any(axis=1) & sub[:, -zone:].any(axis=1)) | (
            soft[top:bottom, l:r].mean(axis=1) > PASTEL_FILL)
        colors = _edge_colors(rgb[top:bottom, l:r], 3)
        for s, e in _runs(is_block, max_gap=6):
            for s2, e2 in _split_by_color(colors, s, e):
                if e2 - s2 >= MIN_BLOCK_PX:
                    out.append(Box(col.left, top + s2, col.right, top + e2))
    return _remove_inset(out, marks)


def _remove_inset(blocks: list[Box], marks: list[HourMark]) -> list[Box]:
    """블록을 격자선보다 몇 px 안쪽에 그리는 앱(밝은 화면 둥근 블록)의 여백을 걷어낸다.

    대부분의 블록 위끝이 시각 선 바로 아래, 아래끝이 바로 위에 일정하게 떨어져 있으면
    그 간격(중앙값)만큼 늘린다. 실제로 20분에 시작하는 블록처럼 드문 것은 중앙값에 영향이 없다.
    """
    if len(blocks) < 2 or len(marks) < 2:
        return blocks
    hour_px = (marks[-1].y - marks[0].y) / max(marks[-1].hour - marks[0].hour, 1)
    y0 = marks[0].y
    limit = 0.2 * hour_px

    def gaps(vals: list[float], sign: int) -> float:
        g = [((sign * (v - y0)) % hour_px) for v in vals]
        near = [x for x in g if x <= limit]
        return float(np.median(near)) if len(near) * 2 >= len(vals) else 0.0

    top_gap = gaps([b.top for b in blocks], 1)
    bottom_gap = gaps([b.bottom for b in blocks], -1)
    return [Box(b.left, b.top - top_gap, b.right, b.bottom + bottom_gap) for b in blocks]


def _edge_colors(rgb: np.ndarray, zone: int) -> np.ndarray:
    """행마다 양쪽 가장자리 띠의 색(중앙값). 글자는 안쪽에 있어 블록 바탕·테두리 색이 잡힌다."""
    edge = np.concatenate([rgb[:, :zone], rgb[:, -zone:]], axis=1)
    return np.median(edge, axis=1)


def _runs(flags: np.ndarray, max_gap: int = 0) -> list[tuple[int, int]]:
    flags = np.asarray(flags).copy()
    if max_gap:
        idx = np.flatnonzero(flags)
        for a, b in zip(idx[:-1], idx[1:]):
            if 1 < b - a <= max_gap + 1:
                flags[a:b] = True
    runs, start = [], None
    for i, f in enumerate(flags):
        if f and start is None:
            start = i
        elif not f and start is not None:
            runs.append((start, i))
            start = None
    if start is not None:
        runs.append((start, len(flags)))
    return runs


def _split_by_color(colors: np.ndarray, s: int, e: int, hold: int = 4) -> list[tuple[int, int]]:
    """색이 크게 바뀌어 hold행 이상 이어지면 그 자리에서 자른다(위아래로 붙은 블록)."""
    parts, start = [], s
    ref = np.median(colors[s:min(s + 6, e)], axis=0)
    y = s + 1
    while y < e:
        if np.abs(colors[y] - ref).max() > COLOR_SPLIT:
            seg = colors[y:min(y + hold, e)]
            if len(seg) == hold and (np.abs(seg - ref).max(axis=1) > COLOR_SPLIT).all():
                parts.append((start, y))
                start = y
                ref = np.median(colors[y:min(y + 6, e)], axis=0)
                y += hold
                continue
        y += 1
    parts.append((start, e))
    return parts


def _ink_height(canvas: np.ndarray, box: Box) -> float:
    """글자 줄의 실제 잉크 높이(위아래 여백 제외). 과목명(큰 굵은 글자)과 메모·강의실(작은 글자)을 가를 때 쓴다."""
    crop = canvas[int(box.top):int(box.bottom), int(box.left):int(box.right)] < 128
    rows = np.flatnonzero(crop.any(axis=1)) if crop.size else []
    return float(rows[-1] - rows[0] + 1) if len(rows) else float(box.bottom - box.top)


def block_inner(rgb: np.ndarray, block: Box) -> tuple[Box, np.ndarray]:
    """블록 안쪽 글자 영역과 바탕색(테두리만 있는 블록이면 배경색)."""
    w = block.right - block.left
    inset_x = max(int(w * 0.06), 4)
    inset_y = 10  # 둥근 테두리 모서리가 글자 줄로 잡히지 않게
    inner = Box(block.left + inset_x, block.top + inset_y, block.right - inset_x, block.bottom - inset_y)
    edge = rgb[int(block.top) + 5:int(block.bottom) - 3, int(block.left) + 2:int(block.left) + inset_x]
    fill = np.median(edge.reshape(-1, 3), axis=0) if edge.size else np.zeros(3)
    return inner, fill


# ---------- 전체 ----------

def recognize(data: bytes) -> list[RecognizedClass]:
    rgb = decode_image(data)
    # 학교 포털 표(검은 선)면 그 형식으로 읽는다
    if timetable_portal.find_table(rgb) is not None:
        return timetable_portal.recognize_table(rgb, read_crops, clean_canvas, text_bands)
    bg = np.median(rgb.reshape(-1, 3), axis=0)
    try:
        cols, strip, (top, bottom) = find_grid(rgb, bg)
        label_boxes = text_bands(rgb, strip, bg, min_h=6, thresh=40)
        label_reads = read_crops(clean_canvas(rgb, [(strip, bg)]), label_boxes, allowlist="0123456789")
        labels = find_hour_labels([(o.text, o.cy) for o in label_reads])
    except InvalidImageError as e:
        # 시간표가 아닌 이미지: 오류가 아니라 빈 결과
        logger.info("timetable grid not found: %s", e)
        return []
    marks = hour_marks(rgb, labels, cols, bg)
    hour_px = (marks[-1].y - marks[0].y) / max(marks[-1].hour - marks[0].hour, 1)
    # 마지막 시각 칸 아래(검색창·하단 메뉴)는 격자가 아니다
    block_boxes = find_blocks(rgb, cols, marks, bg, min(bottom, int(marks[-1].y + hour_px * 1.05)))
    inners = [block_inner(rgb, b) for b in block_boxes]
    line_boxes = [lb for inner, fill in inners for lb in text_bands(rgb, inner, fill)]
    canvas = clean_canvas(rgb, inners)
    reads = read_crops(canvas, line_boxes)
    blocks = []
    for b in block_boxes:
        inside = sorted((o for o in reads if b.left <= o.cx < b.right and b.top <= o.cy < b.bottom),
                        key=lambda o: o.box.top)
        blocks.append(Block(b, [TextLine(_JUNK.sub("", o.text), o.score, _ink_height(canvas, o.box)) for o in inside]))
    return to_classes(blocks, cols, marks)
