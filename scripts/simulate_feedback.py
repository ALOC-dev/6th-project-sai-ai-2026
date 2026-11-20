"""가짜 사용자 시뮬레이션: 피드백(선택·리롤·별점)이 쌓이면 추천이 어떻게 바뀌는지 본다.

실행: python -m scripts.simulate_feedback [--users 40] [--days 30] [--seed 7] [--out sim_out]

- 실제 장소 DB(sai_ai.db)의 장소만 복사한 임시 DB로 서버(FastAPI 앱)를 띄우고, 실제 API를 호출한다.
  카카오는 가짜(mock) 클라이언트라 호출 한도를 쓰지 않는다. 원래 DB는 건드리지 않는다.
- 가짜 사용자마다 "숨은 진짜 취향"(장소 품질 + 개인 취향)이 있고, 추천 목록을 보고 고르거나 리롤하거나 별점을 준다.
- 같은 요청 순서로 세 세계를 돌려 비교한다.
    control  : 피드백을 보내지 않음 (개인화·평점 없음)
    current  : 지금 코드 (11/16 결정: 분위기·카테고리 틀 안에서 평점 우선, 베이지안 평점, 개인 선호는 약하게 더하기)
    before   : 11/10 규칙 (선택 +3, PREF_SCALE 3, 평점 단순 평균, 개인 점수와 섞기). --no-before로 끔
- 결과: out/metrics.csv (일별 지표), out/summary.json, out/persona_top.json, out/places.csv
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import random
import shutil
import sqlite3
import tempfile
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from app.clients.kakao import MockKakaoClient
from app.core.codes import Category, Mood
from app.core.config import Settings
from app.db import repository
from app.main import create_app
from app.schemas.places import PlacesRequest
from app.services import preference as pref_mod
from app.services import recommend_places as rp
from app.services.types import PersonalPrefs

KEY = "sim-key"
CAMPUS = {"name": "캠퍼스", "latitude": 37.5838, "longitude": 127.0587}
START_DATE = datetime(2026, 11, 16)
SHOWN_TOP = 5  # 사용자가 실제로 훑어보는 목록 위쪽 개수
REROLL_LIMIT = 3
RATE_PROB = 0.6  # 다녀온 뒤 별점을 남길 확률
REROLL_BELOW = 0.0  # 보이는 장소의 최고 만족도가 이보다 낮으면 리롤
PICKY_REROLL_BELOW = 0.8  # 사용자 4명 중 1명은 까다로움

# 페르소나: 카테고리 선호(요청에 고를 확률)와 좋아하는 분위기
PERSONAS: dict[str, dict] = {
    "카페파": {"cats": {"CAFE": 5, "RESTAURANT": 2, "REST": 1}, "moods": ["CALM", "COZY"]},
    "맛집파": {"cats": {"RESTAURANT": 5, "CAFE": 2, "SHOPPING": 1}, "moods": ["ENERGETIC", "NOISY", "COZY"]},
    "게임파": {"cats": {"PLAY": 5, "ENTERTAINMENT": 2, "RESTAURANT": 1}, "moods": ["NOISY", "ENERGETIC"]},
    "문화파": {"cats": {"ENTERTAINMENT": 5, "CAFE": 2, "REST": 1}, "moods": ["CALM", "ROMANTIC", "HIP"]},
}


@dataclass
class FakeUser:
    user_id: int
    persona: str
    taste: dict[int, float] = field(default_factory=dict)  # placeId → 개인 취향 (숨김)
    reroll_below: float = REROLL_BELOW  # 까다로운 사용자는 더 높다


@dataclass
class World:
    name: str
    client: TestClient
    send_feedback: bool
    metrics: dict[int, dict[str, list[float]]] = field(default_factory=lambda: defaultdict(lambda: defaultdict(list)))
    ratings_sent: int = 0


# ------------------------------------------------------------------ 진짜 만족도 (숨은 값)


TODAY_MOOD_WEIGHT = 0.8  # 그날 고른 분위기에 맞으면 만족도가 오른다 (요청 옵션이 가장 중요)


def true_utility(user: FakeUser, place, quality: dict[int, float], today_moods: list[str] | None = None) -> float:
    liked = set(PERSONAS[user.persona]["moods"])
    pm = {m.value for m in place.moods}
    mood_bonus = 0.3 * len(pm & liked)
    if today_moods:
        mood_bonus += TODAY_MOOD_WEIGHT * len(pm & set(today_moods)) / len(today_moods)
    return quality[place.place_id] + user.taste[place.place_id] + mood_bonus


def star(u: float, rng: random.Random) -> int:
    return max(1, min(5, round(3 + 1.1 * u + rng.gauss(0, 0.5))))


def softmax_pick(items: list, logits: list[float], rng: random.Random):
    m = max(logits)
    w = [math.exp(x - m) for x in logits]
    return rng.choices(items, weights=w, k=1)[0]


# ------------------------------------------------------------------ 이전 규칙 (before 세계에서만 켬)
# 11/10 규칙: 선택 +3, PREF_SCALE 3, 평점 단순 평균, 최종 = (1−α)×전체 + α×개인


def before_base_score(place, distance_m, req):
    w = {"mood": 1.0, "category": 1.0, "rating": 1.0, "price": 1.0, "distance": 1.0}  # 11/10의 같은 가중치
    mood = len(place.moods & set(req.moods)) / len(req.moods)
    category = 1.0 if place.category in req.categories else 0.0
    rating = (place.rating_avg if place.rating_avg is not None else rp.DEFAULT_RATING) / 5.0
    price = (req.max_price - place.price_min) / req.max_price if req.max_price > 0 else 0.0
    price = min(1.0, max(0.0, price))
    dist = min(1.0, distance_m / req.max_distance)
    return w["mood"] * mood + w["category"] * category + w["rating"] * rating + w["price"] * price - w["distance"] * dist


def before_final_score(base, place_id, prefs):
    alpha = prefs.alpha
    if alpha == 0:
        return base
    return (1 - alpha) * base + alpha * math.tanh(prefs.scores.get(place_id, 0.0) / 3.0)


ORIGINAL = (rp.base_score, rp.final_score, pref_mod.PREF_SELECT)


def use_scoring(world_name: str) -> None:
    if world_name == "before":
        rp.base_score, rp.final_score, pref_mod.PREF_SELECT = before_base_score, before_final_score, 3.0
    else:
        rp.base_score, rp.final_score, pref_mod.PREF_SELECT = ORIGINAL


# ------------------------------------------------------------------ 세계 준비


def make_world(name: str, src_db: Path, tmpdir: Path, send_feedback: bool) -> World:
    db = tmpdir / f"{name}.db"
    shutil.copy(src_db, db)
    con = sqlite3.connect(db)
    for t in ("feedback_events", "user_place_pref", "recommendation_shown"):
        try:
            con.execute(f"DELETE FROM {t}")
        except sqlite3.OperationalError:
            pass  # 테이블이 아직 없으면 앱이 만든다
    con.execute("UPDATE places SET rating_avg = NULL, rating_count = 0")
    con.commit()
    con.close()
    settings = Settings(internal_api_key=KEY, database_url=f"sqlite:///{db}", kakao_client="mock")
    app = create_app(settings=settings, kakao=MockKakaoClient())
    client = TestClient(app)
    client.__enter__()
    client.headers.update({"X-Internal-Api-Key": KEY})
    return World(name=name, client=client, send_feedback=send_feedback)


def body_common(request_id: int, user_ids: list[int], cats: list[str], moods: list[str], start: datetime, minutes: int, exclude: list[int]) -> dict:
    return {
        "requestId": request_id,
        "userIds": user_ids,
        "categories": cats,
        "moods": moods,
        "headcount": len(user_ids),
        "maxPrice": 20000,
        "maxDistance": 1500,
        "freeTimeStartAt": start.isoformat(),
        "freeTimeEndAt": (start + timedelta(minutes=minutes)).isoformat(),
        "start": CAMPUS,
        "end": CAMPUS,
        "excludePlaceIds": exclude,
    }


def post_feedback(world: World, **body) -> None:
    if not world.send_feedback:
        return
    body.setdefault("occurredAt", body.pop("at").isoformat())
    r = world.client.post("/ai/v1/feedback", json=body)
    assert r.status_code == 204, r.text
    if body["type"] == "RATING":
        world.ratings_sent += 1


# ------------------------------------------------------------------ 혼자 (추천 탭: /places)


def solo_session(world: World, user: FakeUser, req_rng: random.Random, act_rng: random.Random, ctx: dict) -> None:
    catalog = world.client.app.state.catalog
    quality = ctx["quality"]
    day = ctx["day"]
    cats, moods, start, minutes = ctx["solo_params"][(day, user.user_id)]
    exclude: list[int] = []
    rerolls = 0
    first = True
    while True:
        rid = ctx["next_rid"]()
        body = body_common(rid, [user.user_id], cats, moods, start, minutes, exclude)
        places = world.client.post("/ai/v1/places", json=body).json()["places"]
        if not places:
            break
        shown = places[:SHOWN_TOP]
        utils = [true_utility(user, catalog.by_id[p["placeId"]], quality, moods) for p in shown]
        if first:
            # 정답(이 요청에서 갈 수 있는 모든 장소 중 사용자의 진짜 최고)과 비교
            feasible = rp.recommend_places(PlacesRequest(**body), catalog, PersonalPrefs())
            best = max(true_utility(user, sp.place, quality, moods) for sp in feasible)
            fu = sorted((true_utility(user, sp.place, quality, moods) for sp in feasible), reverse=True)
            top_true = {sp.place.place_id for sp in sorted(feasible, key=lambda sp: -true_utility(user, sp.place, quality, moods))[:3]}
            m = world.metrics[day]
            m["top1_utility"].append(utils[0])
            m["top5_mean_utility"].append(sum(utils) / len(utils))
            m["regret"].append(best - utils[0])
            m["hit3_in_top5"].append(len(top_true & {p["placeId"] for p in shown}) / min(3, len(fu)))
            m["top1_mood_match"].append(len({x.value for x in catalog.by_id[shown[0]["placeId"]].moods} & set(moods)) / len(moods))
            with world.client.app.state.session_factory() as s:
                m["alpha"].append(repository.load_personal_prefs(s, [user.user_id]).alpha)
            first = False
        if max(utils) < user.reroll_below and rerolls < REROLL_LIMIT and len(places) > SHOWN_TOP - 1:
            post_feedback(world, userIds=[user.user_id], requestId=rid, type="REROLL", placeIds=[p["placeId"] for p in shown], at=start)
            exclude += [p["placeId"] for p in shown]
            rerolls += 1
            continue
        # 위쪽일수록 잘 고르는 위치 편향 + 진짜 만족도
        pick = softmax_pick(shown, [2.0 * u - 0.3 * i for i, u in enumerate(utils)], act_rng)
        u = true_utility(user, catalog.by_id[pick["placeId"]], quality, moods)
        world.metrics[day]["chosen_utility"].append(u)
        post_feedback(world, userIds=[user.user_id], requestId=rid, type="SELECT", placeIds=[pick["placeId"]], at=start)
        if act_rng.random() < RATE_PROB:
            post_feedback(world, userIds=[user.user_id], requestId=rid, type="RATING", placeIds=[pick["placeId"]], rating=star(u, act_rng), at=start + timedelta(minutes=minutes))
        break
    world.metrics[day]["rerolls"].append(rerolls)


# ------------------------------------------------------------------ 채팅방 (/recommendations, routeCount=3)


def group_session(world: World, members: list[FakeUser], act_rng: random.Random, ctx: dict, params) -> None:
    catalog = world.client.app.state.catalog
    quality = ctx["quality"]
    day = ctx["day"]
    cats, moods, start, minutes = params
    ids = [u.user_id for u in members]
    exclude: list[int] = []
    rerolls = 0
    while True:
        rid = ctx["next_rid"]()
        body = body_common(rid, ids, cats, moods, start, minutes, exclude) | {"routeCount": 3, "mainPlaceId": None}
        routes = world.client.post("/ai/v1/recommendations", json=body).json().get("routes", [])
        if not routes:
            break
        route_pids = [[s["placeId"] for s in r["segments"] if s["segmentType"] == "STAY"] for r in routes]
        group_u = [
            sum(true_utility(m, catalog.by_id[pid], quality, moods) for m in members for pid in pids) / (len(members) * len(pids))
            for pids in route_pids
        ]
        if rerolls == 0:
            world.metrics[day]["group_best_route_utility"].append(max(group_u))
        if max(group_u) < max(m.reroll_below for m in members) - 0.4 and rerolls < REROLL_LIMIT:
            shown = [pid for pids in route_pids for pid in pids]
            post_feedback(world, userIds=ids, requestId=rid, type="REROLL", placeIds=list(dict.fromkeys(shown)), at=start)
            exclude += shown
            rerolls += 1
            continue
        idx = softmax_pick(list(range(len(routes))), [2.0 * g for g in group_u], act_rng)
        pids = route_pids[idx]
        post_feedback(world, userIds=ids, requestId=rid, type="SELECT", placeIds=pids, at=start)
        for m in members:
            if act_rng.random() < RATE_PROB:
                u = true_utility(m, catalog.by_id[pids[0]], quality, moods)
                post_feedback(world, userIds=[m.user_id], requestId=rid, type="RATING", placeIds=[pids[0]], rating=star(u, act_rng), at=start + timedelta(minutes=minutes))
        break
    world.metrics[day]["group_rerolls"].append(rerolls)


# ------------------------------------------------------------------ 실행


def sample_request(user: FakeUser, rng: random.Random):
    p = PERSONAS[user.persona]
    cats_w = p["cats"]
    n_cat = 1 if rng.random() < 0.7 else 2
    cats: list[str] = []
    while len(cats) < n_cat:
        c = rng.choices(list(cats_w), weights=list(cats_w.values()))[0]
        if c not in cats:
            cats.append(c)
    moods = rng.sample(p["moods"], k=1 if rng.random() < 0.6 else min(2, len(p["moods"])))
    return cats, moods


def run(users_n: int, days: int, seed: int, out: Path, src_db: Path, with_before: bool) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    tmpdir = Path(tempfile.mkdtemp(prefix="sai_sim_"))
    world_names = ["control"] + (["before"] if with_before else []) + ["current"]
    worlds = {n: make_world(n, src_db, tmpdir, send_feedback=(n != "control")) for n in world_names}
    catalog = worlds["current"].client.app.state.catalog

    rng = random.Random(seed)
    # 장소의 숨은 품질 (모든 사용자 공통)과 사용자별 개인 취향
    quality = {p.place_id: rng.gauss(0, 0.8) for p in catalog.places}
    persona_names = list(PERSONAS)
    users = []
    for i in range(users_n):
        u = FakeUser(user_id=1001 + i, persona=persona_names[i % len(persona_names)])
        u.taste = {p.place_id: rng.gauss(0, 0.6) for p in catalog.places}
        if i % 4 == 3:
            u.reroll_below = PICKY_REROLL_BELOW
        users.append(u)

    # 요청 내용은 세 세계가 똑같이 받도록 미리 뽑는다
    plan: list[tuple[int, list]] = []
    solo_params: dict = {}
    for day in range(days):
        date = START_DATE + timedelta(days=day)
        sessions = []
        active = [u for u in users if rng.random() < 0.6]
        rng.shuffle(active)
        while active:
            if len(active) >= 3 and rng.random() < 0.25:
                k = rng.choice([2, 3, 4]) if len(active) >= 4 else len(active)
                members, active = active[:k], active[k:]
                cats: list[str] = []
                moods: list[str] = []
                for m in members:
                    c, md = sample_request(m, rng)
                    cats += [x for x in c if x not in cats]
                    moods += [x for x in md if x not in moods]
                start = date.replace(hour=rng.choice([11, 12, 13, 14]))
                sessions.append(("group", members, (cats[:3], moods[:3], start, rng.choice([150, 180, 240]))))
            else:
                u = active.pop()
                c, md = sample_request(u, rng)
                start = date.replace(hour=rng.choice([10, 11, 12, 13, 14, 15]))
                solo_params[(day, u.user_id)] = (c, md, start, rng.choice([90, 120, 180]))
                sessions.append(("solo", [u], None))
        plan.append((day, sessions))

    for name, world in worlds.items():
        use_scoring(name)
        act_rng = random.Random(seed * 1000 + 1)
        rid = [0]

        def next_rid():
            rid[0] += 1
            return rid[0]

        for day, sessions in plan:
            ctx = {"quality": quality, "day": day, "solo_params": solo_params, "next_rid": next_rid}
            for kind, members, params in sessions:
                if kind == "solo":
                    solo_session(world, members[0], None, act_rng, ctx)
                else:
                    group_session(world, members, act_rng, ctx, params)
        print(f"[{name}] requests={rid[0]} ratings={world.ratings_sent}")
    use_scoring("current")

    # ---------------- 저장
    keys = sorted({k for w in worlds.values() for d in w.metrics.values() for k in d})
    with open(out / "metrics.csv", "w", newline="", encoding="utf-8") as f:
        wr = csv.writer(f)
        wr.writerow(["world", "day", *keys, "n_solo"])
        for name, w in worlds.items():
            for day in range(days):
                d = w.metrics[day]
                wr.writerow([name, day + 1, *[round(sum(d[k]) / len(d[k]), 4) if d[k] else "" for k in keys], len(d["regret"])])

    def window(w: World, lo: int, hi: int, key: str) -> float | None:
        vals = [v for day in range(lo, hi) for v in w.metrics[day][key]]
        return round(sum(vals) / len(vals), 3) if vals else None

    first, last = (0, min(5, days)), (max(0, days - 5), days)
    summary = {
        "config": {"users": users_n, "days": days, "seed": seed, "places": len(catalog), "personas": persona_names},
        "worlds": {
            name: {
                key: {"first5": window(w, *first, key), "last5": window(w, *last, key)}
                for key in keys
            }
            | {"ratings_sent": w.ratings_sent}
            for name, w in worlds.items()
        },
    }

    # 장소별: 숨은 품질 vs 쌓인 평점
    with worlds["current"].client.app.state.session_factory() as s:
        from app.db.models import PlaceRow

        rows = {r.place_id: r for r in s.query(PlaceRow).all()}
    with open(out / "places.csv", "w", newline="", encoding="utf-8") as f:
        wr = csv.writer(f)
        wr.writerow(["placeId", "name", "category", "true_quality", "rating_avg", "rating_count"])
        for p in catalog.places:
            r = rows[p.place_id]
            wr.writerow([p.place_id, p.name, p.category.value, round(quality[p.place_id], 3), round(r.rating_avg, 3) if r.rating_avg else "", r.rating_count])

    # 같은 질문에 대한 페르소나 대표 사용자 1명의 추천 (첫날 vs 마지막 날 상태)
    persona_top = {}
    probe_date = START_DATE + timedelta(days=days)
    for persona in persona_names:
        u = next(x for x in users if x.persona == persona)
        cats = [max(PERSONAS[persona]["cats"], key=PERSONAS[persona]["cats"].get)]
        body = body_common(10**9, [u.user_id], cats, PERSONAS[persona]["moods"][:1], probe_date.replace(hour=12), 180, [])
        entry = {"userId": u.user_id, "categories": cats, "moods": PERSONAS[persona]["moods"][:1]}
        feasible = rp.recommend_places(PlacesRequest(**body), catalog, PersonalPrefs())
        entry["true_best"] = [
            {"placeId": sp.place.place_id, "name": sp.place.name, "utility": round(true_utility(u, sp.place, quality, entry["moods"]), 2)}
            for sp in sorted(feasible, key=lambda sp: -true_utility(u, sp.place, quality, entry["moods"]))[:5]
        ]
        for name, w in worlds.items():
            use_scoring(name)
            places = w.client.post("/ai/v1/places", json=body).json()["places"][:5]
            with w.client.app.state.session_factory() as s:
                prefs = repository.load_personal_prefs(s, [u.user_id])
            entry[name] = {
                "alpha": round(prefs.alpha, 3),
                "top5": [
                    {
                        "placeId": p["placeId"],
                        "name": p["placeName"],
                        "rating": round(p["rating"], 2) if p["rating"] else None,
                        "personal": round(prefs.scores.get(p["placeId"], 0.0), 2),
                        "utility": round(true_utility(u, catalog.by_id[p["placeId"]], quality, entry["moods"]), 2),
                    }
                    for p in places
                ],
            }
        persona_top[persona] = entry
    use_scoring("current")

    (out / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "persona_top.json").write_text(json.dumps(persona_top, ensure_ascii=False, indent=2), encoding="utf-8")
    for w in worlds.values():
        w.client.__exit__(None, None, None)
    shutil.rmtree(tmpdir, ignore_errors=True)
    return summary


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--users", type=int, default=40)
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--db", type=Path, default=Path("sai_ai.db"), help="장소를 복사해 올 DB (원본은 바뀌지 않음)")
    ap.add_argument("--out", type=Path, default=Path("sim_out"))
    ap.add_argument("--no-before", action="store_true")
    a = ap.parse_args()
    summary = run(a.users, a.days, a.seed, a.out, a.db, not a.no_before)
    for name, w in summary["worlds"].items():
        print(name, {k: v for k, v in w.items() if k in ("regret", "top1_utility", "rerolls", "hit3_in_top5")})


if __name__ == "__main__":
    main()
