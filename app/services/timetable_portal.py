"""학교 포털 '학생별강의시간표' 형식(교시 행 × 요일 열, 검은 선 표) 읽기.

행마다 교시 시각("09:00-09:50")이 적혀 있고, 칸에는 과목명·강의실·교수명이 줄로 들어 있다.
같은 열에서 위아래로 이어진 같은 과목 칸을 하나로 합쳐 첫 교시 시작 ~ 마지막 교시 끝으로 만든다.
학번·이름이 적힌 머리말은 읽지 않는다.
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher

import numpy as np

from app.core.codes import Weekday
from app.services.timetable_layout import (
    Box, RecognizedClass, TextLine, TRUNCATED_PENALTY, split_block_text,
)

DARK = 110               # 표 선(검은색) 밝기 기준
LINE_FILL = 0.6          # 표 폭(높이)의 이 비율 넘게 이어지면 표 선
DAY_BY_CHAR = {"월": Weekday.MON, "화": Weekday.TUE, "수": Weekday.WED, "목": Weekday.THU,
               "금": Weekday.FRI, "토": Weekday.SAT, "일": Weekday.SUN}
# 서울시립대 교시표 (포털 시간표의 왼쪽 열과 같음). 행 순서 = 교시 순서
UOS_PERIODS = [(9, 0, 9, 50), (10, 0, 10, 50), (11, 0, 11, 50), (12, 0, 12, 50), (13, 0, 13, 50),
               (14, 0, 14, 50), (15, 0, 15, 50), (16, 0, 16, 50), (17, 0, 17, 50), (18, 0, 18, 50),
               (18, 45, 19, 30), (19, 35, 20, 20), (20, 20, 21, 5), (21, 10, 21, 55), (21, 55, 22, 40)]
SIMILAR = 0.5  # 이어진 칸의 과목명이 이만큼 비슷하면(또는 강의실이 같으면) 같은 수업
_TIME_RANGE = re.compile(r"(\d{1,2})\D?(\d{2})\D+(\d{1,2})\D?(\d{2})")


def _lines(mask: np.ndarray, axis: int, min_frac: float) -> list[int]:
    counts = mask.sum(axis=axis)
    length = mask.shape[axis]
    idx = np.flatnonzero(counts >= min_frac * length)
    out: list[int] = []
    for i in idx:
        if out and i - out[-1] <= 3:
            continue
        out.append(int(i))
    return out


def find_table(rgb: np.ndarray) -> tuple[list[int], list[int]] | None:
    """검은 표 선 → (세로선 x들, 가로선 y들). 표가 아니면 None."""
    gray = rgb.mean(axis=2)
    if np.median(gray) < 180:  # 밝은 종이 바탕이 아니면 포털 표가 아님 (어두운 화면 캡처 등)
        return None
    dark = gray < DARK
    hs = _lines(dark, 1, LINE_FILL)
    if len(hs) < 4:
        return None
    top, bottom = hs[0], hs[-1]
    vs = _lines(dark[top:bottom + 1], 0, LINE_FILL)
    if len(vs) < 4:
        return None
    return vs, hs


def recognize_table(rgb: np.ndarray, read_crops, clean_canvas, text_bands) -> list[RecognizedClass]:
    """read_crops·clean_canvas·text_bands는 timetable_ocr의 함수(순환 import 피하려고 받음)."""
    table = find_table(rgb)
    if table is None:
        return []
    vs, hs = table
    white = np.array([255, 255, 255])
    cells = lambda r, c: Box(vs[c] + 3, hs[r] + 3, vs[c + 1] - 3, hs[r + 1] - 3)  # noqa: E731
    n_rows, n_cols = len(hs) - 1, len(vs) - 1
    if n_rows < 2 or n_cols < 3:
        return []

    # 머리글(첫 행): 요일 열 찾기
    head = [cells(0, c) for c in range(n_cols)]
    head_bands = [(c, b) for c, area in enumerate(head) for b in text_bands(rgb, area, white, min_h=6, thresh=80)]
    canvas = clean_canvas(rgb, [(a, white) for a in head])
    head_reads = read_crops(canvas, [b for _, b in head_bands], allowlist="".join(DAY_BY_CHAR))
    day_cols: dict[int, Weekday] = {}
    for o in head_reads:
        t = o.text.strip()
        if len(t) == 1 and t in DAY_BY_CHAR:
            for c in range(n_cols):
                if vs[c] <= o.cx < vs[c + 1]:
                    day_cols[c] = DAY_BY_CHAR[t]
    day_cols = _longest_day_run(day_cols)
    if not day_cols:
        return []
    first_day = min(day_cols)

    # 시각 열: 요일 열 바로 왼쪽 칸 ("09:00-09:50")
    time_col = first_day - 1
    if time_col < 0:
        return []
    row_time: dict[int, tuple[int, int]] = {}
    for r in range(1, n_rows):  # 기본은 교시표. 작은 글자의 시각은 OCR이 자주 틀린다(09:50 → 09:30)
        if r - 1 < len(UOS_PERIODS):
            h1, m1, h2, m2 = UOS_PERIODS[r - 1]
            row_time[r] = (h1 * 60 + m1, h2 * 60 + m2)
    time_reads = []
    if n_rows - 1 != len(UOS_PERIODS):  # 행 수가 교시표와 다를 때만 시각 칸을 읽어 덮어쓴다
        time_areas = [cells(r, time_col) for r in range(1, n_rows)]
        time_bands = [b for area in time_areas for b in text_bands(rgb, area, white, min_h=6, thresh=80)[:1]]
        time_reads = read_crops(clean_canvas(rgb, [(a, white) for a in time_areas]),
                                time_bands, allowlist="0123456789:-~")
    for o in time_reads:
        m = _TIME_RANGE.search(o.text.replace(" ", ""))
        if not m:
            continue
        h1, m1, h2, m2 = (int(x) for x in m.groups())
        start, end = h1 * 60 + m1, h2 * 60 + m2
        if 0 <= start < end <= 24 * 60:
            for r in range(1, n_rows):
                if hs[r] <= o.cy < hs[r + 1]:
                    row_time[r] = (start, end)

    # 수업 칸 읽기
    areas, owners = [], []
    for c in day_cols:
        for r in row_time:
            areas.append(cells(r, c))
            owners.append((r, c))
    bands = [(i, b) for i, a in enumerate(areas) for b in text_bands(rgb, a, white, min_h=6, thresh=80)]
    reads = read_crops(clean_canvas(rgb, [(a, white) for a in areas]), [b for _, b in bands])
    cell_lines: dict[tuple[int, int], list[TextLine]] = {}
    for o in sorted(reads, key=lambda o: o.box.top):
        for i, a in enumerate(areas):
            if a.left <= o.cx < a.right and a.top <= o.cy < a.bottom:
                cell_lines.setdefault(owners[i], []).append(TextLine(o.text, o.score, o.box.bottom - o.box.top))
                break

    # 열마다 위에서 아래로, 같은 과목이 이어지는 칸 합치기
    out: list[RecognizedClass] = []
    for c, day in day_cols.items():
        current = None  # [key, start, end, name, building, room, conf]
        for r in sorted(row_time):
            lines = cell_lines.get((r, c), [])  # 위→아래: 과목명, 강의실, 교수명(안 씀)
            name, building, room, truncated = split_block_text(lines[:2]) if lines else (None, None, None, False)
            key = re.sub(r"\s+", "", name or "")
            conf = min((ln.score for ln in lines[:2]), default=0.0) * (TRUNCATED_PENALTY if truncated else 1)
            start, end = row_time[r]
            if current and key and start - current[2] <= 15 and (
                    SequenceMatcher(None, key, current[0]).ratio() >= SIMILAR or (room and room == current[5])):
                current[2] = end
                if conf > current[6]:  # 가장 또렷하게 읽힌 칸의 과목명을 쓴다
                    current[0], current[3], current[4], current[5], current[6] = key, name, building, room, conf
                continue
            if current:
                out.append(_to_class(current, day))
                current = None
            if key:
                current = [key, start, end, name, building, room, conf]
        if current:
            out.append(_to_class(current, day))
    out.sort(key=lambda x: (list(Weekday).index(x.day_of_week), x.start_minutes))
    return out


def _longest_day_run(day_cols: dict[int, Weekday]) -> dict[int, Weekday]:
    """요일은 왼쪽부터 하루씩 이어진다. '요일/교시' 칸 글자를 요일로 잘못 읽은 것 같은 외톨이를 버린다."""
    order = list(Weekday)
    items = sorted(day_cols.items())
    best: list[tuple[int, Weekday]] = []
    run: list[tuple[int, Weekday]] = []
    for c, d in items:
        if run and c == run[-1][0] + 1 and order.index(d) == order.index(run[-1][1]) + 1:
            run.append((c, d))
        else:
            run = [(c, d)]
        if len(run) > len(best):
            best = list(run)
    return dict(best) if len(best) >= 2 else {}


def _to_class(cur: list, day: Weekday) -> RecognizedClass:
    _, start, end, name, building, room, conf = cur
    return RecognizedClass(name, day, start, end, building, room, round(conf, 2))
