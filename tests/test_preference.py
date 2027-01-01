"""별점·선호도 시스템 (가이드 5.3) 테스트."""

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db import repository
from app.db.models import FeedbackEventRow, PlaceRow, UserPlacePrefRow
from tests.conftest import base_request

T = "2026-11-16T12:00:00"


def fb(**kw) -> dict:
    body = {"userIds": [1], "requestId": 1, "type": "SELECT", "placeIds": [1], "occurredAt": T}
    body.update(kw)
    return body


def post(client: TestClient, **kw) -> None:
    r = client.post("/ai/v1/feedback", json=fb(**kw))
    assert r.status_code == 204, r.text


def scores(client: TestClient, user_id: int) -> dict[int, float]:
    with client.app.state.session_factory() as s:
        rows = s.scalars(select(UserPlacePrefRow).where(UserPlacePrefRow.user_id == user_id)).all()
        return {r.place_id: r.score for r in rows}


def place_row(client: TestClient, place_id: int) -> PlaceRow:
    with client.app.state.session_factory() as s:
        return s.get(PlaceRow, place_id)


def test_select_gives_plus1_to_all_participants(client: TestClient):
    post(client, userIds=[1, 2, 3], placeIds=[2])
    for uid in (1, 2, 3):
        assert scores(client, uid) == {2: 1.0}


def test_multi_place_route_select_is_logged_only(client: TestClient):
    post(client, userIds=[1, 2], placeIds=[1, 3])
    assert scores(client, 1) == {}
    with client.app.state.session_factory() as s:
        assert len(s.scalars(select(FeedbackEventRow)).all()) == 4  # 2명 × 2곳 기록은 남는다


def test_duplicate_select_is_counted_once(client: TestClient):
    post(client)
    post(client)
    assert scores(client, 1) == {1: 1.0}


def test_reroll_minus_half_each_shown_place(client: TestClient):
    post(client, type="REROLL", placeIds=[1, 2, 3])
    assert scores(client, 1) == {1: -0.5, 2: -0.5, 3: -0.5}


def test_rating_formula_and_place_average(client: TestClient):
    for uid, r in ((1, 5), (2, 1), (3, 3)):
        post(client, userIds=[uid], type="RATING", placeIds=[4], rating=r)
    assert scores(client, 1) == {4: 4.0}
    assert scores(client, 2) == {4: -4.0}
    assert scores(client, 3) == {4: 0.0}
    row = place_row(client, 4)
    assert row.rating_count == 4  # 시드 1개 + 3명
    assert row.rating_avg == (4.0 + 5 + 1 + 3) / 4


def test_rerating_replaces_previous(client: TestClient):
    post(client, type="RATING", placeIds=[4], rating=5)
    post(client, requestId=2, type="RATING", placeIds=[4], rating=2)
    assert scores(client, 1) == {4: -2.0}  # +4 → −2 (합산이 아니라 교체)
    row = place_row(client, 4)
    assert row.rating_count == 2
    assert row.rating_avg == (4.0 + 2) / 2
    # API 응답의 평점도 바로 바뀐다
    places = client.post("/ai/v1/places", json=base_request(categories=["PLAY"])).json()["places"]
    assert next(p for p in places if p["placeId"] == 4)["rating"] == 3.0


def test_same_rating_resent_changes_nothing(client: TestClient):
    post(client, type="RATING", placeIds=[4], rating=4)
    post(client, type="RATING", placeIds=[4], rating=4)
    assert scores(client, 1) == {4: 2.0}
    assert place_row(client, 4).rating_count == 2


def test_not_selected_routes_get_minus_half(client: TestClient):
    body = base_request(requestId=500, routeCount=3, userIds=[1, 2], categories=["CAFE", "RESTAURANT", "PLAY"])
    routes = client.post("/ai/v1/recommendations", json=body).json()["routes"]
    assert len(routes) >= 2
    route_places = [[s["placeId"] for s in r["segments"] if s["segmentType"] == "STAY"] for r in routes]
    chosen = route_places[0]
    others = {pid for rp in route_places[1:] for pid in rp if pid not in chosen}
    assert others
    post(client, userIds=[1, 2], requestId=500, placeIds=chosen)
    post(client, userIds=[1, 2], requestId=500, placeIds=chosen)  # 재전송해도 감점은 1번
    for uid in (1, 2):
        sc = scores(client, uid)
        for pid in others:
            assert sc[pid] == -0.5
        if len(chosen) == 1:
            assert sc[chosen[0]] == 1.0


