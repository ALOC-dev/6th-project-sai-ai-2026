"""recommend_places / build_routes 시나리오 (가이드 10절)."""

import asyncio
from datetime import time

from app.clients.kakao import MockKakaoClient
from app.core.codes import Category, Mood, ResultStatus, SubType
from app.schemas.recommendations import RecommendationsRequest, StaySegment
from app.services.build_routes import allocate_stays, build_routes, second_place_candidates
from app.services.recommend_places import recommend_places
from app.services.travel import TravelService
from app.services.types import PersonalPrefs, PlaceCatalog
from tests.conftest import base_request, make_place


def req(**kw) -> RecommendationsRequest:
    kw.setdefault("routeCount", 3)
    return RecommendationsRequest.model_validate(base_request(**kw))


def run(r: RecommendationsRequest, catalog: PlaceCatalog, kakao=None):
    candidates = recommend_places(r, catalog, PersonalPrefs(), limit=20)
    travel = TravelService(kakao or MockKakaoClient())
    return asyncio.run(build_routes(r, candidates, catalog, travel)), travel


# ---------------------------------------------------------------- recommend_places


def test_hard_filters():
    catalog = PlaceCatalog([
        make_place(1, Category.CAFE, 200),
        make_place(2, Category.CAFE, 2500),  # 거리 초과
        make_place(3, Category.CAFE, 200, price_min=20000, price_max=30000),  # 예산 초과
        make_place(4, Category.CAFE, 200, capacity=1),  # 인원 초과
        make_place(5, Category.CAFE, 200, hours={0: (time(18), time(23))}),  # 월요일 낮 영업 안 함
        make_place(6, Category.CAFE, 200),  # 제외 목록
    ])
    r = req(excludePlaceIds=[6])
    ids = [sp.place.place_id for sp in recommend_places(r, catalog)]
    assert ids == [1]


def test_overnight_hours_are_open():
    p = make_place(1, Category.PLAY, 200, sub_type=SubType.NORAE_BANG, hours={d: (time(12), time(2)) for d in range(7)})
    catalog = PlaceCatalog([p])
    r = req(categories=["PLAY"], freeTimeStartAt="2026-11-16T23:00:00", freeTimeEndAt="2026-11-17T01:30:00")
    assert [sp.place.place_id for sp in recommend_places(r, catalog)] == [1]


def test_short_free_time_gives_no_candidates():
    catalog = PlaceCatalog([make_place(1, Category.CAFE, 200)])
    r = req(freeTimeEndAt="2026-11-16T12:40:00")  # T = 25분 < 카페 최소 40분
    assert recommend_places(r, catalog) == []
    result, _ = run(r, catalog)
    assert result.status == ResultStatus.NO_RESULT and result.routes == []


def test_mood_and_category_raise_score():
    catalog = PlaceCatalog([
        make_place(1, Category.CAFE, 300, moods=frozenset({Mood.HIP})),
        make_place(2, Category.CAFE, 300, moods=frozenset({Mood.CALM})),
        make_place(3, Category.SHOPPING, 300, moods=frozenset({Mood.CALM})),
    ])
    ids = [sp.place.place_id for sp in recommend_places(req(), catalog)]
    assert ids[0] == 2


# ---------------------------------------------------------------- build_routes


def test_route_count_3_uses_distinct_categories():
    catalog = PlaceCatalog([
        make_place(1, Category.CAFE, 200),
        make_place(2, Category.CAFE, 210),
        make_place(3, Category.RESTAURANT, 300, bearing=0),
        make_place(4, Category.WALK, 250, bearing=180, price_min=0, price_max=0),
    ])
    r = req(categories=["CAFE", "RESTAURANT", "WALK"], requestId=1)
    result, _ = run(r, catalog)
    assert result.status == ResultStatus.DONE
    # 루트마다 메인 카테고리가 하나씩 다르다 (2곳 루트라도 원래 메인의 카테고리가 포함됨)
    per_route = [
        {seg.category_code for seg in route.segments if isinstance(seg, StaySegment)} for route in result.routes
    ]
    assert set().union(*per_route) >= {Category.CAFE, Category.RESTAURANT, Category.WALK}
    assert sum(1 for cats in per_route if Category.WALK in cats) >= 1
    assert sum(1 for cats in per_route if Category.RESTAURANT in cats) >= 1


