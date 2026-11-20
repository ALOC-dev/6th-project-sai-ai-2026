# 사이(SAI) AI 서버 작업 가이드

공강 추천 앱 "사이"의 AI 서버(FastAPI). 백엔드(Spring)가 API로 요청하면 계산해서 돌려준다. 앱(FE)과 직접 통신하지 않는다.

**스펙 원본은 `project-spec.json`이다.** 작업 전에 먼저 읽는다. 알고리즘 규칙, 상수, API 필드, 오류 코드, 결정 사항은 모두 그 파일에 있고, 이 파일에는 다시 적지 않는다. Notion과 다르면 `project-spec.json`이 최신이다.

## 반드시 지킬 것

1. **비밀값**: 키·비밀번호를 코드·커밋·로그·문서에 쓰지 않는다. 환경변수만 쓰고 `.env`는 커밋하지 않는다. 커밋 전에 diff에 키 문자열이 없는지 확인한다.
2. **카카오 결과 저장·캐싱 금지**: 같은 요청 안의 메모리 재사용만 허용. 저장 가능한 것은 `kakaoPlaceId`와 그 ID로 만든 `placeUrl`뿐. 카카오 호출은 `app/clients/kakao.py` 한 곳에서만, 테스트는 항상 mock.
3. **스펙 변경**: 결정이 바뀌면 `project-spec.json`을 고치고(`_meta.version` 날짜 갱신), API가 바뀌면 Notion "백엔드서버와 api 명세 맞추기"도 같이 고친다.
4. **GitHub**: push·PR 전에 진행 과정·알고리즘·판단 이유를 문서로 정리해 원기님 승인을 먼저 받는다.
5. **이름 규칙**: 브랜치·커밋·PR·파일 이름과 내용에 AI 도구 이름을 넣지 않고, 자동 서명 줄(Co-Authored-By 등)도 넣지 않는다. 이 가이드 파일 이름만 예외.
6. **확인 후에만**: push·PR, 설정 파일 변경, 파일·DB 삭제, 패키지 설치, 실제 카카오 호출, 새 최상위 폴더 생성.

## 빠른 참조

- 테스트: `pytest`
- 서버: 8000 mock / 8001 실제 카카오 (`project-spec.json`의 `local_run`)
- 장소 다시 넣기: `python -m scripts.import_places <CSV> --dry-run` 후 `--replace`
