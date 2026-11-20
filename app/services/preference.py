"""피드백 → 개인 선호도 반영 (가이드 5.3).

| 행동 | 개인 점수 (장소당) |
| SELECT 장소 1곳 | +1 (userIds 전원) |
| SELECT 장소 2곳 이상 루트 | 0 (기록만) |
| SELECT 때 같은 요청에서 보여줬지만 고르지 않은 장소 | -0.5 (요청·사용자당 1번) |
| REROLL | 보여준 장소 -0.5 |
| RATING r | (r-3)×2 = -4~+4 (가장 큰 비중), 같은 장소를 다시 평가하면 예전 별점을 바꾼다 |

같은 (사용자, 요청, 종류, 장소)가 다시 오면(백엔드 재시도 등) 점수를 두 번 올리지 않는다.
값은 app/core/constants.py의 PREF_* 상수.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.core.codes import FeedbackType
from app.core.constants import PREF_NOT_SELECTED, PREF_REROLL, PREF_SELECT
from app.db import repository
from app.db.repository import NOT_SELECTED
from app.schemas.feedback import FeedbackRequest
from app.services.types import PlaceCatalog

KST = timezone(timedelta(hours=9))


def now_kst() -> datetime:
    return datetime.now(KST).replace(tzinfo=None, microsecond=0)


def rating_delta(rating: int) -> float:
    return float((rating - 3) * 2)


def score_delta(req: FeedbackRequest) -> float | None:
    """장소 1곳당 점수 변화. None이면 기록만 하고 점수는 바꾸지 않는다."""
    if req.type == FeedbackType.SELECT:
        # 채팅방에서 장소 2곳 이상인 루트를 고른 경우는 반영하지 않는다
        return PREF_SELECT if len(req.place_ids) == 1 else None
    if req.type == FeedbackType.REROLL:
        return PREF_REROLL
    if req.type == FeedbackType.RATING:
        return rating_delta(req.rating)  # type: ignore[arg-type]
    return None


def apply_feedback(session: Session, req: FeedbackRequest, catalog: PlaceCatalog) -> None:
    """원본 로그(feedback_events)를 남기고 개인 점수·장소 평점을 갱신한다. 커밋은 호출한 쪽이 한다."""
    if req.type == FeedbackType.RATING:
        _apply_rating(session, req, catalog)
        return

    now = now_kst()
    delta = score_delta(req)
    for user_id in req.user_ids:
        for place_id in req.place_ids:
            if repository.has_event(
                session, user_id=user_id, request_id=req.request_id, type_=req.type.value, place_id=place_id
            ):
                continue  # 같은 피드백 재전송
            repository.add_feedback_event(
                session,
                user_id=user_id,
                request_id=req.request_id,
                type_=req.type.value,
                place_id=place_id,
                value=delta,
                occurred_at=req.occurred_at,
            )
            if delta is not None and place_id in catalog.by_id:
                repository.add_pref_score(session, user_id, place_id, delta, now)

    if req.type == FeedbackType.SELECT:
        _apply_not_selected(session, req, catalog, now)


def _apply_not_selected(session: Session, req: FeedbackRequest, catalog: PlaceCatalog, now: datetime) -> None:
    """같은 요청에서 보여줬는데 고르지 않은 장소 −0.5. 루트 추천(recommendation_shown)이 있던 요청만 해당."""
    shown = repository.shown_place_ids(session, req.request_id)
    chosen = set(req.place_ids)
    others = [pid for pid in shown if pid not in chosen]
    if not others:
        return
    for user_id in req.user_ids:
        if repository.has_event(session, user_id=user_id, request_id=req.request_id, type_=NOT_SELECTED):
            continue  # 요청당 한 번만
        for place_id in others:
            repository.add_feedback_event(
                session,
                user_id=user_id,
                request_id=req.request_id,
                type_=NOT_SELECTED,
                place_id=place_id,
                value=PREF_NOT_SELECTED,
                occurred_at=req.occurred_at,
            )
            if place_id in catalog.by_id:
                repository.add_pref_score(session, user_id, place_id, PREF_NOT_SELECTED, now)


def _apply_rating(session: Session, req: FeedbackRequest, catalog: PlaceCatalog) -> None:
    """별점: 개인 점수 (r−3)×2 + 장소 평균. 같은 사용자가 같은 장소를 다시 평가하면 예전 별점을 바꾼다."""
    now = now_kst()
    place_id = req.place_ids[0]
    rating: int = req.rating  # type: ignore[assignment]
    row = None
    for user_id in req.user_ids:
        previous = repository.last_rating(session, user_id, place_id)
        if previous == rating:
            continue  # 같은 별점 재전송: 바뀌는 것 없음
        repository.add_feedback_event(
            session,
            user_id=user_id,
            request_id=req.request_id,
            type_=req.type.value,
            place_id=place_id,
            value=float(rating),
            occurred_at=req.occurred_at,
        )
        if place_id not in catalog.by_id:
            continue
        delta = rating_delta(rating) - (rating_delta(previous) if previous is not None else 0.0)
        repository.add_pref_score(session, user_id, place_id, delta, now)
        row = repository.apply_rating(session, place_id, rating, previous)
    place = catalog.by_id.get(place_id)
    if row is not None and place is not None:
        place.rating_avg = row.rating_avg
        place.rating_count = row.rating_count
