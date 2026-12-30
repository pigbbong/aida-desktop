# AIDA

**데이터베이스나 파일을 연결하고 평소 말로 질문하면, 데이터를 집계해 답과 차트로 보여 주는 Windows 데스크톱 앱입니다.**
어떤 데이터와 기준으로 계산했는지도 함께 보여 줍니다.

![질문하고 답을 받는 과정](docs/images/demo.gif)

## 설치

64비트 Windows 10/11이 필요합니다. PowerShell에 붙여 넣으세요.

```powershell
curl.exe -fL -o "$env:TEMP\AIDA-setup.exe" https://github.com/pigbbong/aida-desktop/releases/latest/download/AIDA-setup.exe
& "$env:TEMP\AIDA-setup.exe"
```

[Releases](https://github.com/pigbbong/aida-desktop/releases/latest)에서 직접 내려받아도 됩니다.
코드 서명을 하지 않은 파일이라 "Windows의 PC 보호" 창이 뜰 수 있습니다. **추가 정보 → 실행**을 누르면 설치됩니다.

## 시작하기

1. **설정**에서 AI 모델을 연결합니다. OpenAI나 Anthropic의 API key, 또는 ChatGPT 구독 로그인을 쓸 수 있습니다. API key를 쓰면 사용량만큼 요금이 나옵니다.
2. 프로젝트를 만들고 **데이터 추가**에서 파일이나 데이터베이스를 연결합니다.
3. 질문합니다. 예: `올해 진료과별 매출 순위 보여줘`

| 종류 | 연결할 수 있는 데이터 |
|---|---|
| 파일 | CSV, TSV, JSON, JSONL, Parquet, SQLite, 웹 접근 로그 |
| 데이터베이스 | PostgreSQL, MySQL, MariaDB, SQL Server, MongoDB, ODBC |
| 클라우드 | Google BigQuery |

SQL Server는 Microsoft ODBC Driver 17 또는 18이 필요합니다. 데이터베이스는 읽기 전용 계정으로 연결하기를 권합니다.

## 사용 예시

화면의 데이터는 모두 가상입니다.

### 질문하고 계산 기준 확인하기

> 환자가 몰리는 시간대에 대기가 심한 과는 어디야?

"몰리는", "심한"처럼 모호한 말을 AI가 어떻게 해석했는지 **AI가 정한 기준**에 나옵니다. 뜻이 다르면 "정정"을 눌러 말로 고칩니다.

<img src="docs/images/answer.png" alt="진료과별 평균 대기시간 순위와 계산 기준" width="720">

### 자주 보는 지표를 대시보드로 모으기

채팅에서 만든 차트나 직접 고른 지표를 카드로 모읍니다. **갱신**을 누르면 AI를 다시 부르지 않고 지금 데이터로 계산합니다.

<img src="docs/images/dashboard.png" alt="매출 현황 대시보드" width="720">

## 구조

```mermaid
flowchart LR
    UI["화면<br/>React · TypeScript"] <--> App["앱 본체<br/>Tauri · Rust"]
    App <--> Engine["분석 엔진<br/>Python · LangGraph"]
    Engine <-->|질문·구조 / 쿼리| AI["AI 모델"]
    Engine <-->|읽기 전용 쿼리 / 결과| DB[("데이터베이스")]
    Engine --- Duck["DuckDB<br/>파일 집계"]
```

- **AI는 쿼리를 쓰고, 숫자는 데이터베이스나 DuckDB가 계산합니다.**
- 쿼리는 실행 전에 읽기 전용인지 검사하고, 실행 시간을 제한합니다.
- 결과에서 중복으로 더한 합계, 이상한 비율 등을 찾으면 AI가 쿼리를 다시 쓰게 합니다(최대 2회).

## 데이터와 개인정보

- 선택한 AI 모델에는 질문, 이어지는 질문이면 앞 질문과 답, 테이블·컬럼 구조와 설명, 값 종류가 적은 컬럼의 값 일부, 숫자와 날짜의 범위를 보냅니다. **테이블 내용 전체, 비밀번호, 서버 주소는 보내지 않습니다.**
- 비밀번호와 API key는 Windows 자격 증명 관리자에, 프로젝트와 채팅은 내 PC에 저장합니다.
- 회사 데이터에 연결할 때는 외부 AI를 써도 되는지 먼저 확인하세요.

## 알려진 한계

- 질문의 뜻은 AI가 읽으므로 틀릴 수 있습니다. 중요한 숫자는 계산 기준과 쿼리를 확인하세요.
- 조직에서만 쓰는 용어나 코드 값은 메타데이터에 뜻을 적어야 제대로 읽습니다.
- 자동 업데이트는 없습니다. 새 버전은 위의 설치 명령을 다시 실행합니다.

<details>
<summary><b>소스에서 빌드하기</b></summary>

Node.js 22, Rust stable(MSVC), Visual Studio Build Tools(C++), Python 3.10 이상이 필요합니다.

```powershell
git clone https://github.com/pigbbong/aida-desktop.git
cd aida-desktop
npm.cmd ci
npm.cmd run tauri:release:bundle
```

설치 파일은 `src-tauri\target\release\bundle\nsis\`에 만들어집니다.

</details>

---

개인 프로젝트이며 AI를 활용하여 구현했습니다.
