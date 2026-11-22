from datetime import datetime, time

import pytest

from app.core.codes import Category, SubType
from app.services.types import Place
from scripts.import_places import RowError, parse_row

BASE = {
    "name": "테스트카페", "category": "CAFE", "sub_type": "", "road_address": "서울 동대문구 어딘가 1",
    "price_min": "4,500", "price_max": "8000", "moods": "CALM|COZY",
    "mon": "09:00-22:00", "tue": "09:00-22:00", "wed": "09:00-22:00", "thu": "09:00-22:00",
    "fri": "12:00-24:00", "sat": "18:00-02:00", "sun": "휴무",
    "capacity": "4", "stay_min_minutes": "", "kakao_place_id": "123", "memo": "",
}


def row(**kw):
    r = dict(BASE)
    r.update(kw)
    return r


def test_parse_ok():
    p = parse_row(row())
    assert p.price_min == 4500 and p.category == Category.CAFE
    assert 6 not in p.hours  # 일요일 휴무
    assert p.hours[4] == (time(12), time(0))  # 24:00 → 다음 날 0시


def test_hours_semantics_with_place_model():
    p = parse_row(row())
    place = Place(place_id=1, name="x", category=p.category, latitude=0, longitude=0, hours=p.hours)
    assert place.is_open_between(datetime(2026, 11, 20, 23, 0), datetime(2026, 11, 20, 23, 59))  # 금 ~24:00
    assert place.is_open_between(datetime(2026, 11, 22, 1, 0), datetime(2026, 11, 22, 1, 30))  # 토 밤 → 일 새벽
    assert not place.is_open_between(datetime(2026, 11, 22, 12, 0), datetime(2026, 11, 22, 13, 0))  # 일 휴무


def test_always_open_has_no_hours():
    p = parse_row(row(**{d: "상시" for d in ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]}))
    assert p.hours == {}


@pytest.mark.parametrize("bad", [
    {"mon": ""},
    {"category": "BAR"},
    {"sub_type": "CINEMA"},  # CAFE에는 세부 유형 없음
    {"moods": ""},
    {"moods": "CALM|COZY|HIP|NOISY"},
    {"price_min": "9000", "price_max": "8000"},
    {"tue": "9시-10시"},
    {**{d: "휴무" for d in ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]}},
])
def test_bad_rows(bad):
    with pytest.raises(RowError):
        parse_row(row(**bad))


def test_subtype_category_ok():
    p = parse_row(row(category="PLAY", sub_type="PC_BANG"))
    assert p.sub_type == SubType.PC_BANG


@pytest.mark.parametrize("cat,sub", [
    ("ENTERTAINMENT", "DANG_GU"), ("PLAY", "BBOBGI"), ("ENTERTAINMENT", "GONG_BANG"), ("SHOPPING", "SHOPPING_STREET"),
])
def test_new_subtypes_1120_ok(cat, sub):
    p = parse_row(row(category=cat, sub_type=sub))
    assert p.sub_type == SubType(sub)


@pytest.mark.parametrize("cat,sub", [("PLAY", "DANG_GU"), ("PLAY", "GONG_BANG"), ("CAFE", "SHOPPING_STREET")])
def test_new_subtypes_1120_wrong_category(cat, sub):
    with pytest.raises(RowError):
        parse_row(row(category=cat, sub_type=sub))


# 11/20 브레이크타임: "11:00-15:00,17:00-22:00" → 영업 11:00~22:00, 브레이크 15:00~17:00
def test_break_time_parsed():
    p = parse_row(row(mon="11:00-15:00,17:00-22:00", tue="11:30-15:00, 17:00-24:00"))
    assert p.hours[0] == (time(11), time(22)) and p.breaks[0] == (time(15), time(17))
    assert p.hours[1] == (time(11, 30), time(0)) and p.breaks[1] == (time(15), time(17))
    assert 2 not in p.breaks  # 수요일은 한 구간


