# Ninety-Nine Seller

Windows에서 대량의 중고·빈티지 의류 사진을 상품 단위로 정리하고, AI/OCR 보조 분석과 시세 조회를 거쳐 번개장터 공식 일괄등록 엑셀로 내보내는 PyQt6 데스크톱 앱입니다.

> 현재 소스 버전: `1.2.7` (`assets/app_version.json`).

## 핵심 기능

- 여러 하위 폴더의 JPG/JPEG/PNG/WEBP/BMP/TIF/TIFF/HEIC 사진을 촬영순으로 정렬하고, `FRONT`, `BACK`, `UPPER`, `DETAIL`, `DEFECT`, `TAG`, `CARE_LABEL`, `ETC` 샷으로 분류합니다.
- 파일명 시각(`YYYYMMDD_HHMMSS`)과 EXIF를 우선 사용해 촬영순서를 복원합니다. 신뢰 가능한 촬영시각 사이의 180초 이상 공백은 강제 경계로 사용하며, AI 경계·사용자 Cut/Merge·소그룹 보정이 함께 적용됩니다.
- 사진 빠른 분할 뷰에서 타임라인 사이의 컷을 직접 추가/제거하고, 방향키·Space·마우스로 경계를 검토할 수 있습니다. 확정한 경계는 SQLite 학습 이력에 저장되어 다음 작업에 반영됩니다.
- 상품별 상세 편집과 전체 상품 일괄 편집을 제공합니다. 대표 이미지 지정, 사진 순서 변경, 상품 간 이동, 병합·분할, 사진 추가·삭제, 수동 필드 보호, AI 재분석을 지원합니다.
- 대표 사진·라벨·하자 사진을 근거로 브랜드, 성별 대상, 카테고리, 사이즈, 소재, 상태, 설명, SEO 상품명, 해시태그, 참고 가격을 생성합니다. 보이지 않는 정보는 추측하지 않도록 JSON 스키마로 검증합니다.
- 번개장터·당근마켓·중고나라·후루츠패밀리의 공개 검색 결과를 robots.txt 확인 후 수집합니다. 로그인 우회, 비공개 API, 차단 회피는 사용하지 않습니다. 가격 범위를 정제하고 표본이 없으면 임의 가격 대신 `0원/시세 데이터 없음`을 유지합니다.
- `assets/bunjang_template.xlsx`의 공식 양식을 보존하여 A:AI 열, 6행 이후 데이터, 서식·검증·필터를 유지합니다. 선택 상품 또는 전체 상품을 저장하며, OOXML shared strings와 선택적 빈 셀까지 검증합니다.
- 선택적으로 EasyOCR(로컬)와 rembg/ONNX 기반 이미지 스튜디오를 설치할 수 있습니다. 원본은 보존하고, 내보내기 확정 때만 작업본 정리·교체를 수행합니다.
- Pro 키는 ECDSA 서명과 `junhyeok`/`minseung` 프로필을 검증합니다. 라이선스·API 키는 Windows 사용자 계정에 묶인 DPAPI 보안 저장소에 보관합니다.

## 빠른 시작: 소스 실행

