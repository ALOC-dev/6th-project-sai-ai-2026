"""시간표 인식 API. 실제 OCR 대신 가짜 인식기를 끼운다."""

import time

from app.core.codes import Weekday
from app.services.timetable_layout import RecognizedClass
from app.services.timetable_ocr import InvalidImageError

URL = "/ai/v1/timetables/recognition"
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 100


def _set(client, fn):
    client.app.state.timetable_recognizer = fn


def test_recognition_returns_contract_shape(client):
    _set(client, lambda data: [RecognizedClass("자료구조", Weekday.MON, 540, 615, "정보기술관", "19-112,13", 0.91)])
    r = client.post(URL, files={"image": ("t.png", PNG, "image/png")})
    assert r.status_code == 200
    assert r.json() == {"items": [{
        "courseName": "자료구조", "dayOfWeek": "MON", "startTime": "09:00", "endTime": "10:15",
        "buildingName": "정보기술관", "room": "19-112,13", "confidence": 0.91,
    }]}


def test_recognition_empty_items_when_nothing_found(client):
    _set(client, lambda data: [])
    r = client.post(URL, files={"image": ("t.png", PNG, "image/png")})
    assert r.status_code == 200 and r.json() == {"items": []}


def test_recognition_requires_image(client):
    r = client.post(URL)
    assert r.status_code == 400 and r.json()["code"] == "INVALID_INPUT"


def test_recognition_empty_file(client):
    r = client.post(URL, files={"image": ("t.png", b"", "image/png")})
    assert r.status_code == 400 and r.json()["code"] == "INVALID_INPUT"


def test_recognition_unreadable_image(client):
    def bad(data):
        raise InvalidImageError("이미지로 열 수 없습니다")
    _set(client, bad)
    r = client.post(URL, files={"image": ("t.png", PNG, "image/png")})
    assert r.status_code == 400 and r.json()["code"] == "INVALID_INPUT"


def test_recognition_too_large(client, monkeypatch):
    import app.api.timetables as mod
    monkeypatch.setattr(mod, "TIMETABLE_MAX_BYTES", 50)
    r = client.post(URL, files={"image": ("t.png", PNG, "image/png")})
    assert r.status_code == 413 and r.json()["code"] == "FILE_TOO_LARGE"


def test_recognition_timeout(client, monkeypatch):
    import app.api.timetables as mod
    monkeypatch.setattr(mod, "TIMETABLE_TIMEOUT_SECONDS", 0.05)
    _set(client, lambda data: time.sleep(0.3) or [])
    r = client.post(URL, files={"image": ("t.png", PNG, "image/png")})
    assert r.status_code == 504 and r.json()["code"] == "TIMEOUT"


def test_recognition_needs_internal_key(client):
    r = client.post(URL, files={"image": ("t.png", PNG, "image/png")}, headers={"X-Internal-Api-Key": "wrong"})
    assert r.status_code == 401


def test_hour_labels_vote_handles_misreads_and_12h():
    from app.services.timetable_ocr import find_hour_labels
    labels = [("9", 100), ("70", 200), ("11", 300), ("12", 400), ("1", 500), ("2", 600)]
    got = find_hour_labels(labels)
    assert [h for h, _ in got] == [9, 11, 12, 13, 14]
