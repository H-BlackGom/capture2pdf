# flipcraft (pagerip)

macOS에서 사용자가 선택한 화면 영역을 페이지 단위로 캡처하고, 이미지 PDF 또는 OCR 텍스트 레이어가 포함된 검색 가능한 PDF로 만드는 CLI 도구입니다.

> 본인이 소유하거나 화면 캡처 및 복제 권한이 있는 콘텐츠에만 사용하세요. 이 도구는 DRM 우회 기능을 제공하지 않습니다.

## 요구 사항

- macOS
- Python 3.10 이상 (Tkinter 포함)
- 시스템 설정 > 개인정보 보호 및 보안
  - 화면 기록: 사용하는 터미널 또는 Python 허용
  - 손쉬운 사용: 사용하는 터미널 또는 Python 허용

OCR을 사용하는 경우:

```bash
brew install tesseract tesseract-lang ghostscript ocrmypdf
```

## 설치

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
```

설치 후 `flipcraft`와 `pagerip` 두 명령을 사용할 수 있습니다.

## 사용법

```bash
flipcraft output.pdf
flipcraft -o output.pdf --delay 0.7 --lang kor+eng
flipcraft output.pdf --skip-ocr --keep-images
flipcraft output.pdf --total-pages 320
```

실행하면 반투명 오버레이가 표시됩니다. 캡처할 본문 영역을 드래그한 후, 카운트다운 동안 뷰어 창에 포커스를 맞추세요. 캡처 중에는 오른쪽 화살표 키가 자동으로 입력됩니다.

주요 옵션:

| 옵션 | 기본값 | 설명 |
| --- | --- | --- |
| `-o`, `--output` | `output.pdf` | 최종 PDF 경로 |
| `-d`, `--delay` | `0.5` | 페이지 넘김 후 대기 시간(초) |
| `-l`, `--lang` | `kor+eng` | Tesseract OCR 언어 |
| `-m`, `--max-pages` | `1000` | 최대 페이지 수 |
| `--total-pages` | 미지정 | 전체 페이지 수를 기준으로 고정 횟수 캡처 |
| `--extra-pages` | `10` | 전체 페이지 수에 추가할 여유 캡처 횟수 |
| `--keep-images` | 꺼짐 | 최종 PDF 옆에 PNG 보관 |
| `--skip-ocr` | 꺼짐 | OCR을 생략하고 이미지 PDF 생성 |
| `--standard-resolution` | 꺼짐 | Retina backing-pixel 캡처 비활성화 |
| `--countdown` | `3` | 뷰어 포커스 대기 시간 |
| `--focus-click` | 꺼짐 | 앱 활성화 후 선택 영역 중앙 추가 클릭 |
| `--key-hold` | `0.05` | 페이지 넘김 키 유지 시간(초) |
| `--turn-method` | `right` | `right`, `left`, `pagedown`, `space`, `click-left`, `click-center`, `click-right` |
| `--same-page-count` | `3` | 마지막 페이지 판정 반복 횟수 |
| `--diff-threshold` | `0.0015` | 동일 프레임의 평균 차이 임계값(0~1) |
| `--force` | 꺼짐 | 기존 출력 PDF 덮어쓰기 |

`Ctrl+C`를 누르면 지금까지 캡처한 페이지로 PDF를 만들지 묻습니다. 캡처, 병합 또는 OCR 과정이 실패하면 복구할 수 있도록 작업 디렉터리 경로를 출력하고 파일을 보존합니다. 전체 작업이 성공한 경우에만 임시 파일을 정리합니다.

동일 페이지 판정은 평균 픽셀 차이와 변화 영역의 크기를 함께 사용합니다. 커서, 일시적인 팝업, 뷰어 UI처럼 페이지의 작은 일부만 달라진 경우는 중복 페이지로 처리합니다.

macOS에서는 기본적으로 Retina backing-pixel 해상도로 캡처합니다. 예를 들어 논리 영역이 약 `1250×1214`이고 화면 배율이 2배라면 저장 이미지는 약 `2500×2428`이 됩니다. 메모리나 파일 크기를 줄여야 할 때만 `--standard-resolution`을 사용하세요.

`--total-pages`를 지정하면 자동 종료 감지를 사용하지 않고 `전체 페이지 수 + extra-pages`만큼 캡처를 시도합니다. 시작 화면을 첫 번째 시도로 계산하며, 반복된 마지막 화면은 시도 횟수에는 포함되지만 이미지로 다시 저장하지 않습니다. 예를 들어 `--total-pages 320`은 기본적으로 330회 시도합니다.

ROI 선택 창은 선택 즉시 입력을 해제하고 사라집니다. 카운트다운이 끝나면 선택 영역 아래의 앱을 macOS API로 활성화한 뒤 페이지 넘김 입력을 전송합니다. 문서 영역에 별도의 포커스가 필요한 뷰어에서만 `--focus-click`을 사용하세요.

방향키를 받지 않는 뷰어에서는 `--turn-method click-right`로 선택 영역의 오른쪽 10% 지점을 클릭해 페이지를 넘길 수 있습니다. 책 진행 방향이 반대라면 `left` 또는 `click-left`를 사용하세요. 캡처 시작 시 실제 입력 대상인 활성 앱 이름이 로그에 표시됩니다.

페이지 중앙 클릭으로 넘어가는 뷰어에서는 `--turn-method click-center`를 사용하세요. flipcraft는 선택 영역 아래의 실제 앱 창을 찾아 macOS API로 명시적으로 활성화합니다. 좌표 클릭 모드에서는 첫 페이지가 넘어가는 것을 방지하기 위해 별도의 포커스 클릭을 생략합니다. 화면 변화가 바로 감지되지 않으면 한 번 더 기다린 뒤 재확인합니다.

## 개발 테스트

```bash
python -m pip install -e '.[dev]'
pytest
```

화면 기록과 키 입력은 macOS TCC 권한이 필요한 기능이므로 자동 테스트 외에 실제 뷰어를 대상으로 한 수동 확인이 필요합니다.
