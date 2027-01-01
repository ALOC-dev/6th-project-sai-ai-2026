"""추천 알고리즘 상수 (가이드 7절). 값을 바꿀 때는 이 파일만 고친다."""

from dataclasses import dataclass

from app.core.codes import Category, Mood, SubType

BUFFER_MINUTES = 15  # 확정
CANDIDATE_COUNT = 20  # 잠정
PLACE_LIST_COUNT = 10  # 잠정, FE와 확정 필요
WALK_THRESHOLD_M = 800  # 이하면 도보 추정
WALK_SPEED_M_PER_MIN = 67  # 11/23 원기님 결정 (약 4km/h, 신호 대기 포함 감안)
WALK_DETOUR_FACTOR = 1.3
WALK_DETOUR_OFFSET_M = 60  # 11/23 OSM 보행망 보정: 보행거리 ≈ 직선×1.3 + 60m
SECOND_PLACE_RADIUS_M = 400  # 확정
SECOND_PLACE_MARGIN = 1.3  # 확정
SECOND_PLACE_PROB = 0.5  # 12/02: routeCount 1·3 모두, 루트마다 50%로 2곳
IDLE_FORCE_SECOND_MINUTES = 40  # 12/02: 최대 체류까지 채워도 이만큼 비면 확률 없이 2곳 시도
MAX_HEAVY_SUM = 4  # 11/16 확정. 12/02 CAFE·WALK heavy 0이라 heavy 4(ENTERTAINMENT 세부 유형)는 카페·산책과만 묶임
REROLL_LIMIT = 3  # 백엔드가 적용, AI는 참고만

# 하드 필터의 "직선 이동시간" 추정용 (800m 초과 구간). 잠정값, 카카오 실측으로 보정 예정.
TRANSIT_WAIT_MINUTES = 10
TRANSIT_SPEED_M_PER_MIN = 300  # 약 18km/h

# 점수 가중치 (가이드 5.1, 11/16 원기님 결정)
# - mood: "틀". 다른 항을 모두 합쳐도 뒤집지 못하는 큰 값이라, 요청한 분위기에 더 많이 맞는 장소가 항상 먼저 온다.
#   (나머지 항의 합은 약 -1.5~4.5 범위, 분위기 7개 중 1개 차이 = 100/7 ≈ 14)
# - 카테고리는 하드 필터라 통과한 장소는 모두 1.
# - 틀 안에서는 평점·가까움(각 2.0), 가격(1.0), 개인 선호(PREF_WEIGHT 0.5) 순.
# - distance: 12/02 1.0 → 2.0. 가까움 점수 = 1 − 거리/기준거리 (메인은 출발지·maxDistance, P2는 메인·400m 기준)
SCORE_WEIGHTS = {"mood": 100.0, "category": 1.0, "rating": 2.0, "price": 1.0, "distance": 2.0}
DEFAULT_RATING = 3.0  # 평점이 없는 장소의 중립값

# 평점은 베이지안 평균으로 쓴다: 별점 RATING_PRIOR_COUNT개만큼 DEFAULT_RATING을 깔고 평균 (11/16 원기님 결정)
# 별점이 적은 장소가 한두 개의 5점으로 튀지 않게 한다. API 응답의 rating은 실제 평균 그대로.
RATING_PRIOR_COUNT = 5

# 개인 선호도 (가이드 5.3, 11/16 원기님 결정 반영)
# 별점이 가장 큰 비중: 별점 (r-3)x2 = -4~+4, 선택 +1, 리롤·미선택 -0.5
PREF_SELECT = 1.0
PREF_NOT_SELECTED = -0.5
PREF_REROLL = -0.5
PREF_ALPHA_K = 10  # alpha = n / (n + K)
PREF_SCALE = 8.0  # 개인 점수를 tanh(score / PREF_SCALE)로 -1~1에 맞춤. 3이면 선택 두세 번에 포화돼서 올림
# 개인 점수는 약하게: 최종 = 전체 점수 + PREF_WEIGHT x alpha x 개인(-1~1).
# 틀(분위기·카테고리) 안에서 순서만 조금 바꾸도록 평점 가중치(2.0)보다 작게 둔다.
PREF_WEIGHT = 0.5

# 다음 수업 없는 날의 공강 끝 (11/13 잠정). 백엔드가 freeTimeEndAt으로 보내므로 참고용.
NO_CLASS_END_HOUR = 19

# 외부 호출 시간 제한 (백엔드가 최대 10초 기다림)
KAKAO_TIMEOUT_SECONDS = 3.0
MAX_KAKAO_CALLS_PER_REQUEST = 6  # 가이드 6절 최악 기준
REQUEST_TIMEOUT_SECONDS = 9.0