def test_single_category_fills_three_single_place_routes():
    catalog = PlaceCatalog([make_place(i, Category.CAFE, 150 + i * 30, bearing=i * 40) for i in range(1, 6)])
    result, _ = run(req(categories=["CAFE"]), catalog)
    assert result.status == ResultStatus.DONE
    assert len(result.routes) == 3
    assert all(r.main_place_count == 1 for r in result.routes)


def test_partial_when_fewer_places():
    catalog = PlaceCatalog([make_place(1, Category.CAFE, 200)])
    result, _ = run(req(), catalog)
    assert result.status == ResultStatus.PARTIAL and len(result.routes) == 1


def test_route_count_1_two_places_when_time_allows():
    catalog = PlaceCatalog([
        make_place(1, Category.CAFE, 200),
        make_place(2, Category.WALK, 300, price_min=0, price_max=0),
    ])
    r = req(routeCount=1, mainPlaceId=1, categories=["CAFE", "WALK"], freeTimeEndAt="2026-11-16T16:00:00")
    result, _ = run(r, catalog)
    assert result.status == ResultStatus.DONE
    route = result.routes[0]
    assert route.main_place_count == 2
    stays = [s for s in route.segments if isinstance(s, StaySegment)]
    assert stays[0].place_id == 1  # 출발지에 더 가까운 곳 먼저


def test_two_places_margin_boundary(monkeypatch):
    """남는시간이 1.3 × (도보 400m + P2 최소)보다 작으면 메인 1곳. (확률은 1로 고정해 시간 식만 본다)"""
    monkeypatch.setattr("app.services.build_routes.SECOND_PLACE_PROB", 1.0)
    catalog = PlaceCatalog([
        make_place(1, Category.CAFE, 100),
        make_place(2, Category.WALK, 150, price_min=0, price_max=0),
    ])
    # T = 180 − 15 − 15 = 150? 아래는 짧은 공강: 2시간 → T=105, 이동 약 4분, 카페 최소 40 → 남는 약 61분
    # 기준: 1.3 × (8.66 + 20) ≈ 37분 → 2곳
    r = req(routeCount=1, mainPlaceId=1, categories=["CAFE", "WALK"], freeTimeEndAt="2026-11-16T14:00:00")
    assert run(r, catalog)[0].routes[0].main_place_count == 2
    # 1시간 15분 → T=60, 남는 약 16분 < 37분 → 1곳
    r = req(routeCount=1, mainPlaceId=1, categories=["CAFE", "WALK"], freeTimeEndAt="2026-11-16T13:15:00")
    assert run(r, catalog)[0].routes[0].main_place_count == 1


def test_heavy_sum_over_limit_stays_single():
    catalog = PlaceCatalog([
        make_place(1, Category.ENTERTAINMENT, 200, sub_type=SubType.ESCAPE_ROOM),  # heavy 4
        make_place(2, Category.RESTAURANT, 250),  # heavy 1 → 합 5 > 4
    ])
    r = req(routeCount=1, mainPlaceId=1, categories=["ENTERTAINMENT", "RESTAURANT"], freeTimeEndAt="2026-11-16T18:00:00")
    assert run(r, catalog)[0].routes[0].main_place_count == 1


def test_no_next_class_ends_at_last_place():
    catalog = PlaceCatalog([make_place(1, Category.CAFE, 200)])
    r = req(routeCount=1, mainPlaceId=1, end=None, freeTimeEndAt="2026-11-16T19:00:00")
    route = run(r, catalog)[0].routes[0]
    assert isinstance(route.segments[-1], StaySegment)
    assert route.return_at == route.segments[-1].leave_at
    assert route.return_at.hour <= 19