요구사항은 64비트 Windows 10/11과 Python 3.11 또는 3.12입니다. PowerShell에서 프로젝트 루트로 이동한 뒤 실행합니다.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
python main.py
```

첫 실행 시 로컬 SQLite 지식 베이스와 작업 상태가 만들어집니다.

- 기본 모드 DB: `data/app_knowledge.db`
- 작업 복구 상태: `%LOCALAPPDATA%\NinetyNineSeller\workspace\last-session.json` 및 `.bak`
- Pro 프로필 DB/작업 상태: `%LOCALAPPDATA%\NinetyNineSeller\pro\<profile_id>\...`
- EasyOCR 모델 기본 경로: `%LOCALAPPDATA%\NinetyNineSeller\models\easyocr`

작업 상태에는 사진 경로·분류·상품 필드만 저장하며 API 키나 OAuth 자격증명은 포함하지 않습니다. 앱을 종료했다가 다시 열면 마지막 폴더와 유효한 사진이 자동 복구됩니다.

## 권장 작업 순서

1. **폴더 선택**에서 촬영 원본 폴더를 선택합니다. `원본사진`, `확인요망`, `.ninety-nine-studio`와 `_studio` 파생 파일은 재스캔에서 제외됩니다.
2. **사진 자동 그룹핑**을 실행합니다. OpenRouter 키가 있으면 썸네일 기반 샷 분류를 사용하고, 키가 없거나 API가 실패하면 캐시·파일명 규칙 기반 안전 폴백으로 계속 검토할 수 있습니다.
3. **전체 AI 분석 시작**을 실행합니다. 대표 사진과 최대 2장의 라벨, 선택적 하자 사진을 JPEG로 압축해 공급자에 전송합니다. 일반 이미지는 최대 512px, 라벨은 최대 1024px이며 원본 바이트는 전송하지 않습니다.
4. **사진 빠른 분할 뷰(타임라인 컷)**에서 경계를 확인하고 **분할 완료 및 상품 확정**을 누릅니다. 사용자가 확정한 Cut/Merge는 다음 그룹핑에서 가장 높은 우선순위로 적용됩니다.
5. **상품별 상세 편집** 또는 **전체 상품 일괄 편집**에서 수동값을 확정합니다. **수정 내용 저장 · 로컬 학습**을 누르면 브랜드·상품·경계 피드백이 로컬 DB에 기록됩니다.
6. 필요하면 **스튜디오 편집 시작**으로 배경/마스크 보정본을 준비합니다. 실패한 보정본이 있으면 엑셀 저장을 확정하지 않습니다.
7. **번개장터 엑셀 내보내기**를 실행합니다. 가격이 0원인 상품은 내보내기 전에 별도 확인을 받으며, 완료 후 선택 폴더 루트에 `.xlsx`를 생성합니다.

## AI, OCR, 시세 설정

네이버밴드는 **① 사진 폴더 선택 · 자동 준비**로 상품 그룹핑·브랜드/사이즈/의류 종류의 간단 분석·두 줄 본문 작성을 한 번에 진행합니다. 사진 분석에는 저비용 모델을 사용하며 시세 검색·로고 검색·상태 평가·긴 설명문 생성은 호출하지 않습니다. 본문은 `사이즈 브랜드`와 다음 줄의 고정 금액만 표시합니다. 가격은 남성 8,000원, 여성·아동 5,000원, 아우터 +2,000원의 기존 규칙으로 적용합니다.

분류 결과를 확인하고 예약 날짜를 선택한 뒤 **② 예약글 등록**을 누릅니다. 계정 추가·설정·상품 병합/분할은 추가 메뉴에 모았습니다. 빠진 정보는 직접 수정해 저장하거나 **이 상품만 다시 분석**으로 갱신합니다. 사용자 수정 필드는 재분석 시 보호합니다.

밴드 하단 **작업 로그 열기**, **작업 로그 복사**, **작업 로그 저장**에서 상품별 진행·실패 원인을 확인합니다. 원본 사진 역할과 상품 분석 결과는 밴드 대기열에 함께 저장되고, 마지막으로 선택한 사진 폴더도 다시 실행할 때 복원합니다.

### 공급자와 키

상단 **옵션 → AI 설정**에서 공급자·모델·EasyOCR 사용 여부를 바꿀 수 있습니다.

| 용도 | 기본값 | 환경변수 |
| --- | --- | --- |
| 샷 분류(OpenRouter) | `google/gemini-2.0-flash-001` | `OPENROUTER_API_KEY`, `OPENROUTER_SHOT_MODEL` |
| 상품 분석(OpenRouter) | `openai/gpt-4o-mini` | `OPENROUTER_VISION_MODEL` |
| 상품 분석(OpenAI 직접) | `gpt-4o-mini` | `OPENAI_API_KEY` |
| 상품 분석(Gemini 직접) | `gemini-3.6-flash` | `GEMINI_API_KEY` |

예:

```powershell
$env:OPENROUTER_API_KEY = "sk-or-v1-..."
$env:OPENROUTER_SHOT_MODEL = "google/gemini-2.5-flash"
python main.py
```

API 키는 UI에서 입력하거나 환경변수로 공급할 수 있습니다. UI로 저장한 키는 Windows DPAPI 저장소에 암호화되며, 로그·작업 상태·EXE에는 기록하지 않습니다. 키가 없으면 로컬 캐시·OCR·파일명 규칙으로 가능한 범위까지 동작합니다.

EasyOCR을 설치하려면:

```powershell
python -m pip install -r requirements-ocr.txt
$env:NINETY_NINE_EASYOCR_MODEL_DIR = "D:\NinetyNineData\easyocr"  # 선택
python main.py
```

rembg/ONNX 스튜디오 기능은 별도 의존성입니다.

```powershell
python -m pip install -r requirements-studio.txt
```

시세 수집은 공개 HTML/JSON-LD/Next.js 데이터와 번개장터 공개 검색 응답을 사용합니다. `NINETY_NINE_DISABLE_SCRAPING=1`은 외부 수집을 끄고, `NINETY_NINE_PREFER_PRICE_CACHE=1`은 기존 학습 가격을 우선합니다. 공급자 호출이나 검색 결과가 없으면 추천가를 임의로 만들지 않습니다.

## 번개장터 엑셀 계약

내보내기는 `core/exporter.py`의 고정 계약을 따릅니다.

- 공식 템플릿의 1~5행과 시트 구조를 유지하고 상품 데이터는 6행부터 작성합니다.
- 핵심 열은 A 상품명, B 카테고리 ID, D/E 상·하의 사이즈, W 상태, X 설명, Y 가격, Z~AC 배송, AD 직거래, AG 태그, AH 이미지 파일명, AI 수량입니다. 총 범위는 A:AI(35열)입니다.
- 배송비는 구매자 부담 3,500원으로 기록하고 직거래는 `불가능`으로 기록합니다. 선택하지 않은 선택 열은 실제 빈 셀로 유지합니다.
- 이미지는 대표/샷 우선순위로 정렬하며 스튜디오 파생 파일명은 중복 수출하지 않습니다. 상품 ID 목록을 지정하면 선택 상품만 저장합니다.
- 공식 양식이 아닌 파일을 쓰려면 `template_path`를 API에 전달할 수 있지만, 실제 판매자 센터 업로드 전에는 반드시 생성 파일을 Excel에서 다시 열어 확인합니다.

프로그래밍 API 예:

```python
from core.exporter import export_bunjang_excel

