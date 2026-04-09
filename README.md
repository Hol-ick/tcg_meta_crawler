# Marineford Collector

X(Twitter)에서 TCG 대회 결과를 자동 수집하고, 메타 분석 리포트를 생성하는 프로그램입니다.

---

## 빠른 시작 (처음 사용하는 분)

### 1단계: Python 설치

> 이미 설치되어 있다면 건너뛰세요.

1. [https://www.python.org/downloads/](https://www.python.org/downloads/) 접속
2. **Download Python 3.13.x** 버튼 클릭
3. 설치 시작 화면에서 **반드시** `Add Python to PATH` 체크
4. `Install Now` 클릭

![Add Python to PATH](https://docs.python.org/3/_images/win_installer.png)

> `Add Python to PATH`를 체크하지 않으면 프로그램이 Python을 찾지 못합니다.
> 체크를 빠뜨렸다면 Python을 삭제 후 다시 설치하세요.

### 2단계: 프로그램 다운로드

```
git clone https://github.com/Enceladus-X/tcg_meta_crawler.git
```

또는 GitHub 페이지에서 `Code > Download ZIP` 클릭 후 원하는 폴더에 압축 해제.

### 3단계: 실행

`Marineford_Collector.exe`를 더블클릭합니다.

> .exe 파일이 없는 경우 `_archive/run.bat`을 더블클릭해도 동일하게 작동합니다.

첫 실행 시 자동으로 진행되는 작업:
- Python 가상환경 생성
- 필요한 패키지 설치 (약 1~2분)
- Chromium 브라우저 다운로드 (약 1분)

### 4단계: X(Twitter) 로그인

크롤링을 하려면 X(Twitter) 계정 로그인이 필요합니다.

1. 프로그램에서 **`X 로그인`** 버튼 클릭
2. 브라우저가 열리면 X 계정으로 로그인
3. 로그인 완료 후 프로그램 창으로 돌아와 Enter

> 로그인은 **최초 1회만** 하면 됩니다.
> 세션이 만료되면 다시 로그인하라는 메시지가 표시됩니다.

### 5단계: 크롤링

1. **시작일** / **종료일** 입력 (YYMMDD 형식)
   - 예: `260401` = 2026년 4월 1일
   - 종료일을 비워두면 오늘 날짜가 적용됩니다
2. **크롤링 시작** 버튼 클릭
3. 완료되면 `output` 폴더에 결과가 저장됩니다

---

## 수집 결과 확인

크롤링이 끝나면 `output/` 폴더에 다음 파일이 생성됩니다:

| 파일 | 설명 |
|------|------|
| `results_YYYYMMDD.csv` | 수집된 대회 결과 원본 데이터 |
| `results_YYYYMMDD_preprocessed.xlsx` | 덱 이름 확인/수정용 엑셀 파일 |

### 덱 이름 수정 (선택)

1. `_preprocessed.xlsx` 파일을 엑셀로 열기
2. `deck_name` 열에서 잘못된 덱 이름이 있으면 수정 후 저장
3. `analyze.bat` 더블클릭하여 메타 분석 리포트 생성

---

## 메타 분석 리포트

`analyze.bat`을 더블클릭하면 `analysis/` 폴더에 리포트가 생성됩니다:

- 게임별 덱 사용률 랭킹 (Excel)
- 플레이어 랭킹
- 메타 점유율 차트 (PNG)

---

## 파일 구조

```
Marineford_Collector.exe   <- 더블클릭으로 실행 (GUI)
analyze.bat                <- 메타 분석 실행
start.bat                  <- 대시보드 (Streamlit, 고급)
config/
  shops.yaml               <- 크롤링 대상 X 계정 목록
  deck_aliases.yaml         <- 덱 이름 사전 (별칭 매핑)
  settings.yaml             <- 전역 설정
output/                     <- 수집 결과 CSV/Excel
analysis/                   <- 메타 분석 리포트
data/
  browser_session.json      <- X 로그인 세션 (자동 생성)
```

---

## 문제 해결

### "Python이 설치되어 있지 않습니다"

Python이 PATH에 등록되지 않은 상태입니다.
Python을 삭제 후 재설치하면서 `Add Python to PATH`를 체크하세요.

### "트윗이 수집되지 않았습니다"

X 로그인 세션이 만료되었을 가능성이 높습니다.

1. `X 로그인` 버튼 클릭
2. 로그인 완료 후 다시 크롤링

### "가상환경이 손상되었습니다"

프로젝트 폴더 이름을 변경하면 발생합니다.
프로그램이 자동으로 재생성하므로 크롤링 시작만 누르면 됩니다.

### 크롤링이 중간에 멈춤

X(Twitter)의 봇 감지에 걸렸을 수 있습니다.
5~10분 후 다시 시도하세요.

---

## 고급 사용법

### 콘솔 모드 (main.py)

개발자용 -- GUI 대신 명령어로 직접 실행할 수 있습니다:

```batch
.venv\Scripts\python main.py --handle Marineford_TCG --since 260401
.venv\Scripts\python main.py --handle Marineford_TCG --since 260401 --until 260430
.venv\Scripts\python main.py --handle Marineford_TCG --days 7
```

### 대시보드 (start.bat)

`start.bat`을 더블클릭하면 웹 브라우저에서 실시간 대시보드가 열립니다.
수집 데이터 조회, 파싱 결과 확인 등을 UI에서 할 수 있습니다.

---

## 시스템 요구사항

- Windows 10 이상
- Python 3.11 이상
- 인터넷 연결 (크롤링 + 첫 실행 시 패키지 다운로드)