def test_far_place_uses_kakao_once_per_pair():
    kakao = MockKakaoClient()
    catalog = PlaceCatalog([make_place(1, Category.CAFE, 1200)])
    r = req(routeCount=1, mainPlaceId=1)
    result, travel = run(r, catalog, kakao)
    assert result.status == ResultStatus.DONE
    assert len(kakao.calls) == 2  # 출발→장소, 장소→도착
    assert result.routes[0].segments[0].path_source.value == "KAKAO"


def test_same_request_id_gives_same_result():
    catalog = PlaceCatalog([make_place(i, c, 150 + i * 40, bearing=i * 50) for i, c in enumerate(
        [Category.CAFE, Category.RESTAURANT, Category.WALK, Category.CAFE, Category.WALK, Category.REST], start=1)])
    r = req(categories=["CAFE", "RESTAURANT", "WALK"], requestId=7)
    a = run(r, catalog)[0].routes
    b = run(r, catalog)[0].routes
    assert [x.model_dump() for x in a] == [x.model_dump() for x in b]


def test_return_within_buffer():
    catalog = PlaceCatalog([make_place(i, Category.STUDY, 100 * i) for i in range(1, 4)])
    r = req(categories=["STUDY"])
    for route in run(r, catalog)[0].routes:
        assert (r.free_time_end_at - route.return_at).total_seconds() >= 15 * 60


def test_allocate_stays_overflow_goes_to_other_place_then_buffer():
    cafe = make_place(1, Category.CAFE, 100)  # 40~120, w2
    rest = make_place(2, Category.REST, 100)  # 20~60, w1
    assert allocate_stays([cafe, rest], 50) is None  # 최소 60 못 채움
    assert allocate_stays([cafe, rest], 90) == [60, 30]
    assert allocate_stays([cafe, rest], 500) == [120, 60]  # 둘 다 최대, 나머지는 여유


def test_category_is_a_filter():
    catalog = PlaceCatalog([make_place(1, Category.CAFE, 200), make_place(2, Category.WALK, 150)])
    assert [sp.place.place_id for sp in recommend_places(req(categories=["CAFE"]), catalog)] == [1]


def test_failed_main_is_replaced_within_same_category():
    """1등 카페가 영업시간 때문에 실패하면, 다른 카테고리가 아니라 다음 카페로 교체한다."""
    closes_soon = {d: (time(8), time(12, 45)) for d in range(7)}  # 도착은 되지만 최소 체류 전에 닫음 → 필터에서 걸림
    catalog = PlaceCatalog([
        make_place(1, Category.CAFE, 120, hours=closes_soon),
        make_place(2, Category.CAFE, 400),
        make_place(3, Category.WALK, 150, price_min=0, price_max=0),
        make_place(4, Category.WALK, 160, bearing=200, price_min=0, price_max=0),
    ])
    r = req(categories=["CAFE", "WALK"])
    result, _ = run(r, catalog)
    mains = [route.segments[1].category_code for route in result.routes]
    assert Category.CAFE in mains and Category.WALK in mains


def test_kakao_failure_in_second_place_keeps_single_route():
    class FailAfter(MockKakaoClient):
        async def public_transit(self, *a):
            if len(self.calls) >= 2:
                self.calls.append(a)
                from app.clients.kakao import KakaoError
                raise KakaoError("boom")
            return await super().public_transit(*a)

    catalog = PlaceCatalog([
        make_place(1, Category.CAFE, 1200),
        make_place(2, Category.WALK, 1250, price_min=0, price_max=0),  # P1에서 400m 안, 출발지에서 더 멀다
    ])
    r = req(routeCount=1, mainPlaceId=1, categories=["CAFE", "WALK"], freeTimeEndAt="2026-11-16T17:00:00")
    result, _ = run(r, catalog, FailAfter())
    assert result.status == ResultStatus.DONE
    assert result.routes[0].main_place_count == 1


