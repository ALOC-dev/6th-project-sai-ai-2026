"""시간표 인식의 후처리 (OCR 엔진과 무관한 순수 함수).

엔진이 넘겨주는 것: 요일 열 위치, 시각 라벨 위치, 색 블록 위치와 블록 안 글자 줄.
여기서 하는 것: 블록 → 요일·시작·끝 시각, 글자 줄 → 과목명·강의실, 강의실 번호 → 건물명.
이미지·결과는 저장하지 않는다.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.core.codes import Weekday

# BE CampusBuildings와 같은 캠퍼스 공식 건물 번호표. 강의실 표기 "19-B102"의 앞 번호.
BUILDING_NAME_BY_NUMBER: dict[str, str] = {
    "1": "전농관", "3": "건설공학관", "4": "창공관", "5": "인문학관", "6": "배봉관",
    "7": "대학본부", "8": "자연과학관", "10": "경농관", "11": "창의혁신관", "12": "학생회관",
    "13": "시대인재관", "14": "과학기술관", "15": "21세기관", "16": "조형관", "18": "자작마루",
    "19": "정보기술관", "20": "법학관", "21": "중앙도서관", "22": "생활관", "23": "건축구조실험동",
    "24": "토목구조실험동", "25": "미디어관", "27": "대강당", "28": "운동장", "29": "박물관",
    "32": "웰니스센터", "33": "미래관", "34": "국제학사", "35": "음악관", "36": "어린이집",
    "37": "100주년 기념관", "38": "스마트연구동", "39": "시대융합관", "41": "실외테니스장",
    "81": "자동화온실",
}

TIME_STEP_MINUTES = 5
QUARTER = 30
QUARTER_PULL = 7
MIN_CLASS_MINUTES = 20  # 이보다 짧은 블록은 잡음으로 본다

# 강의실 줄의 시작: "19-326,27", "37-나601", "19_정보기술관 326,27호" (건물 번호 + - 또는 _)
_ROOM_NUMBER_START = re.compile(r"^\s*(\d{1,2})\s*[-_]")
# 건물 이름으로 시작: "미래관607", "정보기술관 B102"
_ROOM_NAME_START = re.compile(r"^\s*([가-힣0-9]+?(?:관|동|센터))\s*[A-Za-z가-힣]?\d")
_ELLIPSIS = re.compile(r"\s*[.…]+\s*$")  # 과목명은 마침표로 끝나지 않으므로 끝의 점은 잘림 표시
SMALL_TEXT_RATIO = 0.8  # 블록 안 가장 큰 글자의 80% 미만이면 과목명이 아닌 보조 줄(강의실·메모)
TRUNCATED_PENALTY = 0.7


@dataclass(frozen=True)
class Box:
    left: float
    top: float
    right: float
    bottom: float

    @property
    def center_x(self) -> float:
        return (self.left + self.right) / 2


@dataclass(frozen=True)
class DayColumn:
    day: Weekday
    left: float
    right: float


@dataclass(frozen=True)
class HourMark:
    """시각 라벨(예: 9, 10, 13)의 y 위치 = 그 시각 칸의 위쪽 선."""
    hour: int
    y: float


@dataclass(frozen=True)
class TextLine:
    text: str
    score: float  # 0~1, 엔진의 글자 인식 점수
    height: float = 0.0  # 글자 상자 높이(px). 과목명(큰 글자)과 강의실(작은 글자)을 가르는 데 씀


@dataclass(frozen=True)
class Block:
    box: Box
    lines: list[TextLine] = field(default_factory=list)


@dataclass(frozen=True)
class RecognizedClass:
    course_name: str
    day_of_week: Weekday
    start_minutes: int
    end_minutes: int
    building_name: str | None
    room: str | None
    confidence: float


def parse_room(text: str) -> tuple[str | None, str | None]:
    """보조 줄 → (건물명|None, 강의실|None). 건물을 알아볼 수 없고 숫자도 없으면 메모로 보고 둘 다 None."""
    raw = text.strip()
    m = _ROOM_NUMBER_START.match(raw)
    if m:
        return BUILDING_NAME_BY_NUMBER.get(m.group(1)), raw
    m = _ROOM_NAME_START.match(raw)
    if m:
        return m.group(1), raw
    if re.search(r"\d", raw):
        return None, raw
    return None, None


def _is_room_start(text: str) -> bool:
    return bool(_ROOM_NUMBER_START.match(text) or _ROOM_NAME_START.match(text))


def _name_cut(lines: list[TextLine]) -> tuple[list[TextLine], int]:
    """빈 줄을 뺀 줄 목록과, 과목명 줄이 끝나는 위치(그 뒤는 강의실·메모 줄)."""
    kept = [ln for ln in lines if ln.text.strip()]
    if not kept:
        return kept, 0
    tallest = max(ln.height for ln in kept)
    for i, ln in enumerate(kept):
        if i == 0:
            continue
        small = tallest > 0 and ln.height < SMALL_TEXT_RATIO * tallest
        if small or _is_room_start(ln.text):
            return kept, i
    return kept, len(kept)


# 인식 모델이 자주 틀리게 읽는 글자 → 원래 글자일 가능성이 큰 것 (11/20 원기님: 닝→님, 밍→망, 닉→넉)
# 실제 과목명에도 나올 수 있는 글자라 빼지 않고 신뢰도만 낮춘다.
SUSPICIOUS_SYLLABLES = {"님": "닝", "망": "밍", "넉": "닉"}
SUSPICIOUS_PENALTY = 0.7

ROOM_SCORE_FLOOR = 0.5  # 형식이 맞는 강의실 줄의 점수 하한 (0.5 + 0.5 × 원래 점수)


def block_confidence(lines: list[TextLine], truncated: bool = False) -> float:
    """수업 하나의 신뢰도 0~1.

    - 과목명 줄: OCR 점수의 최솟값 (글자를 틀리게 읽으면 여기서 낮게 나온다)
    - 강의실 줄: 숫자·쉼표 줄은 맞게 읽어도 모델 점수가 0.3~0.8로 낮게 나온다.
      건물 번호(또는 건물 이름)로 시작하는 정상 형식이면 0.5 + 0.5 × 점수로 올려 준다.
      형식이 안 맞으면 원래 점수. 메모 줄("버팀")은 넣지 않는다.
    - 둘 중 낮은 값. 잘린 과목명이면 × 0.7
    - 과목명에 자주 틀리는 글자(님·망·넉)가 있으면 × 0.7 (모델이 확신하며 틀리는 경우라 점수에 안 드러남)
    """
    kept, cut = _name_cut(lines)
    if not kept or cut == 0:
        return 0.0
    conf = min(ln.score for ln in kept[:cut])
    aux = kept[cut:]
    if aux:
        building, room = parse_room("".join(ln.text.strip() for ln in aux))
        if room is not None:
            raw = min(ln.score for ln in aux)
            room_conf = ROOM_SCORE_FLOOR + (1 - ROOM_SCORE_FLOOR) * raw if building else raw
            conf = min(conf, room_conf)
    if truncated:
        conf *= TRUNCATED_PENALTY
    name = "".join(ln.text for ln in kept[:cut])
    if any(ch in name for ch in SUSPICIOUS_SYLLABLES):
        conf *= SUSPICIOUS_PENALTY
    return round(conf, 2)


def split_block_text(lines: list[TextLine]) -> tuple[str | None, str | None, str | None, bool]:
    """블록 글자 줄(위→아래) → (과목명, 건물명, 강의실, 과목명이 잘렸는지).

    과목명은 위쪽의 큰 글자 줄들. 작은 글자 줄이나 강의실 모양 줄부터는 보조 줄로 본다.
    한글 과목명은 블록 폭에서 줄이 끊기므로 공백 없이 붙인다 (BE도 공백을 지우고 비교).
    """
    kept, cut = _name_cut(lines)
    if not kept:
        return None, None, None, False
    name = "".join(ln.text.strip() for ln in kept[:cut])
    truncated = bool(_ELLIPSIS.search(name))
    name = _ELLIPSIS.sub("", name).strip() or None
    building, room = (None, None)
    if cut < len(kept):
        building, room = parse_room("".join(ln.text.strip() for ln in kept[cut:]))
    return name, building, room, truncated


def _hour_fit(marks: list[HourMark]) -> tuple[float, float]:
    """y = a × 분 + b 최소제곱. 라벨 2개 이상 필요."""
    if len(marks) < 2:
        raise ValueError("시각 라벨이 2개 이상 필요합니다")
    xs = [m.hour * 60 for m in marks]
    ys = [m.y for m in marks]
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    var = sum((x - mx) ** 2 for x in xs)
    if var == 0:
        raise ValueError("서로 다른 시각 라벨이 필요합니다")
    a = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / var
    if a <= 0:
        raise ValueError("시각 라벨 순서가 맞지 않습니다")
    return a, my - a * mx


def _snap(minutes: float) -> int:
    """5분 단위로 맞추되, 30분 단위(정각·30분)에서 7분 이내면 그쪽으로 붙인다.

    블록이 격자선 안쪽으로 몇 px 들어가 그려지는 앱이 있어 14:05, 16:55처럼 어긋나기 때문.
    """
    m = round(minutes / TIME_STEP_MINUTES) * TIME_STEP_MINUTES
    q = round(minutes / QUARTER) * QUARTER
    return int(q if abs(minutes - q) <= QUARTER_PULL else m)


def day_for(box: Box, columns: list[DayColumn]) -> Weekday | None:
    for col in columns:
        if col.left <= box.center_x < col.right:
            return col.day
    return None


def to_classes(blocks: list[Block], columns: list[DayColumn], marks: list[HourMark]) -> list[RecognizedClass]:
    """블록들을 수업으로 바꾼다. 과목명·요일·시각 중 하나라도 없으면 뺀다."""
    a, b = _hour_fit(marks)
    out: list[RecognizedClass] = []
    for block in blocks:
        day = day_for(block.box, columns)
        name, building, room, truncated = split_block_text(block.lines)
        if day is None or not name:
            continue
        start = _snap((block.box.top - b) / a)
        end = _snap((block.box.bottom - b) / a)
        if end - start < MIN_CLASS_MINUTES or start < 0 or end > 24 * 60:
            continue
        confidence = block_confidence(block.lines, truncated)
        out.append(RecognizedClass(name, day, start, end, building, room, confidence))
    out.sort(key=lambda c: (list(Weekday).index(c.day_of_week), c.start_minutes))
    return out


def hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"