export_bunjang_excel(
    products,
    r"D:\촬영사진\번개장터_등록.xlsx",
    selected_product_ids=["product-id-1"],
)
```

## Pro 라이선스

1. **옵션 → 라이선스 키 관리**에서 발급받은 `NNS1...` 영구 키를 입력합니다.
2. 키의 서명·버전·`tier=pro`·프로필(`junhyeok` 또는 `minseung`)을 검증합니다. 해당 프로필은 Pro 데이터베이스와 작업공간의 기준이 됩니다.

Pro 라이선스 키를 해제하면 이 PC의 Pro 기능이 잠깁니다. 사진과 작업 데이터는 삭제되지 않습니다.

## Windows EXE와 설치 파일 빌드

일반 개발 실행과 배포 빌드는 분리된 `.release-venv`를 사용합니다. 빌드 스크립트가 의존성 설치, 테스트, 아이콘 생성, PyInstaller one-file 빌드와 기본 EXE 스모크 테스트를 수행합니다.

```powershell
python build.py
```

주요 프로필:

```powershell
python build.py --include-ocr                 # EasyOCR + CPU Torch 포함
python build.py --include-studio              # rembg + ONNX 스튜디오 포함
python build.py --debug-console --skip-install
python build.py --skip-install --skip-tests
python build.py --build-installer --app-version 1.1.8
```

결과물은 `dist/NinetyNineSeller.exe`이며, `--build-installer`를 사용하면 `dist/installer/NinetyNineSeller-Setup-<version>.exe`가 추가됩니다. 사용자별 설치 파일은 관리자 권한 없이 `%LOCALAPPDATA%\Programs\NinetyNineSeller`에 설치하도록 구성됩니다. 전체 옵션·PyInstaller 누락 모듈·OCR 모델·Inno Setup 문제는 [BUILD_WINDOWS.md](BUILD_WINDOWS.md)를 참고하세요.

## Dropbox 자동 업데이트 배포

최종 사용자 PC에는 Dropbox 앱이 필요하지 않습니다. 빌드 PC가 API로 버전 고정 EXE와 `version.json`을 게시하고, 앱은 공개 HTTPS manifest를 확인한 뒤 사용자가 승인한 경우에만 다운로드·교체·재시작합니다.

```powershell
$env:DROPBOX_APP_KEY = "..."
$env:DROPBOX_APP_SECRET = "..."
$env:DROPBOX_REFRESH_TOKEN = "..."