def test_kakao_failure_for_one_candidate_gives_partial():
    class FailFar(MockKakaoClient):
        async def public_transit(self, from_lat, from_lng, to_lat, to_lng):
            from app.clients.kakao import KakaoError
            raise KakaoError("boom")

    catalog = PlaceCatalog([
        make_place(1, Category.CAFE, 200),
        make_place(2, Category.CAFE, 1200),  # 카카오 필요 → 실패
    ])
    result, _ = run(req(categories=["CAFE"]), catalog, FailFar())
    assert result.status == ResultStatus.PARTIAL and len(result.routes) == 1


def test_kakao_call_budget():
    from app.core.constants import MAX_KAKAO_CALLS_PER_REQUEST

    kakao = MockKakaoClient()
    catalog = PlaceCatalog([make_place(i, Category.CAFE, 1000 + i * 50, bearing=i * 30) for i in range(1, 10)])
    r = req(categories=["CAFE"], end={"name": "도착", "latitude": 37.59, "longitude": 127.05})
    result, travel = run(r, catalog, kakao)
    assert len(kakao.calls) <= MAX_KAKAO_CALLS_PER_REQUEST


def test_play_subtypes_pair_within_limit():
    """PC방(2) + 노래방(2) = 4 ≤ 4 → 메인 2곳."""
    catalog = PlaceCatalog([
        make_place(1, Category.PLAY, 200, sub_type=SubType.PC_BANG),
        make_place(2, Category.PLAY, 250, sub_type=SubType.NORAE_BANG),
    ])
    r = req(routeCount=1, mainPlaceId=1, categories=["PLAY"], freeTimeEndAt="2026-11-16T18:00:00")
    assert run(r, catalog)[0].routes[0].main_place_count == 2


def test_subtypes_belong_to_their_category():
    from app.core.constants import SUBTYPE_CATEGORY, SUBTYPE_RULES

    assert set(SUBTYPE_CATEGORY) == set(SubType) == set(SUBTYPE_RULES)


def test_same_subtype_never_paired():
    """노래방(2) + 노래방(2)은 heavy 합 4로 통과하지만, 같은 세부 유형이라 메인 2곳이 되지 않는다."""
    catalog = PlaceCatalog([
        make_place(1, Category.PLAY, 200, sub_type=SubType.NORAE_BANG),
        make_place(2, Category.PLAY, 250, sub_type=SubType.NORAE_BANG),
    ])
    r = req(routeCount=1, mainPlaceId=1, categories=["PLAY"], freeTimeEndAt="2026-11-16T18:00:00")
    assert run(r, catalog)[0].routes[0].main_place_count == 1


def test_same_category_never_paired():
    """12/02: 세부 유형이 없는 같은 카테고리(카페 + 카페)도 한 루트에 넣지 않는다."""
    catalog = PlaceCatalog([make_place(1, Category.CAFE, 200), make_place(2, Category.CAFE, 250)])
    r = req(routeCount=1, mainPlaceId=1, categories=["CAFE"], freeTimeEndAt="2026-11-16T18:00:00")
    assert run(r, catalog)[0].routes[0].main_place_count == 1


def test_cafe_heavy_zero_pairs_with_heavy_four():
    """12/02: CAFE heavy 0 → 방탈출(4) + 카페(0) = 4 ≤ 4 → 메인 2곳."""
    catalog = PlaceCatalog([
        make_place(1, Category.ENTERTAINMENT, 200, sub_type=SubType.ESCAPE_ROOM),
        make_place(2, Category.CAFE, 250),
    ])
    r = req(routeCount=1, mainPlaceId=1, categories=["ENTERTAINMENT", "CAFE"], freeTimeEndAt="2026-11-16T18:00:00")
    assert run(r, catalog)[0].routes[0].main_place_count == 2


def test_big_idle_forces_second_place(monkeypatch):
    """12/02: 최대 체류까지 채워도 40분 이상 비면 확률(0으로 고정)과 무관하게 2곳."""
    monkeypatch.setattr("app.services.build_routes.SECOND_PLACE_PROB", 0.0)
    catalog = PlaceCatalog([
        make_place(1, Category.RESTAURANT, 200),  # 최대 70분
        make_place(2, Category.WALK, 250, price_min=0, price_max=0),
    ])
    r = req(routeCount=1, mainPlaceId=1, categories=["RESTAURANT", "WALK"], freeTimeEndAt="2026-11-16T15:00:00")
    assert run(r, catalog)[0].routes[0].main_place_count == 2


