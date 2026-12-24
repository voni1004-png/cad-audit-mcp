# cad-audit-mcp 설치·사용 안내 (개발자가 아닌 분용)

CAD 도면(DXF)을 **검사 → 정리 → 엑셀 수량표 → 검수 보고서** 순서로 처리하는 도구입니다.
명령어는 Windows에서는 **PowerShell**, Mac에서는 **터미널**에 붙여 넣어 실행합니다.

> DWG 파일은 바로 읽을 수 없습니다. CAD 프로그램에서 **다른 이름으로 저장 → DXF**로 먼저 바꿔 주세요.

## 1. 준비물: uv 설치 (처음 한 번만)

`uv`는 파이썬 프로그램을 한 줄로 실행해 주는 무료 도구입니다.

- Windows (PowerShell):

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

- Mac (터미널):

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
```

설치가 끝나면 창을 한 번 닫았다가 다시 열고 `uv --version`을 입력해 버전 숫자가 나오면 성공입니다.

### Git도 필요합니다 (PyPI 등록 전까지만)

아래 실행 명령은 GitHub에서 바로 받아 실행하므로 PC에 **Git**이 있어야 합니다. `git --version`을 입력했을 때 버전 숫자가 나오지 않으면 설치하세요.

- Windows: <https://git-scm.com/download/win> 에서 설치 파일을 받아 기본값으로 설치합니다. 또는 PowerShell에서 `winget install --id Git.Git -e`
- Mac: 터미널에서 `git --version`을 입력하면 설치 안내가 뜨는 경우가 많습니다. 또는 <https://git-scm.com/download/mac>

설치 후 창을 다시 여세요. PyPI에 등록된 뒤에는 `uvx cad-audit-mcp`처럼 Git 없이 실행할 수 있습니다.

## 2. 도면 정리하기 (원본은 그대로 둡니다)

도면 폴더에서 명령 창을 여는 가장 쉬운 방법:

- **Windows 11**: 파일 탐색기에서 도면 폴더를 열고 빈 곳을 오른쪽 클릭 → **터미널에서 열기**.
- **Windows 10**: 탐색기 주소창에 `powershell`을 입력하고 Enter.
- **Mac**: Finder에서 폴더를 오른쪽 클릭 → **폴더에서 새로운 터미널 열기** (서비스 메뉴에 없으면 터미널에서 `cd ` 까지 입력한 뒤 폴더를 끌어다 놓고 Enter).

직접 이동하려면 Windows는 `cd "$HOME\Desktop\도면"`(OneDrive 바탕화면이면 `cd "$HOME\OneDrive\Desktop\도면"`), Mac은 `cd ~/Desktop/도면`을 씁니다.

먼저 무엇이 고쳐질지만 확인합니다.

```powershell
uvx --from git+https://github.com/voni1004-png/cad-audit-mcp.git cad-audit fix 평면도.dxf --dry-run
```

- `--dry-run`은 **무엇을 고칠지만 보여 주고 파일은 만들지 않습니다.** 결과의 `changes` 목록을 확인하세요.
- 괜찮으면 `--dry-run`을 빼고 다시 실행합니다.

```powershell
uvx --from git+https://github.com/voni1004-png/cad-audit-mcp.git cad-audit fix 평면도.dxf
```

같은 폴더에 `평면도_clean.dxf`가 생깁니다. 길이 0 객체와 완전히 겹친 중복 객체를 지우고, 모델 공간의 `0` 레이어 객체를 `LAYER0_MOVED` 레이어로 옮깁니다.
결과의 `verification.passed`가 `true`이면 저장된 파일을 다시 열어 확인까지 마친 것입니다.

## 3. 엑셀 산출근거표 만들기

```powershell
uvx --from git+https://github.com/voni1004-png/cad-audit-mcp.git cad-audit boq-xlsx 평면도_clean.dxf --unit m
```

`평면도_clean_boq.xlsx`가 생깁니다. 시트 구성:

| 시트 | 내용 |
|---|---|
| 요약 | 총 길이, 총 면적, 객체 수, 블록 삽입 개수 |
| 레이어별 | 레이어별 객체 수·길이·면적 |
| 레이어x유형 | 산출근거표. 노란색 **단가** 칸에 값을 넣으면 **금액**이 자동 계산됩니다 |
| 블록별 | 나무·벤치 같은 블록의 삽입 개수와 내부 길이·면적 |
| 상세내역 | 객체 하나하나의 목록(위 시트 수식의 원자료) |

합계는 엑셀 수식이라 상세내역을 고치면 다시 계산됩니다. `--unit m`은 결과를 미터로 환산합니다(도면 단위 그대로 쓰려면 생략).

## 4. 검수 보고서 만들기

```powershell
uvx --from git+https://github.com/voni1004-png/cad-audit-mcp.git cad-audit qa-report 평면도_clean.dxf --compare-with 평면도.dxf
```

`평면도_clean_qa_report.html`이 생깁니다. 더블클릭하면 브라우저에서 열립니다. 통과/보완 필요 판정, 지적 사항 표(좌표·조치 방법), 결함 위치 확대 이미지, 레이어별 수량, 블록 수량이 한 파일에 들어 있고, `--compare-with`를 주면 정리 전·후 비교표가 함께 나옵니다.

## 5. AI 비서(Claude Desktop, Cursor 등)에서 쓰기

MCP 설정 파일에 아래를 추가한 뒤 **앱을 완전히 종료했다가 다시 시작**합니다.

- Claude Desktop: 메뉴 **Settings → Developer → Edit Config**. 파일 위치는 Windows `%APPDATA%\Claude\claude_desktop_config.json`, Mac `~/Library/Application Support/Claude/claude_desktop_config.json` 입니다.
- Cursor: 프로젝트 또는 사용자 폴더의 `.cursor/mcp.json`.

```json
{
  "mcpServers": {
    "cad-audit": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/voni1004-png/cad-audit-mcp.git", "cad-audit-mcp"]
    }
  }
}
```

그다음 AI에게 이렇게 말하면 됩니다.

> "바탕화면 도면 폴더의 평면도.dxf를 검사하고, 정리한 사본과 엑셀 수량표, 검수 보고서를 만들어 줘."

## 자주 묻는 질문

- **원본이 바뀌나요?** 아니요. 결과는 항상 새 파일로 저장됩니다. 같은 이름의 결과 파일이 이미 있으면 `_2`가 붙은 새 파일을 만듭니다.
- **자동으로 고쳐지지 않는 것은?** 닫히지 않은 폴리선, Z값이 0이 아닌 객체, 손으로 고친 치수 문자는 보고서에서 알려 주기만 하고 자동으로 바꾸지 않습니다. 일부만 겹친 선도 합치지 않습니다.
- **수량이 실제보다 크게 나와요.** 닫힌 폴리선과 해치 면적은 각각 더해지고, 중복선이 남아 있으면 길이가 두 번 계산됩니다. 정리한 `_clean.dxf`로 다시 산출해 보세요.
- **한글 파일 이름**도 사용할 수 있습니다. 경로에 공백이 있으면 큰따옴표로 감싸 주세요. 예: `"평면 도.dxf"`
