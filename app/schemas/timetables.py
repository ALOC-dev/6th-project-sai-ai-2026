"""POST /ai/v1/timetables/recognition 응답 (timetable-recognition-contract.md).

한 항목이 BE RecognizedClass 하나에 그대로 들어간다. 과목·건물 ID 매칭은 BE가 한다.
"""

from pydantic import Field

from app.core.codes import Weekday
from app.schemas.common import CamelModel
from app.services.timetable_layout import RecognizedClass, hhmm


class RecognizedItem(CamelModel):
    course_name: str = Field(description="블록에서 읽은 과목명 (줄바꿈은 붙임)")
    day_of_week: Weekday = Field(description="MON~SUN")
    start_time: str = Field(description="HH:mm, 5분 단위", examples=["09:00"])
    end_time: str = Field(description="HH:mm, 5분 단위, 항상 startTime보다 뒤", examples=["10:15"])
    building_name: str | None = Field(description="건물명. 강의실 번호(19-B102)면 공식 번호표 이름, 못 읽으면 null")
    room: str | None = Field(description="읽은 강의실 원문, 못 읽으면 null")
    confidence: float = Field(ge=0, le=1, description="0~1, 낮으면 앱에서 강조")

    @classmethod
    def from_recognized(cls, c: RecognizedClass) -> "RecognizedItem":
        return cls(
            course_name=c.course_name, day_of_week=c.day_of_week,
            start_time=hhmm(c.start_minutes), end_time=hhmm(c.end_minutes),
            building_name=c.building_name, room=c.room, confidence=c.confidence,
        )


class TimetableRecognitionResponse(CamelModel):
    items: list[RecognizedItem] = Field(description="요일·시작 시각순. 못 찾으면 빈 배열")