def test_small_idle_follows_probability(monkeypatch):
    """빈 시간이 40분 미만이면 확률로만 2곳: 0이면 1곳, 1이면 2곳."""
    catalog = PlaceCatalog([
        make_place(1, Category.CAFE, 200),  # 최대 120분, T≈105 → 빈 시간 없음
        make_place(2, Category.WALK, 250, price_min=0, price_max=0),
    ])
    r = req(routeCount=1, mainPlaceId=1, categories=["CAFE", "WALK"], freeTimeEndAt="2026-11-16T14:00:00")
    monkeypatch.setattr("app.services.build_routes.SECOND_PLACE_PROB", 0.0)
    assert run(r, catalog)[0].routes[0].main_place_count == 1
    monkeypatch.setattr("app.services.build_routes.SECOND_PLACE_PROB", 1.0)
    assert run(r, catalog)[0].routes[0].main_place_count == 2


def test_route_count_3_doubles_without_three_categories(monkeypatch):
    """12/02: 카테고리 2개만 골라도 루트3에서 2곳 루트가 나올 수 있다 (P2는 루트끼리 겹치지 않음)."""
    monkeypatch.setattr("app.services.build_routes.SECOND_PLACE_PROB", 1.0)
    catalog = PlaceCatalog([
        make_place(1, Category.CAFE, 200, bearing=0),
        make_place(2, Category.WALK, 260, bearing=10, price_min=0, price_max=0),
        make_place(3, Category.CAFE, 220, bearing=180),
        make_place(4, Category.WALK, 280, bearing=190, price_min=0, price_max=0),
    ])
    result, _ = run(req(categories=["CAFE", "WALK"], freeTimeEndAt="2026-11-16T14:00:00"), catalog)
    assert any(route.main_place_count == 2 for route in result.routes)
    ids = [s.place_id for route in result.routes for s in route.segments if isinstance(s, StaySegment)]
    assert len(ids) == len(set(ids))


# ---------------------------------------------------------------- 가까움 점수 (12/02)


def test_closeness_weight_beats_small_rating_gap():
    """가까움 가중치 2: 800m 더 가까우면(0.8) 베이지안 평점 4.0 vs 3.0 차이(0.5)를 이긴다."""
    catalog = PlaceCatalog([
        make_place(1, Category.CAFE, 1000, rating_avg=5.0, rating_count=5),  # 베이지안 4.0
        make_place(2, Category.CAFE, 200),  # 평점 없음 = 3.0
    ])
    ids = [sp.place.place_id for sp in recommend_places(req(), catalog)]
    assert ids == [2, 1]


def test_closeness_never_beats_mood():
    catalog = PlaceCatalog([
        make_place(1, Category.CAFE, 1900, moods=frozenset({Mood.CALM})),
        make_place(2, Category.CAFE, 100, moods=frozenset({Mood.HIP})),
    ])
    ids = [sp.place.place_id for sp in recommend_places(req(), catalog)]
    assert ids == [1, 2]


def test_second_place_ranked_by_distance_from_main():
    """P2는 출발지가 아니라 P1에서 가까운 순으로 고른다."""
    p1 = make_place(1, Category.CAFE, 600)
    near_origin = make_place(2, Category.WALK, 300, price_min=0, price_max=0)  # P1에서 300m
    near_main = make_place(3, Category.REST, 650, price_min=0, price_max=0)  # P1에서 50m
    catalog = PlaceCatalog([p1, near_origin, near_main])
    r = req(routeCount=1, mainPlaceId=1, categories=["CAFE", "WALK", "REST"])
    candidates = recommend_places(r, catalog)
    assert [sp.place.place_id for sp in candidates if sp.place.place_id != 1] == [2, 3]  # 출발지 기준이면 2가 앞
    options = second_place_candidates(r, p1, 200, candidates, set())
    assert [p.place_id for p in options] == [3, 2]


