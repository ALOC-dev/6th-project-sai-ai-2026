"""모든 고정 코드(enum)는 이 파일 한 곳에만 정의한다 (가이드 4절)."""

from enum import Enum


class Category(str, Enum):
    STUDY = "STUDY"
    CAFE = "CAFE"
    RESTAURANT = "RESTAURANT"
    REST = "REST"
    ENTERTAINMENT = "ENTERTAINMENT"
    WALK = "WALK"
    SHOPPING = "SHOPPING"
    PLAY = "PLAY"


class Mood(str, Enum):
    COZY = "COZY"
    ROMANTIC = "ROMANTIC"
    HIP = "HIP"
    ENERGETIC = "ENERGETIC"
    NOISY = "NOISY"
    SCARY = "SCARY"
    CALM = "CALM"


class SubType(str, Enum):
    # PLAY
    PC_BANG = "PC_BANG"
    NORAE_BANG = "NORAE_BANG"
    BOWLING = "BOWLING"
    BBOBGI = "BBOBGI"  # 오락실 (11/20 원기님: 규모 큰 오락실만, 예: 펀시티 건대점. 작은 뽑기방은 넣지 않음)
    # ENTERTAINMENT
    BOARD_GAME = "BOARD_GAME"
    ESCAPE_ROOM = "ESCAPE_ROOM"
    EXHIBITION = "EXHIBITION"
    CINEMA = "CINEMA"
    COMIC_CAFE = "COMIC_CAFE"  # 만화방·만화카페 (11/16 원기님 결정)
    GONG_BANG = "GONG_BANG"  # 공방 체험 (11/20 원기님 결정)
    DANG_GU = "DANG_GU"  # 당구장 (11/20 원기님: ENTERTAINMENT, heavy 4)
    # SHOPPING
    SHOPPING_STREET = "SHOPPING_STREET"  # 100m 안 소형 매장 3곳 이상 묶음 = 상점가 한 곳 (11/18)


class PlaceSource(str, Enum):
    PUBLIC = "PUBLIC"
    MANUAL = "MANUAL"


class ResultStatus(str, Enum):
    DONE = "DONE"
    PARTIAL = "PARTIAL"
    NO_RESULT = "NO_RESULT"


class SegmentType(str, Enum):
    MOVE = "MOVE"
    STAY = "STAY"


class TransportMode(str, Enum):
    WALK = "WALK"
    PUBLIC_TRANSIT = "PUBLIC_TRANSIT"


class PathSource(str, Enum):
    KAKAO = "KAKAO"
    ESTIMATE = "ESTIMATE"


class FeedbackType(str, Enum):
    SELECT = "SELECT"
    REROLL = "REROLL"
    RATING = "RATING"


class ErrorCode(str, Enum):
    INVALID_INPUT = "INVALID_INPUT"
    UNAUTHORIZED = "UNAUTHORIZED"
    PLACE_NOT_FOUND = "PLACE_NOT_FOUND"
    NOT_FOUND = "NOT_FOUND"
    METHOD_NOT_ALLOWED = "METHOD_NOT_ALLOWED"
    EXTERNAL_API_ERROR = "EXTERNAL_API_ERROR"
    TIMEOUT = "TIMEOUT"
    FILE_TOO_LARGE = "FILE_TOO_LARGE"
    INTERNAL_ERROR = "INTERNAL_ERROR"


class Weekday(str, Enum):
    """시간표 요일 (BE Weekday와 같은 표기, 선언 순서 = 월~일)."""
    MON = "MON"
    TUE = "TUE"
    WED = "WED"
    THU = "THU"
    FRI = "FRI"
    SAT = "SAT"
    SUN = "SUN"
