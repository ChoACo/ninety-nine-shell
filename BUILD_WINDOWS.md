# Windows 단일 EXE 빌드 가이드

이 프로젝트는 `build.py`와 `ninety-nine-seller.spec`을 기준으로
`dist/NinetyNineSeller.exe` 단일 파일을 만듭니다. 기본 결과물은 콘솔이 없는
PyQt6 GUI 실행 파일입니다.

## 1. 빌드 프로필

| 프로필 | 명령 | 포함 범위 | 권장 용도 |
| --- | --- | --- | --- |
| 기본 | `python build.py` | PyQt6, Pillow, aiohttp, BeautifulSoup, openpyxl, SQLite | Vision API·로컬 룰 기반 운영 |
| OCR 포함 | `python build.py --include-ocr` | 기본 + EasyOCR, CPU Torch, torchvision, OpenCV | 인터넷 없이 로컬 OCR 실행 |
| 디버그 | `python build.py --debug-console` | 기본 프로필 + 콘솔 창 | 시작 오류와 traceback 확인 |

기본 프로필은 빌드 환경에 Torch가 설치되어 있어도 EasyOCR·Torch·torchvision·
OpenCV·NumPy를 제외합니다. OCR 프로필에서만 `collect_all()`로 패키지 데이터,
동적 라이브러리와 숨은 모듈을 수집합니다.