def test_split_uncertain_name():
    from app.services.types import split_uncertain_name

    assert split_uncertain_name("성남순대(영업시간불분명)") == ("성남순대", True, False)
    assert split_uncertain_name("엑스코어PC방(영업시간불분명)(가격 불분명)") == ("엑스코어PC방", True, True)
    assert split_uncertain_name("카페(가격불분명)") == ("카페", False, True)
    assert split_uncertain_name("망우로30") == ("망우로30", False, False)
    assert split_uncertain_name("(영업시간불분명)") == ("(영업시간불분명)", True, False)  # 이름이 비면 원래 이름


def test_kakao_same_leg_called_once_per_request():
    """같은 요청 안에서 같은 출발·도착 구간은 카카오를 한 번만 부른다 (요청 범위 메모리, 저장 안 함)."""
    from collections import Counter

    catalog = PlaceCatalog([
        make_place(1, Category.CAFE, 1500, 90),
        make_place(2, Category.WALK, 1600, 100, price_min=0, price_max=0),
        make_place(3, Category.RESTAURANT, 1500, 0),
        make_place(4, Category.CAFE, 1550, 10),
        make_place(5, Category.WALK, 1500, 180, price_min=0, price_max=0),
        make_place(6, Category.CAFE, 1650, 185),
    ])
    common = dict(categories=["CAFE", "RESTAURANT", "WALK"], maxDistance=3000, freeTimeEndAt="2026-11-16T17:00:00")
    for rid in range(1, 11):
        for kw in ({"routeCount": 3}, {"routeCount": 1, "mainPlaceId": 1}):
            kakao = MockKakaoClient()
            run(req(requestId=rid, **common, **kw), catalog, kakao)
            assert all(n == 1 for n in Counter(kakao.calls).values())


def test_far_mains_skip_second_place_without_extra_calls(monkeypatch):
    """메인 3곳이 모두 멀어 카카오 호출(6회)을 다 쓰면 2곳 루트는 시도하지 않고 1곳 루트로 둔다 (01/02)."""
    import app.services.build_routes as br
    from app.core.constants import MAX_KAKAO_CALLS_PER_REQUEST

    tried = []
    real_plan_double = br.plan_double

    async def spy(*args, **kw):
        tried.append(args[1:3])
        return await real_plan_double(*args, **kw)

    monkeypatch.setattr(br, "plan_double", spy)
    catalog = PlaceCatalog([
        make_place(1, Category.CAFE, 1500, 90),
        make_place(2, Category.WALK, 1600, 100, price_min=0, price_max=0),  # 1 옆 (P2 후보)
        make_place(3, Category.RESTAURANT, 1500, 0),
        make_place(4, Category.CAFE, 1550, 10),  # 3 옆
        make_place(5, Category.WALK, 1500, 180, price_min=0, price_max=0),
        make_place(6, Category.CAFE, 1650, 185),  # 5 옆
    ])
    common = dict(categories=["CAFE", "RESTAURANT", "WALK"], maxDistance=3000, freeTimeEndAt="2026-11-16T17:00:00")
    for rid in range(1, 11):
        kakao = MockKakaoClient()
        result, _ = run(req(requestId=rid, **common), catalog, kakao)
        assert result.status == ResultStatus.DONE
        assert [r.main_place_count for r in result.routes] == [1, 1, 1]
        assert len(kakao.calls) == MAX_KAKAO_CALLS_PER_REQUEST
        for r in result.routes:
            assert r.buffer_minutes >= 15  # 남는 시간은 복귀 여유로
    assert tried == []  # 호출이 모자란 2곳 시도는 아예 하지 않는다

    # routeCount=1은 호출이 남아 있으므로 그대로 2곳을 만든다
    result, _ = run(req(requestId=1, routeCount=1, mainPlaceId=1, **common), catalog)
    assert result.routes[0].main_place_count == 2