.release-venv\Scripts\python.exe build.py --skip-install --include-studio `
  --build-installer --publish-dropbox-api --app-version 1.1.8 `
  --release-notes "릴리스 설명"
```

게시 순서는 `설치 파일 업로드 → 버전 고정 EXE 업로드 → 크기/SHA-256 검증 → 최종 version.json 게시 → 오래된 설치 파일 정리`입니다. `version.json`은 마지막에 교체하므로 업로드가 실패하면 기존 manifest를 유지합니다. 인증정보는 환경변수로만 전달하고 EXE, `assets/update_channel.json`, `version.json`, 로그에 기록하지 않습니다. Windows 릴리스는 현재 코드 서명이 설정되어 있지 않아 SmartScreen 경고가 발생할 수 있습니다.

## 테스트와 진단

```powershell
.\.venv\Scripts\python.exe -m pytest
```

주요 테스트 범위는 그룹핑·타임라인 컷, Vision 스키마/캐시, 시세 스크래핑, 공식 XLSX/OOXML, Pro 서명, 밴드 예약 작업, 업데이터입니다.

사진 폴더를 UI 없이 그룹핑하려면:

```powershell
python test_grouping_runner.py "D:\촬영사진" --model google/gemini-2.0-flash-001
```

앱의 **진단 리포트 복사** 또는 **진단 로그 저장**은 API 키·OAuth 토큰을 제외한 모델, 단계, 실패 사유를 확인하는 데 사용합니다. PyInstaller EXE가 즉시 종료되면 `--debug-console`로 재빌드하고 `build/ninety-nine-seller/warn-ninety-nine-seller.txt`를 확인합니다.

## 환경변수 요약

| 변수 | 용도 |
| --- | --- |
| `OPENROUTER_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY` | Vision/샷 분류 공급자 인증 |
| `OPENROUTER_SHOT_MODEL`, `OPENROUTER_SHOT_FALLBACK_MODEL`, `OPENROUTER_VISION_MODEL` | 모델 선택 |
| `NINETY_NINE_VISION_PROVIDER` | `openrouter`, `openai`, `gemini` 선택 |
| `NINETY_NINE_CONFIG_PATH` | Vision 설정 파일 위치 재정의 |
| `NINETY_NINE_EASYOCR_MODEL_DIR` | EasyOCR 모델 캐시 위치 |
| `NINETY_NINE_DISABLE_SCRAPING`, `NINETY_NINE_PREFER_PRICE_CACHE` | 시세 수집 정책 |
| `NINETY_NINE_LICENSE_PUBLIC_KEY` | 개발/격리 테스트용 Pro 공개키 경로 |
| `DROPBOX_APP_KEY`, `DROPBOX_APP_SECRET`, `DROPBOX_REFRESH_TOKEN` | 릴리스 게시 전용 인증 |

비밀값은 명령행·README·소스·배포 자산에 직접 적지 말고 Windows 사용자 환경변수 또는 CI 비밀 저장소로 주입하세요.

## 알려진 제한과 운영 주의

- AI 결과와 OCR은 검토 보조입니다. 브랜드·상태·사이즈·가격을 자동 확정하지 말고 사진과 라벨을 확인하세요.
- 공개 웹 구조 변경·robots 정책·네트워크 차단에 따라 플랫폼별 시세 결과가 비어 있을 수 있습니다. 다른 플랫폼 결과와 실패 사유는 계속 보존됩니다.
- 실제 번개장터 업로드는 로컬 테스트 통과만으로 완료 증명할 수 없습니다.

## 관련 문서와 주요 경로

- [Windows 빌드·배포 상세](BUILD_WINDOWS.md)
- [로컬 구현 보고서](LOCAL_IMPLEMENTATION_REPORT_2026-08-31.md)
- 핵심 코드: `core/grouping.py`, `core/vision.py`, `core/vision_classifier.py`, `core/scraper.py`, `core/exporter.py`, `core/pro_license.py`, `core/band_batch.py`, `ui/main_window.py`