def test_not_selected_is_not_counted_as_action(client: TestClient):
    body = base_request(requestId=600, routeCount=3, userIds=[1], categories=["CAFE", "RESTAURANT", "PLAY"])
    routes = client.post("/ai/v1/recommendations", json=body).json()["routes"]
    chosen = [s["placeId"] for s in routes[0]["segments"] if s["segmentType"] == "STAY"]
    post(client, requestId=600, placeIds=chosen)
    with client.app.state.session_factory() as s:
        prefs = repository.load_personal_prefs(s, [1])
    assert prefs.action_count == 1


def test_rating_outweighs_select(client: TestClient):
    # 골라서 가 봤는데 별점 2점: 선택 +1보다 별점 −2가 커서 개인 점수는 음수
    post(client, placeIds=[4])
    post(client, type="RATING", placeIds=[4], rating=2)
    assert scores(client, 1) == {4: -1.0}


def test_bayesian_rating_damps_few_ratings():
    from app.services.recommend_places import bayesian_rating

    assert bayesian_rating(None, 0) == 3.0
    assert bayesian_rating(5.0, 1) == (5 + 3 * 5) / 6  # 별점 1개 5점 → 3.33
    few, many = bayesian_rating(4.5, 2), bayesian_rating(4.29, 34)
    assert few < many  # 2개로 4.5인 곳이 34개로 4.29인 곳보다 낮게


def test_personal_weight_is_bounded():
    from app.core.constants import PREF_WEIGHT
    from app.services.recommend_places import final_score
    from app.services.types import PersonalPrefs

    prefs = PersonalPrefs(scores={1: 1000.0, 2: -1000.0}, action_count=10**6)
    assert final_score(2.0, 1, prefs) <= 2.0 + PREF_WEIGHT
    assert final_score(2.0, 2, prefs) >= 2.0 - PREF_WEIGHT
    assert final_score(2.0, 3, prefs) == 2.0  # 행동 없는 장소는 그대로


# ------------------------------------------------ 분위기·카테고리 틀 안에서 평점 (11/16)


def _rank(places, prefs=None, **kw):
    from app.schemas.recommendations import RecommendationsRequest
    from app.services.recommend_places import recommend_places
    from app.services.types import PlaceCatalog

    kw.setdefault("routeCount", 3)
    r = RecommendationsRequest.model_validate(base_request(**kw))
    return [sp.place.place_id for sp in recommend_places(r, PlaceCatalog(places), prefs)]


def test_mood_frame_comes_before_everything_else():
    from app.core.codes import Category, Mood
    from app.services.types import PersonalPrefs
    from tests.conftest import make_place

    places = [
        # 분위기가 안 맞지만 가깝고, 싸고, 평점 5점에 개인 선호도 최고
        make_place(1, Category.CAFE, 50, moods=frozenset({Mood.HIP}), price_min=0, rating_avg=5.0, rating_count=100),
        # 분위기는 맞지만 멀고, 비싸고, 평점 1점
        make_place(2, Category.CAFE, 1900, moods=frozenset({Mood.CALM}), price_min=15000, rating_avg=1.0, rating_count=100),
    ]
    prefs = PersonalPrefs(scores={1: 100.0, 2: -100.0}, action_count=1000)
    assert _rank(places, prefs, moods=["CALM"]) == [2, 1]
    # 둘 다 요청하면 일치 수가 같아져서 다른 항으로 정해진다
    assert _rank(places, prefs, moods=["CALM", "HIP"]) == [1, 2]


