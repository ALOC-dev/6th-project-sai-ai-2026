"""DB 읽기·쓰기는 여기에 모은다. 카카오 결과는 절대 저장하지 않는다 (가이드 3절)."""

from collections.abc import Iterable
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.codes import Category, Mood, SubType
from app.db.models import (
    FeedbackEventRow,
    PlaceRow,
    RecommendationShownRow,
    UserPlacePrefRow,
)
from app.services.types import PersonalPrefs, Place, split_uncertain_name

# 서버가 SELECT를 받을 때 스스로 기록하는 내부 이벤트 종류 (API 입력값이 아님)
NOT_SELECTED = "NOT_SELECTED"


def row_to_place(row: PlaceRow) -> Place:
    name, hours_uncertain, price_uncertain = split_uncertain_name(row.name)
    return Place(
        place_id=row.place_id,
        name=name,
        hours_uncertain=hours_uncertain,
        price_uncertain=price_uncertain,
        category=Category(row.category_code),
        sub_type=SubType(row.sub_type) if row.sub_type else None,
        latitude=row.latitude,
        longitude=row.longitude,
        road_address=row.road_address,
        price_min=row.price_min,
        price_max=row.price_max,
        capacity=row.capacity,
        stay_min_minutes=row.stay_min_minutes,
        kakao_place_id=row.kakao_place_id,
        place_url=row.place_url,
        rating_avg=row.rating_avg,
        rating_count=row.rating_count,
        moods=frozenset(Mood(m.mood_code) for m in row.moods),
        hours={h.day_of_week: (h.open_time, h.close_time) for h in row.hours},
        breaks={h.day_of_week: (h.break_start, h.break_end) for h in row.hours
                if h.break_start is not None and h.break_end is not None},
    )


def load_all_places(session: Session) -> list[Place]:
    rows = session.scalars(select(PlaceRow).order_by(PlaceRow.place_id)).all()
    return [row_to_place(r) for r in rows]


def load_personal_prefs(session: Session, user_ids: list[int]) -> PersonalPrefs:
    """참여자 개인 점수의 평균. 행동이 없는 장소는 0점으로 본다."""
    if not user_ids:
        return PersonalPrefs()
    rows = session.scalars(select(UserPlacePrefRow).where(UserPlacePrefRow.user_id.in_(user_ids))).all()
    totals: dict[int, float] = {}
    for r in rows:
        totals[r.place_id] = totals.get(r.place_id, 0.0) + r.score
    n_users = len(user_ids)
    scores = {pid: s / n_users for pid, s in totals.items()}
    # 행동 수 n: 장소 개수가 아니라 (요청, 행동 종류) 단위로 센다. 리롤 1번에 장소 6곳이어도 1회.
    # 서버가 계산한 미선택 감점(NOT_SELECTED)은 사용자 행동이 아니므로 세지 않는다.
    actions = (
        select(FeedbackEventRow.user_id, FeedbackEventRow.request_id, FeedbackEventRow.type)
        .where(FeedbackEventRow.user_id.in_(user_ids))
        .where(FeedbackEventRow.type != NOT_SELECTED)
        .distinct()
        .subquery()
    )
    action_total = session.scalar(select(func.count()).select_from(actions)) or 0
    return PersonalPrefs(scores=scores, action_count=action_total / n_users)


def record_shown(session: Session, request_id: int, shown: Iterable[tuple[int, int | None, bool]]) -> None:
    """보여준 장소 기록 (placeId, routeOrder, isMain). 미선택 감점·리롤 계산용.

    같은 requestId로 여러 번 추천하면(리롤) 회차 번호(batch_no)를 1씩 올려 루트를 회차별로 가른다.
    """
    last = session.scalar(
        select(func.max(RecommendationShownRow.batch_no)).where(RecommendationShownRow.request_id == request_id)
    )
    batch_no = (last or 0) + 1
    for place_id, route_order, is_main in shown:
        session.add(
            RecommendationShownRow(
                request_id=request_id, place_id=place_id, route_order=route_order, is_main=is_main, batch_no=batch_no
            )
        )


