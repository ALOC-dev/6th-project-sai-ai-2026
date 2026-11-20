"""POST /ai/v1/timetables/recognition: 시간표 이미지 → 읽은 수업 목록.

과목·건물 ID 매칭은 BE가 한다. 이미지와 결과는 저장하지 않는다.
"""

import asyncio

from fastapi import APIRouter, File, Request, UploadFile
from starlette.concurrency import run_in_threadpool

from app.core.codes import ErrorCode
from app.core.constants import TIMETABLE_MAX_BYTES, TIMETABLE_TIMEOUT_SECONDS
from app.core.errors import AppError
from app.schemas.common import ErrorResponse
from app.schemas.timetables import RecognizedItem, TimetableRecognitionResponse
from app.services.timetable_ocr import InvalidImageError

router = APIRouter()


@router.post(
    "/timetables/recognition",
    response_model=TimetableRecognitionResponse,
    response_model_by_alias=True,
    summary="시간표 이미지 인식",
    description="에브리타임식 격자 시간표 캡처에서 수업(과목명·요일·시각·건물·강의실)을 읽는다. "
    "수업을 못 찾거나 시간표가 아니면 items는 빈 배열.",
    responses={400: {"model": ErrorResponse}, 401: {"model": ErrorResponse},
               413: {"model": ErrorResponse}, 504: {"model": ErrorResponse}},
)
async def recognize_timetable(
    request: Request,
    image: UploadFile = File(description="시간표 이미지 (JPG/PNG/HEIC/HEIF, 10MB 이하)"),
) -> TimetableRecognitionResponse:
    data = await image.read(TIMETABLE_MAX_BYTES + 1)
    if not data:
        raise AppError(400, ErrorCode.INVALID_INPUT, "image가 비어 있습니다.")
    if len(data) > TIMETABLE_MAX_BYTES:
        raise AppError(413, ErrorCode.FILE_TOO_LARGE, "이미지는 10MB 이하만 받습니다.")
    recognize = request.app.state.timetable_recognizer
    try:
        classes = await asyncio.wait_for(run_in_threadpool(recognize, data), TIMETABLE_TIMEOUT_SECONDS)
    except InvalidImageError as e:
        raise AppError(400, ErrorCode.INVALID_INPUT, str(e)) from e
    except asyncio.TimeoutError as e:
        raise AppError(504, ErrorCode.TIMEOUT, "시간표 인식 시간이 초과되었습니다.") from e
    return TimetableRecognitionResponse(items=[RecognizedItem.from_recognized(c) for c in classes])
