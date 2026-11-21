from app.core.codes import Weekday
from app.services.timetable_layout import (
    Block, Box, DayColumn, HourMark, TextLine, hhmm, parse_room, split_block_text, to_classes,
)

COLS = [DayColumn(d, 50 + i * 100, 150 + i * 100) for i, d in enumerate([Weekday.MON, Weekday.TUE, Weekday.WED, Weekday.THU, Weekday.FRI])]
# 9시 = y 100, 한 시간 = 60px
MARKS = [HourMark(h, 100 + (h - 9) * 60) for h in range(9, 18)]


def lines(*texts, score=0.9, height=30):
    return [TextLine(t, score, height) for t in texts]


def test_parse_room_number_maps_building():
    assert parse_room("19-326,27") == ("정보기술관", "19-326,27")
    assert parse_room("37-나601") == ("100주년 기념관", "37-나601")
    assert parse_room("19_정보기술관 326,27호") == ("정보기술관", "19_정보기술관 326,27호")
    assert parse_room("99-101") == (None, "99-101")


def test_parse_room_with_building_name_or_memo():
    assert parse_room("미래관607") == ("미래관", "미래관607")
    assert parse_room("버팀") == (None, "버팀")           # 장소 메모도 room으로


def test_split_block_text_uses_smaller_text_for_room():
    ls = [TextLine("수학학원알", 0.9, 30), TextLine("바", 0.9, 30), TextLine("버팀", 0.9, 20)]
    assert split_block_text(ls) == ("수학학원알바", None, "버팀", False)


def test_split_block_text_room_pattern_same_size():
    ls = lines("유닉스프로", "그래밍", "19_정보기술", "관 326,27호")
    assert split_block_text(ls) == ("유닉스프로그래밍", "정보기술관", "19_정보기술관 326,27호", False)


def test_split_block_text_name_with_digit_and_truncation():
    assert split_block_text(lines("중국어2"))[0] == "중국어2"
    assert split_block_text(lines("UOS커리...")) == ("UOS커리", None, None, True)


def test_to_classes_maps_position_to_day_and_time():
    blocks = [
        # 화 10:30~11:45
        Block(Box(160, 190, 240, 265), lines("자료구조", "19-112,13", score=0.8)),
        # 월 9:00~10:15
        Block(Box(60, 100, 140, 175), lines("선형대수", "5-202")),
    ]
    got = to_classes(blocks, COLS, MARKS)
    assert [(c.day_of_week, hhmm(c.start_minutes), hhmm(c.end_minutes)) for c in got] == [
        (Weekday.MON, "09:00", "10:15"), (Weekday.TUE, "10:30", "11:45"),
    ]
    assert got[1].building_name == "정보기술관"
    assert got[1].confidence == 0.8


def test_to_classes_snaps_to_five_minutes():
    got = to_classes([Block(Box(60, 102, 140, 178), lines("과목"))], COLS, MARKS)
    assert (hhmm(got[0].start_minutes), hhmm(got[0].end_minutes)) == ("09:00", "10:20")


def test_to_classes_drops_unusable_blocks():
    blocks = [
        Block(Box(0, 100, 40, 160), lines("열 밖")),          # 요일 없음
        Block(Box(60, 100, 140, 160), []),                    # 글자 없음
        Block(Box(60, 300, 140, 310), lines("너무 짧음")),     # 10분
    ]
    assert to_classes(blocks, COLS, MARKS) == []


def test_to_classes_needs_two_hour_marks():
    import pytest
    with pytest.raises(ValueError):
        to_classes([], COLS, MARKS[:1])


def test_snap_pulls_to_quarter_hours_only_when_close():
    from app.services.timetable_layout import _snap
    assert _snap(14 * 60 + 4) == 14 * 60
    assert _snap(16 * 60 + 54) == 17 * 60
    assert _snap(20 * 60 + 20) == 20 * 60 + 20  # 실제 20분 시작은 그대로


def test_remove_inset_restores_grid_edges():
    from app.services.timetable_ocr import _remove_inset
    marks = [HourMark(h, 100 + (h - 9) * 120) for h in range(9, 15)]
    blocks = [Box(0, 100 + 16, 10, 460 - 16), Box(0, 220 + 16, 10, 580 - 16), Box(0, 260, 10, 300)]
    got = _remove_inset(blocks, marks)
    assert (got[0].top, got[0].bottom) == (100, 460)
    assert (got[1].top, got[1].bottom) == (220, 580)


def test_fix_one_seven_uses_glyph_width():
    import numpy as np
    from app.services.timetable_ocr import fix_one_seven
    canvas = np.full((30, 60), 255, dtype=np.uint8)
    canvas[5:25, 5:12] = 0    # 좁은 글자 = 1
    canvas[5:25, 20:34] = 0   # 넓은 글자 = 7
    canvas[5:25, 42:49] = 0   # 좁은 글자 = 1
    assert fix_one_seven(canvas, Box(0, 0, 60, 30), "771") == "171"
    assert fix_one_seven(canvas, Box(0, 0, 60, 30), "12") == "12"  # 글자 수가 다르면 그대로