PyInstaller의 spec 파일은 실행 가능한 Python 설정 파일이며 `datas`,
`binaries`, `hiddenimports`로 누락 리소스를 보완합니다. one-file 모드에서는
`COLLECT` 단계를 사용하지 않고 `EXE`에 분석 결과를 직접 전달합니다.
[PyInstaller spec 공식 문서](https://pyinstaller.org/en/stable/spec-files.html)

## 2. 사전 요구사항

- 64비트 Windows 10/11
- Python 3.11 또는 3.12 권장
- 64비트 Python과 64비트 의존성 패키지
- 최소 여유 공간: 기본 약 2GB, OCR 빌드 8GB 이상 권장
- 인터넷 연결: 최초 패키지 및 OCR 모델 다운로드 시 필요

PowerShell 실행 정책 때문에 `.ps1` 실행이 제한되면 `build.py`를 직접
실행하면 됩니다.

## 3. 기본 빌드

프로젝트 루트에서 실행합니다.

```powershell
python build.py
```

스크립트는 Codex 번들 런타임과 분리된 Python 3.12 `.release-venv` 생성 및 전환,
의존성 설치, 기본 아이콘 생성, 전체 테스트,
PyInstaller clean one-file/windowed 빌드, 파일 크기와 SHA-256 출력을 수행합니다.
`pip`가 없는 uv 가상환경에서는 PATH의 `uv`를 사용합니다.

기존 PowerShell 진입점도 같은 빌더를 호출합니다.

```powershell
.\build_exe.ps1
```

이미 의존성이 준비된 반복 빌드:

```powershell
python build.py --skip-install
python build.py --skip-install --skip-tests
```

## 4. EasyOCR/Torch 포함 빌드

CPU 전용 Torch가 기본입니다. CUDA 런타임을 포함하지 않아 파일 크기와 배포
호환성을 개선합니다.

```powershell
python build.py --include-ocr
.\build_exe.ps1 -IncludeOCR
```

빌더는 공식 CPU wheel index에서 `torch`, `torchvision`을 먼저 설치하고
EasyOCR을 설치합니다. 지원 Python/Windows 조합과 wheel index는 배포 시점에
[PyTorch 공식 설치 선택기](https://pytorch.org/get-started/locally/)에서 다시
확인합니다.

특정 공식 wheel 저장소를 사용해야 할 때:

```powershell
python build.py --include-ocr `
  --torch-index-url https://download.pytorch.org/whl/cpu
```

기존 CUDA Torch가 섞인 환경보다 새 `.venv`에서 CPU 빌드를 만드는 편이
재현성이 높습니다.

## 5. 아이콘과 콘솔 설정

`assets/app.ico`가 없으면 Pillow로 다중 해상도 아이콘을 생성합니다.
사용자 아이콘은 16, 32, 48, 256px가 포함된 `.ico`를 권장합니다.

```powershell
python build.py --icon C:\release-assets\seller.ico
```

일반 빌드는 spec의 `console=False`이므로 콘솔 창이 나타나지 않습니다. 시작
직후 종료되거나 창이 보이지 않을 때는 콘솔 프로필로 원인을 확인합니다.

```powershell
python build.py --debug-console --skip-install
```

PyInstaller CLI의 `--windowed`/`--noconsole`과 spec의 `console=False`가 같은
역할을 합니다. 아이콘 사용법은
[PyInstaller usage 문서](https://pyinstaller.org/en/stable/usage.html)를
참고하세요.

## 6. OCR 모델과 캐시 용량 최적화

EasyOCR `.pth` 모델은 단일 EXE에 포함하지 않습니다. one-file에 포함된
데이터는 실행할 때마다 임시 `_MEI...` 폴더로 풀리므로, 대형 모델을 넣으면
파일 크기와 시작 시간이 모두 증가하고 모델 업데이트도 보존되지 않습니다.

모델 경로 우선순위:

1. `NINETY_NINE_EASYOCR_MODEL_DIR`
2. `EASYOCR_MODULE_PATH\model`
3. EXE 옆 `models\easyocr` 폴더가 이미 존재하는 경우
4. `%LOCALAPPDATA%\NinetyNineSeller\models\easyocr`

공용 PC에서 모델 저장 위치 지정:

```powershell
$env:NINETY_NINE_EASYOCR_MODEL_DIR = "D:\NinetyNineData\easyocr"
.\dist\NinetyNineSeller.exe
```

USB/무설치 배포 구조:

```text
release\
├─ NinetyNineSeller.exe
└─ models\
   └─ easyocr\
      ├─ craft_mlt_25k.pth
      └─ korean_g2.pth
```

EasyOCR는 `model_storage_directory`, `EASYOCR_MODULE_PATH`와 다운로드 허용
옵션을 지원합니다.
[EasyOCR Reader 구현](https://github.com/JaidedAI/EasyOCR/blob/master/easyocr/easyocr.py)

## 7. Dropbox 클라우드 자동 업데이트

이 배포 방식은 최종 사용자 컴퓨터의 Dropbox 동기화 폴더를 사용하지 않습니다.

```text
빌드 PC --Dropbox API--> NinetyNineSeller-<버전>.exe + version.json
사용자 앱 --공개 HTTPS--> version.json 확인
사용자 클릭 --> version.json 재확인 --> EXE 다운로드 --> SHA-256 검증 --> 종료/교체/재실행
```

### Dropbox 앱 준비

1. Dropbox App Console에서 Scoped access 앱을 생성합니다.
2. 접근 범위는 최소 권한인 **App folder**를 선택합니다.
3. Permissions에서 `files.content.write`, `sharing.read`, `sharing.write`를 켭니다.
4. 반복 자동 배포에는 OAuth 승인 URL에 `token_access_type=offline`을 사용해 받은
   refresh token을 빌드 머신 또는 CI 비밀 저장소에 보관합니다.

Dropbox는 액세스 토큰을 단기 토큰으로 운영하므로 장기 빌드 자동화에는 refresh token이
적합합니다. 앱 키·시크릿·refresh token은 사용자용 EXE에 포함하면 안 됩니다.

### 빌드 및 자동 게시

```powershell
$env:DROPBOX_APP_KEY="..."
$env:DROPBOX_APP_SECRET="..."
$env:DROPBOX_REFRESH_TOKEN="..."
$env:DROPBOX_RELEASE_DIR="/NinetyNineSeller"

python build.py --skip-install --include-studio `
  --build-installer `
  --publish-dropbox-api `
  --app-version 1.1.0 `
  --release-notes "릴리스 설명"
```

인증 우선순위는 `DROPBOX_ACCESS_TOKEN` 다음 refresh token 3종 조합입니다. 인증정보는
빌드 프로세스 메모리에서만 사용되고 `app_version.json`, `update_channel.json`,
`version.json`, EXE에 기록되지 않습니다.

빌드 순서는 다음과 같습니다.

1. Dropbox `/NinetyNineSeller/version.json`의 기존 공개 링크를 조회합니다.
2. 첫 배포라면 안전한 `0.0.0` 임시 매니페스트를 올려 고정 링크를 만듭니다.
3. 이 링크와 정확한 `--app-version`을 릴리스 자산에 기록합니다.
4. 테스트 후 단일 EXE를 빌드합니다.
5. 요청한 빌드는 사용자별 Windows 설치 파일도 만듭니다.
6. 설치 파일과 `NinetyNineSeller-<버전>.exe`를 Dropbox에 업로드하고 공개 링크를 조회합니다.
7. EXE와 설치 파일의 크기·SHA-256을 담은 최종 `version.json`을 마지막에 게시합니다.
8. 게시와 원격 검증 성공 후 최신 버전과 바로 이전 버전의 EXE·설치 파일만 보존하고, 더 오래된 정식 버전 파일을 삭제합니다. version.json과 이름이 일치하지 않는 기타 파일은 보존합니다. 전체 페이지를 조회한 뒤 정리하며 최신 파일 누락 또는 더 새로운 배포가 확인되면 삭제를 중단합니다.

### 다른 PC에 최초 설치

`--build-installer`를 사용하면 `dist/installer/NinetyNineSeller-Setup-<버전>.exe`가
생성됩니다. 설치 파일은 관리자 권한 없이 사용자별 LocalAppData에 앱을 설치하고 시작
메뉴 및 선택형 바탕 화면 바로가기를 만듭니다. 설치 후 생성되는 사용자 설정과 작업
데이터는 덮어쓰기 설치에서도 유지됩니다. 최종 사용자 PC에는 Python, PyQt6,
Microsoft VC++ 재배포 패키지 또는 Dropbox 데스크톱 앱을 별도로 설치할 필요가 없습니다.

최종 사용자 앱은 시작 시 업데이트를 조용히 확인합니다. 더 높은 버전이 발견되면 상단
업데이트 배지가 표시됩니다. 사용자가 누르면 최신 매니페스트를 다시 확인한 후
버전별 고정 EXE를 다운로드·검증하고 PowerShell 교체 헬퍼를 실행합니다. 현재 앱
프로세스가 종료된 뒤 EXE를 교체하고 새 버전을 자동 시작합니다.

### 업데이트 배포 점검

- `assets/app_version.json`이 릴리스 버전과 같은지 확인합니다.
- `assets/update_channel.json`에는 공개 `version.json` 링크만 있어야 합니다.
- Dropbox의 `version.json`에 버전명과 같은 고정 EXE 공개 링크, 64자리 SHA-256,
  실제 파일 크기가 있는지 확인합니다.
- 이전 버전 EXE를 실행해 새 버전 배지 → 다운로드 → 자동 재시작을 실제로 시험합니다.
- 버전을 내리거나 같은 버전을 다시 게시해도 업데이트가 반복되지 않는지 확인합니다.
- `data/config.json`, OpenRouter 키, Dropbox 토큰이 EXE에 포함되지 않았는지 확인합니다.

### Dropbox API 오류

- HTTP 401: 토큰 만료 또는 잘못된 앱 키입니다. refresh token 조합을 다시 확인합니다.
- HTTP 409: App folder 경로나 기존 공유 링크 충돌을 확인합니다.
- 공유 링크 생성 실패: `sharing.read`, `sharing.write` 권한을 모두 다시 승인합니다.
- 대용량 업로드 중단: 같은 버전으로 빌드를 재실행합니다. 최종 매니페스트가 마지막에
  갱신되므로 기존 사용자에게 불완전한 EXE가 배포되지 않습니다.

추가 최적화 원칙:

- 일반 배포는 기본 EXE, OCR이 필요한 PC만 OCR EXE 제공
- OCR 빌드는 CPU wheel 사용; 불필요한 CUDA DLL 제외
- OCR 모델은 외부 캐시로 한 번만 다운로드
- 개발 중에는 one-folder로 시작 속도를 확인하고 최종 배포만 one-file 사용
- UPX는 기본 비활성화; 특히 Torch/OpenCV DLL에는 적용하지 않는 것을 권장
- 이미지 원본과 SQLite 사용자 DB를 EXE의 `datas`에 넣지 않음

## 9. 결과 검증

```powershell
Get-Item .\dist\NinetyNineSeller.exe |
  Select-Object FullName, Length, LastWriteTime

Get-FileHash .\dist\NinetyNineSeller.exe -Algorithm SHA256
```

릴리스 전에는 별도 Windows PC에서 다음을 확인합니다.

- EXE가 콘솔 없이 열리는지
- 폴더 선택 및 썸네일 생성
- 기본 로컬 분석
- OCR 프로필의 첫 모델 다운로드와 두 번째 실행 캐시 재사용
- aiohttp HTTPS 요청
- Excel 저장 및 재개봉
- 앱 종료 후 임시 프로세스가 남지 않는지

## 10. Troubleshooting 체크리스트

### EXE가 바로 종료되거나 아무 창도 보이지 않음

1. `python build.py --debug-console --skip-install`로 다시 빌드합니다.
2. 콘솔 traceback과 `build/ninety-nine-seller/warn-ninety-nine-seller.txt`를 확인합니다.
3. 누락 모듈이 실제 실행 경로에서 사용된다면 spec의 `hiddenimports` 또는
   `collect_all()` 대상에 추가합니다.
4. `pwd`, `grp`, `fcntl`, `termios` 같은 POSIX 모듈 경고는 Windows에서
   일반적으로 무시할 수 있습니다.

### `ImportError`, `No module named ...`

- 새 `.venv`에서 빌드했는지 확인합니다.
- 동적 import 패키지는 `hiddenimports`에 추가합니다.
- 설정/사전/모델 목록 파일은 `datas`, DLL/PYD는 `binaries`에 추가합니다.
- 패키지가 배포 메타데이터를 조회하면 `copy_metadata()`를 추가합니다.
- hook 함수 반환 구조는
  [PyInstaller 공식 hook 문서](https://pyinstaller.org/en/latest/hooks.html)를
  기준으로 확인합니다.

### `DLL load failed` 또는 Torch/OpenCV 초기화 실패

- Python, Torch, OpenCV가 모두 64비트인지 확인합니다.
- 새 가상환경에서 CPU Torch를 다시 설치합니다.
- `--use-upx`를 제거합니다.
- 지원되는 Microsoft Visual C++ Redistributable을 설치합니다.
- CUDA가 필요하지 않다면 CPU wheel로 되돌립니다.

### Qt `platform plugin` 오류

- PyQt6와 PySide6를 같은 빌드 환경에 혼용하지 않습니다.
- `.venv`를 새로 만든 뒤 재빌드합니다.
- 빌드 로그에서 기본 PyInstaller PyQt6 hook 실행을 확인합니다.

### OCR 모델 다운로드 실패 또는 오프라인 PC

- 쓰기 가능한 `NINETY_NINE_EASYOCR_MODEL_DIR`를 지정합니다.
- 인터넷 PC에서 모델을 받은 후 동일 폴더를 오프라인 PC로 복사합니다.
- 프록시/인증서 오류를 우회하려고 TLS 검증을 끄지 않습니다.
- 모델 파일 손상 시 해당 `.pth`만 백업 후 제거하여 다시 받습니다.

### aiohttp HTTPS/인증서 오류

- Windows 시간과 루트 인증서를 갱신합니다.
- 회사 프록시는 승인된 프록시/CA 설정을 사용합니다.
- `certifi`가 설치된 빌드에서는 spec이 CA 데이터를 함께 수집합니다.
- 코드에서 `ssl=False`로 인증서 검증을 비활성화하지 않습니다.

### `PermissionError: dist\NinetyNineSeller.exe`

- 실행 중인 기존 EXE를 정상 종료합니다.
- 해당 경로의 남은 PyInstaller 자식 프로세스만 확인해 종료합니다.
- Explorer 미리보기, 백신 또는 동기화 도구의 파일 점유를 확인합니다.

### 아이콘이 이전 이미지로 보임

- `--clean` 빌드 후 EXE 파일명을 잠시 변경해 Windows 아이콘 캐시를 확인합니다.
- 원본 ICO에 16/32/48/256px 이미지가 포함되었는지 확인합니다.
- 작업 표시줄 바로가기를 삭제 후 다시 만듭니다.

### 바이러스 백신 오탐

- 백신을 끄거나 사용자에게 예외 등록을 강요하지 않습니다.
- 릴리스 EXE에 코드 서명을 적용하고 SHA-256을 함께 배포합니다.
- 보안 공급자의 오탐 신고 절차로 파일을 제출합니다.
- 깨끗한 전용 빌드 환경에서 동일 결과가 나오는지 확인합니다.

## 11. 릴리스 체크리스트

설치 검증은 `build.smoke_test_installer()`를 사용합니다. 이 함수는
`SmokeTest` 전처리 플래그로 별도 설치 파일을 컴파일하며, 정식 설치 파일은
실행하지 않습니다. 테스트 설치는 다른 AppId, 임시 경로, 바로가기 없음,
제거 프로그램/설치 등록 없음, 기존 프로그램 종료 없음으로 격리합니다.
`/DIR`만 바꿔 정식 설치 파일을 실행한 뒤 제거하면 실제 바로가기와 설치
등록 정보가 손상될 수 있으므로 금지합니다. EXE 스모크 테스트의 사용자
데이터 경로도 임시 프로필로 분리합니다. 사용자가 요청하지 않은 현재
설치 프로그램 업데이트나 재설치는 빌드 검증에 포함하지 않습니다.

- [ ] 깨끗한 `.release-venv`에서 의존성 설치
- [ ] `pytest` 전체 통과
- [ ] 기본/OCR 중 의도한 프로필 확인
- [ ] 콘솔 숨김 및 아이콘 확인
- [ ] EXE 실행 스모크
- [ ] Excel 저장/재개봉
- [ ] 외부 OCR 모델 경로 쓰기 권한 확인
- [ ] API 키·`.env`·SQLite 사용자 DB가 EXE에 포함되지 않았는지 확인
- [ ] 파일 크기와 SHA-256 기록
- [ ] 코드 서명 및 백신 평판 확인