def test_more_matched_moods_first():
    from app.core.codes import Category, Mood
    from tests.conftest import make_place

    places = [
        make_place(1, Category.CAFE, 100, moods=frozenset({Mood.CALM}), rating_avg=5.0, rating_count=50),
        make_place(2, Category.CAFE, 900, moods=frozenset({Mood.CALM, Mood.COZY})),
    ]
    assert _rank(places, moods=["CALM", "COZY"]) == [2, 1]


def test_rating_decides_within_frame():
    from app.core.codes import Category
    from tests.conftest import make_place

    places = [
        make_place(1, Category.CAFE, 200, rating_avg=3.0, rating_count=30),  # 더 가깝지만 평점 낮음
        make_place(2, Category.CAFE, 700, rating_avg=4.5, rating_count=30),
    ]
    assert _rank(places) == [2, 1]


def record(client: TestClient, request_id: int, routes: list[list[int]]) -> None:
    """루트 추천 한 회차를 기록한 것처럼 넣는다. routes[i] = routeOrder i+1의 장소들."""
    with client.app.state.session_factory() as s:
        repository.record_shown(s, request_id, [(pid, i + 1, True) for i, pids in enumerate(routes) for pid in pids])
        s.commit()


def test_tab_main_only_select_does_not_penalize_same_route_p2(client: TestClient):
    """탭: 루트가 메인(1)+P2(5)인데 BE는 메인만 보낸다 → 메인 +1, P2는 감점 없음."""
    record(client, 700, [[1, 5]])
    post(client, requestId=700, placeIds=[1])
    assert scores(client, 1) == {1: 1.0}


def test_chat_two_place_route_select_penalizes_only_other_routes(client: TestClient):
    """채팅방: 루트 장소 전부를 보낸다 → 고른 루트는 기록만, 다른 루트 장소만 −0.5."""
    record(client, 701, [[1, 5], [2], [3, 4]])
    post(client, userIds=[1, 2], requestId=701, placeIds=[1, 5])
    for uid in (1, 2):
        assert scores(client, uid) == {2: -0.5, 3: -0.5, 4: -0.5}


def test_chat_partial_route_select_keeps_whole_route(client: TestClient):
    """2곳 루트 중 1곳만 와도 같은 루트의 다른 장소는 감점하지 않는다."""
    record(client, 702, [[1, 5], [2]])
    post(client, requestId=702, placeIds=[5])
    assert scores(client, 1) == {5: 1.0, 2: -0.5}


def test_rerolled_batch_is_not_penalized_again(client: TestClient):
    """리롤 전 회차 장소는 REROLL −0.5만 받고, SELECT 때 미선택 감점을 또 받지 않는다."""
    record(client, 703, [[1], [2], [3]])
    post(client, requestId=703, type="REROLL", placeIds=[1, 2, 3])
    record(client, 703, [[4], [5, 6]])  # 같은 requestId로 다시 추천 (routeOrder 1·2가 되풀이됨)
    post(client, requestId=703, placeIds=[4])
    assert scores(client, 1) == {1: -0.5, 2: -0.5, 3: -0.5, 4: 1.0, 5: -0.5, 6: -0.5}


def test_shown_batch_no_column_is_added_to_old_db(tmp_path):
    """01/02 전 DB(recommendation_shown에 batch_no 없음)도 서버 시작 때 칸이 붙고, 옛 행은 한 회차로 본다."""
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import Session

    from app.db.session import init_db

    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with engine.begin() as c:
        c.execute(text("CREATE TABLE recommendation_shown (id INTEGER PRIMARY KEY, request_id BIGINT, place_id BIGINT, route_order INTEGER, is_main BOOLEAN)"))
        c.execute(text("INSERT INTO recommendation_shown (request_id, place_id, route_order, is_main) VALUES (9, 1, 1, 1), (9, 5, 1, 1), (9, 2, 2, 1)"))
    init_db(engine)
    with Session(engine) as s:
        assert repository.not_selected_place_ids(s, 9, [1]) == [2]
        repository.record_shown(s, 9, [(3, 1, True)])
        s.commit()
        assert s.execute(text("SELECT batch_no FROM recommendation_shown WHERE place_id = 3")).scalar() == 1
    engine.dispose()