def test_block_confidence_lifts_valid_room_line():
    from app.services.timetable_layout import block_confidence
    ok = [TextLine("인공지능", 0.99, 38), TextLine("19-110,11", 0.33, 32)]
    assert block_confidence(ok) == 0.67               # 0.5 + 0.5 × 0.33
    odd = [TextLine("인공지능", 0.99, 38), TextLine("99?x1", 0.33, 32)]
    assert block_confidence(odd) == 0.33              # 형식이 안 맞으면 원래 점수
    memo = [TextLine("근로", 0.9, 38), TextLine("버팀", 0.1, 30)]
    assert block_confidence(memo) == 0.9              # 장소 메모 줄은 신뢰도에서 빼고
    assert block_confidence([TextLine("UOS커리...", 0.8, 38)], truncated=True) == 0.56


def _render(text):
    import os
    import numpy as np
    import pytest
    from PIL import Image, ImageDraw, ImageFont
    font = "C:/Windows/Fonts/NotoSansKR-Bold.ttf"
    if not os.path.exists(font):
        pytest.skip("한글 글꼴 없음")
    im = Image.new("L", (60 * len(text), 64), 255)
    ImageDraw.Draw(im).text((6, 4), text, font=ImageFont.truetype(font, 40), fill=0)
    return np.asarray(im)


def test_fix_hangul_confusions_by_stroke_shape():
    from app.services.timetable_ocr import fix_hangul_confusions
    # 실제로는 밍·닝·닉인데 모델이 망·님·넉으로 읽은 경우 → 고침
    for real, read in [("프로그래밍", "프로그래망"), ("머신러닝", "머신러님"), ("유닉스", "유넉스")]:
        img = _render(real)
        assert fix_hangul_confusions(img, Box(0, 0, img.shape[1], img.shape[0]), read) == (real, False)
    # 진짜 망·님·넉이면 그대로
    for real in ["희망", "선생님", "넉넉"]:
        img = _render(real)
        assert fix_hangul_confusions(img, Box(0, 0, img.shape[1], img.shape[0]), real) == (real, False)


def _draw_glyphs(spec, h=30):
    """spec: [(폭, 높이, 위 y)] 를 가로로 이어 그린 흰 바탕 검은 그림."""
    import numpy as np
    width = sum(w for w, _, _ in spec) + 4 * len(spec) + 4
    img = np.full((h + 10, width), 255, dtype=np.uint8)
    x = 2
    for w, gh, y in spec:
        img[5 + y:5 + y + gh, x:x + w] = 0
        x += w + 4
    return img


def test_rebuild_ascii_line_restores_comma_and_hyphen():
    from app.services.timetable_ocr import rebuild_ascii_line
    D, N = (13, 22, 0), (7, 22, 0)                       # 넓은 숫자, 좁은 숫자(1)
    hy, cm = (8, 3, 11), (3, 6, 20)                      # 하이픈(가운데), 쉼표(바닥)
    img = _draw_glyphs([N, D, hy, N, N, D, cm, N, N])    # 19-110,11
    box = Box(0, 0, img.shape[1], img.shape[0])
    assert rebuild_ascii_line(img, box, "19-11011") == "19-110,11"   # 빠진 쉼표
    assert rebuild_ascii_line(img, box, "19-770 77") == "19-110,11"  # 공백 + 1/7


def test_fix_missing_i_appends_thin_bar():
    from app.services.timetable_ocr import fix_missing_i
    img = _draw_glyphs([(20, 22, 0), (5, 22, 0)])        # A + 가는 I
    assert fix_missing_i(img, Box(0, 0, img.shape[1], img.shape[0]), "와A") == "와AI"


def test_memo_line_split_by_ink_height():
    ls = [TextLine("수학학원알", 0.9, 31), TextLine("바", 0.9, 31), TextLine("버팀", 0.9, 25)]
    assert split_block_text(ls)[0] == "수학학원알바"


def test_fix_hangul_confusions_keeps_real_gi_ge():
    from app.services.timetable_ocr import fix_hangul_confusions
    for real in ["공학기술", "게이트", "기계"]:   # 진짜 기·게는 미·에로 바꾸지 않는다
        img = _render(real)
        assert fix_hangul_confusions(img, Box(0, 0, img.shape[1], img.shape[0]), real)[0] == real


def test_clean_canvas_tall_block_keeps_text_readable():
    import numpy as np
    from app.services.timetable_ocr import clean_canvas
    rgb = np.zeros((400, 100, 3), dtype=np.uint8) + np.array([205, 116, 102], dtype=np.uint8)
    rgb[20:40, 20:60] = 255                      # 긴 블록 맨 위의 흰 글자 (넓이의 2%)
    rgb[200, 50] = [215, 120, 110]               # 바탕의 작은 잡티
    canvas = clean_canvas(rgb, [(Box(0, 0, 100, 400), np.array([205, 116, 102]))])
    assert canvas[30, 40] < 60 and canvas[200, 50] > 150   # 글자는 검게, 잡티는 거의 희게
