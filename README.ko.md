# cad-audit-mcp

[![Indexed on TensorBlock MCP Index](https://mcp-index.tensorblock.co/v1/servers/github-voni1004-png-cad-audit-mcp-b09bb98e/badge.svg)](https://www.tensorblock.co/mcp/servers/github-voni1004-png-cad-audit-mcp-b09bb98e)

**AI 에이전트가 CAD 도면을 이미지로 눈대중하지 않도록.**

`cad-audit-mcp`는 AI 에이전트가 DXF 도면을 **결정론적으로 파싱**해 기하·레이어·블록·치수와 길이/면적/블록 물량(BOM)을 정확하게 추출하는 무료 오픈소스 **MCP 서버 + CLI + Agent Skill**입니다.

또한 **도면 품질 게이트**(`cad_audit`)로서 중복선, 제로 길이 객체, 미세하게 닫히지 않은 폴리라인, `0` 레이어에 방치된 객체, 빈 레이어, `Z ≠ 0` 3D 오염, 치수 문자 수동 변조를 찾아내고, 각 결함마다 정확한 좌표·`fix_hint`·저해상도 결함 크롭 PNG를 제공합니다.

## 주요 기능

- ezdxf 기반 결정론적 DXF 파싱(R12 ~ R2018+, ASCII/Binary).
- 폴리라인 bulge 호의 정확한 길이·면적 계산(신발끈 공식 + 원호 세그먼트 면적).
- 블록 INSERT 스케일·회전, MINSERT 배열, 중첩 블록, 블록 내부 0 레이어 상속 처리.
- `$INSUNITS` 기준 mm, cm, m, km, inch, ft, yd 단위 환산.
- 결함 크롭(최대 256px)과 콘택트 시트, 전체 도면 대비 Vision 토큰 절감 추정치 제공.
- 보안 가드: 로컬 `.dxf`만 허용, 경로 제한, 심볼릭 링크/UNC/URL 차단, 크기·객체 수 제한, 원자적 쓰기.

## 설치

```bash
pip install cad-audit-mcp   # 또는 uvx cad-audit-mcp
```

## MCP 툴

| 툴 | 설명 |
|---|---|
| `cad_inspect` | 버전, 단위, 경계 상자, 레이어, 블록, 문자/치수 요약 |
| `cad_extract_bom` | 레이어/블록/타입별 길이·면적·블록 수량 산출 (JSON/CSV/Markdown) |
| `cad_audit` | 품질 게이트: `gate_passed`, 결함 좌표, 수정 힌트, 결함 크롭 |
| `cad_render_preview` | 레이어/영역 지정 PNG·PDF 미리보기 |
| `cad_check_credits` | 로컬 무료 모드 안내 |

## CLI

```bash
cad-audit inspect plan.dxf
cad-audit bom plan.dxf --group-by layer --unit m --format markdown
cad-audit audit plan.dxf --output-dir ./audit_out   # 통과 0, 실패/오류 1
cad-audit render plan.dxf preview.png --layers WALL,DOOR
cad-audit credits
```

## 보안

- 로컬 `.dxf`만 읽습니다. URL, UNC 경로, `..` 경로 탈출, 심볼릭 링크/Junction, Windows 예약 장치명, NTFS ADS를 차단합니다.
- 파일 최대 100MB, DXF 객체 최대 500,000개.
- `CAD_AUDIT_ALLOWED_DIRS`로 읽기/쓰기 허용 폴더를 제한할 수 있습니다.

## 제한 사항

- DWG는 직접 읽지 않습니다(DXF로 변환 후 사용).
- 스플라인/타원 길이는 근사값입니다.
- 각도 치수의 문자 덮어쓰기는 v0.1에서 검사하지 않습니다.

## 라이선스

MIT