def test_break_time_blocks_visit():
    p = parse_row(row(mon="11:00-15:00,17:00-22:00"))
    place = Place(place_id=1, name="x", category=p.category, latitude=0, longitude=0, hours=p.hours, breaks=p.breaks)
    mon = datetime(2026, 11, 16)
    assert place.is_open_between(mon.replace(hour=12), mon.replace(hour=14))
    assert place.is_open_between(mon.replace(hour=17), mon.replace(hour=18))
    assert not place.is_open_between(mon.replace(hour=14), mon.replace(hour=16))  # 브레이크에 걸침
    assert not place.is_open_between(mon.replace(hour=15, minute=30), mon.replace(hour=16, minute=30))


def test_break_after_midnight():
    p = parse_row(row(sat="18:00-01:00,02:00-05:00"))
    assert p.hours[5] == (time(18), time(5)) and p.breaks[5] == (time(1), time(2))
    place = Place(place_id=1, name="x", category=p.category, latitude=0, longitude=0, hours=p.hours, breaks=p.breaks)
    assert place.is_open_between(datetime(2026, 11, 21, 23), datetime(2026, 11, 22, 0, 30))
    assert not place.is_open_between(datetime(2026, 11, 22, 0, 30), datetime(2026, 11, 22, 1, 30))
    assert place.is_open_between(datetime(2026, 11, 22, 2), datetime(2026, 11, 22, 4))


@pytest.mark.parametrize("bad", [
    "11:00-15:00,17:00-22:00,23:00-24:00",  # 구간 3개
    "11:00-15:00,14:00-22:00",  # 겹침
    "17:00-22:00,11:00-15:00",  # 순서 거꾸로
    "11:00-15:00,",  # 빈 구간은 무시 → 한 구간으로 통과해야 하므로 아래에서 따로 확인
])
def test_break_time_errors(bad):
    if bad.endswith(","):
        assert parse_row(row(mon=bad)).hours[0] == (time(11), time(15))
        return
    with pytest.raises(RowError):
        parse_row(row(mon=bad))


def test_breaks_roundtrip_db(tmp_path):
    from sqlalchemy import select

    from app.db.models import PlaceHourRow, PlaceRow
    from app.db.repository import row_to_place
    from app.db.session import init_db, make_engine, make_session_factory

    eng = make_engine("sqlite://")
    init_db(eng)
    S = make_session_factory(eng)
    with S() as s:
        r = PlaceRow(name="x", category_code="RESTAURANT", latitude=37.5, longitude=127.0, road_address="a",
                     price_min=1, price_max=2, rating_count=0, source="MANUAL")
        r.hours = [PlaceHourRow(day_of_week=0, open_time=time(11), close_time=time(22),
                                break_start=time(15), break_end=time(17)),
                   PlaceHourRow(day_of_week=1, open_time=time(11), close_time=time(22))]
        s.add(r)
        s.commit()
        place = row_to_place(s.scalars(select(PlaceRow)).one())
    assert place.breaks == {0: (time(15), time(17))}


def test_init_db_adds_break_columns_to_old_table(tmp_path):
    from sqlalchemy import inspect, text

    from app.db.session import init_db, make_engine

    eng = make_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with eng.begin() as c:  # 11/20 이전 구조
        c.execute(text("CREATE TABLE place_hours (place_id INTEGER, day_of_week INTEGER, open_time TIME, "
                       "close_time TIME, PRIMARY KEY (place_id, day_of_week))"))
        c.execute(text("INSERT INTO place_hours VALUES (1, 0, '09:00:00', '22:00:00')"))
    init_db(eng)
    init_db(eng)  # 두 번 불러도 괜찮아야 함
    cols = {c["name"] for c in inspect(eng).get_columns("place_hours")}
    assert {"break_start", "break_end"} <= cols
    with eng.connect() as c:
        assert c.execute(text("SELECT COUNT(*) FROM place_hours")).scalar() == 1


def test_moods_none_marker():
    # 11/21: '없음'은 태그 없이 넣고, 빈칸은 여전히 오류
    assert parse_row(row(moods="없음")).moods == []