def add_feedback_event(
    session: Session,
    *,
    user_id: int,
    request_id: int,
    type_: str,
    place_id: int,
    value: float | None,
    occurred_at: datetime,
) -> None:
    session.add(
        FeedbackEventRow(
            user_id=user_id,
            request_id=request_id,
            type=type_,
            place_id=place_id,
            value=value,
            occurred_at=occurred_at,
        )
    )


def add_pref_score(session: Session, user_id: int, place_id: int, delta: float, now: datetime) -> None:
    row = session.get(UserPlacePrefRow, (user_id, place_id))
    if row is None:
        row = UserPlacePrefRow(user_id=user_id, place_id=place_id, score=0.0, updated_at=now)
        session.add(row)
    row.score = (row.score or 0.0) + delta
    row.updated_at = now


def not_selected_place_ids(session: Session, request_id: int, chosen: Iterable[int]) -> list[int]:
    """SELECT 때 미선택 감점을 줄 장소: 고른 루트가 나온 회차의 다른 루트 장소.

    - 고른 장소가 든 루트(같은 회차, 같은 routeOrder)의 장소는 모두 뺀다.
      탭은 메인 1곳만, 채팅방은 루트 장소 전부를 보내므로 어느 쪽이든 같은 루트의 P2가 감점되지 않는다.
    - 리롤 전 회차에서 보여준 장소는 이미 REROLL −0.5를 받았으므로 다시 감점하지 않는다.
    - 고른 장소가 기록에 없으면(목록에서 바로 고른 경우 등) 마지막 회차를 기준으로 한다.
    """
    rows = session.execute(
        select(RecommendationShownRow.place_id, RecommendationShownRow.route_order, RecommendationShownRow.batch_no)
        .where(RecommendationShownRow.request_id == request_id)
        .order_by(RecommendationShownRow.id)
    ).all()
    if not rows:
        return []
    chosen = set(chosen)
    batches = [r.batch_no or 0 for r in rows]  # 01/02 전 행(NULL)은 한 회차(0)로 본다
    hit = [b for r, b in zip(rows, batches) if r.place_id in chosen]
    batch = max(hit) if hit else max(batches)
    in_batch = [r for r, b in zip(rows, batches) if b == batch]
    chosen_routes = {r.route_order for r in in_batch if r.place_id in chosen}
    keep = {r.place_id for r in in_batch if r.route_order in chosen_routes} | chosen
    return list(dict.fromkeys(r.place_id for r in in_batch if r.place_id not in keep))


def has_event(session: Session, *, user_id: int, request_id: int, type_: str, place_id: int | None = None) -> bool:
    q = select(FeedbackEventRow.id).where(
        FeedbackEventRow.user_id == user_id,
        FeedbackEventRow.request_id == request_id,
        FeedbackEventRow.type == type_,
    )
    if place_id is not None:
        q = q.where(FeedbackEventRow.place_id == place_id)
    return session.scalar(q.limit(1)) is not None


def last_rating(session: Session, user_id: int, place_id: int) -> int | None:
    """그 사용자가 그 장소에 마지막으로 준 별점. 없으면 None."""
    value = session.scalar(
        select(FeedbackEventRow.value)
        .where(
            FeedbackEventRow.user_id == user_id,
            FeedbackEventRow.place_id == place_id,
            FeedbackEventRow.type == "RATING",
        )
        .order_by(FeedbackEventRow.id.desc())
        .limit(1)
    )
    return int(value) if value is not None else None


def apply_rating(session: Session, place_id: int, rating: int, previous: int | None = None) -> PlaceRow | None:
    """장소 평균 갱신. previous가 있으면 같은 사용자의 예전 별점을 새 별점으로 바꾼다(개수는 그대로)."""
    row = session.get(PlaceRow, place_id)
    if row is None:
        return None
    count = row.rating_count or 0
    avg = row.rating_avg or 0.0
    if previous is not None and count > 0:
        row.rating_avg = (avg * count - previous + rating) / count
    else:
        row.rating_avg = (avg * count + rating) / (count + 1)
        row.rating_count = count + 1
    return row