@dataclass(frozen=True)
class StayRule:
    min_minutes: int
    max_minutes: int
    heavy: int
    weight: int = 1


# 카테고리별 값 (체류 최소~최대는 12/02 원기님 확정, heavy는 11/13 확정·12/02 CAFE·WALK 0, STAY_WEIGHT만 초안)
CATEGORY_RULES: dict[Category, StayRule] = {
    Category.STUDY: StayRule(60, 180, 1, 3),
    Category.CAFE: StayRule(40, 120, 0, 2),  # heavy 0: 12/02 원기님
    Category.RESTAURANT: StayRule(40, 70, 1, 1),
    Category.REST: StayRule(20, 60, 3, 1),
    Category.ENTERTAINMENT: StayRule(120, 150, 5, 1),
    Category.WALK: StayRule(20, 60, 0, 1),  # heavy 0: 12/02 원기님
    Category.SHOPPING: StayRule(30, 90, 3, 1),
    Category.PLAY: StayRule(30, 120, 3, 2),
}

# 세부 유형 값 (체류는 12/02 확정, heavy는 11/14 원기님 확정: PLAY 세부 유형 2, ENTERTAINMENT 세부 유형 4,
# SHOPPING_STREET 은 SHOPPING 카테고리 heavy 3 그대로).
# STAY_WEIGHT는 세부 유형에 없으므로 카테고리 값을 쓴다.
SUBTYPE_RULES: dict[SubType, tuple[int, int, int]] = {
    SubType.PC_BANG: (60, 180, 2),
    SubType.NORAE_BANG: (30, 90, 2),
    SubType.BOWLING: (40, 90, 2),
    SubType.BOARD_GAME: (60, 150, 4),
    SubType.ESCAPE_ROOM: (60, 90, 4),
    SubType.EXHIBITION: (40, 90, 4),
    SubType.CINEMA: (120, 150, 4),
    SubType.COMIC_CAFE: (60, 150, 4),  # 11/16: BOARD_GAME과 같은 값
    # 11/20 추가 (체류는 12/02 확정)
    SubType.DANG_GU: (40, 60, 4),  # 당구. 12/02 원기님 확정 40~60, heavy 4
    SubType.BBOBGI: (20, 40, 2),  # 큰 오락실만. 12/02 원기님 확정 20~40 (PLAY 기본 최소 30보다 짧음)
    SubType.GONG_BANG: (50, 90, 4),  # 공방 체험. 12/02 원기님 확정 50~90
    SubType.SHOPPING_STREET: (30, 90, 3),  # SHOPPING 카테고리 값과 같음
}

# 세부 유형이 속하는 카테고리. 장소 적재 시 맞는지 확인한다.
SUBTYPE_CATEGORY: dict[SubType, Category] = {
    SubType.PC_BANG: Category.PLAY,
    SubType.NORAE_BANG: Category.PLAY,
    SubType.BOWLING: Category.PLAY,
    SubType.BOARD_GAME: Category.ENTERTAINMENT,
    SubType.ESCAPE_ROOM: Category.ENTERTAINMENT,
    SubType.EXHIBITION: Category.ENTERTAINMENT,
    SubType.CINEMA: Category.ENTERTAINMENT,
    SubType.COMIC_CAFE: Category.ENTERTAINMENT,
    SubType.DANG_GU: Category.ENTERTAINMENT,
    SubType.BBOBGI: Category.PLAY,
    SubType.GONG_BANG: Category.ENTERTAINMENT,
    SubType.SHOPPING_STREET: Category.SHOPPING,
}

# 루트 제목(title) 규칙용 표시 이름
CATEGORY_LABELS: dict[Category, str] = {
    Category.STUDY: "공부",
    Category.CAFE: "카페",
    Category.RESTAURANT: "식사",
    Category.REST: "휴식",
    Category.ENTERTAINMENT: "문화생활",
    Category.WALK: "산책",
    Category.SHOPPING: "쇼핑",
    Category.PLAY: "놀거리",
}

MOOD_LABELS: dict[Mood, str] = {
    Mood.COZY: "아늑한",
    Mood.ROMANTIC: "로맨틱한",
    Mood.HIP: "힙한",
    Mood.ENERGETIC: "활기찬",
    Mood.NOISY: "시끌벅적한",
    Mood.SCARY: "스릴 있는",
    Mood.CALM: "조용한",
}


# 시간표 인식 (timetable-recognition-contract.md)
TIMETABLE_MAX_BYTES = 10 * 1024 * 1024  # BE와 같은 10MB
TIMETABLE_TIMEOUT_SECONDS = 12.0         # BE AI 클라이언트 읽기 타임아웃 15초(11/23 합의) - ngrok 터널 1~3초 여유
