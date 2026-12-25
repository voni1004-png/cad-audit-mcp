# cad-audit-mcp

## v0.3.0: 근거 이미지가 있는 신뢰 측정 (기본 MCP 도구)

기본 MCP 도구는 7개입니다: `cad_inspect_source`, `cad_audit_integrity`, `cad_propose_takeoff_map`, `cad_measure_qto`, `cad_render_proof_overlay`, `cad_auto_clean`, `cad_export_boq_report`.

모든 v0.3 결과에는 `status`(ok, warning, needs_confirmation, error)가 있고, `ok`는 status가 ok일 때만 true입니다. 단위 미설정, 확인 없이 중복선 포함, Z값 미지정 상태에서는 확정 수량 대신 `provisional_items`만 돌려줍니다.

DWG는 사용자 PC에 설치된 변환기(ODA File Converter 우선, LibreDWG dwg2dxf 보조)로 변환합니다. LibreDWG 결과에는 신뢰도 경고가 붙고, 변환기가 없으면 `DWG_CONVERTER_NOT_FOUND` 오류와 다음 단계를 돌려줍니다. 변환기는 동봉하지 않습니다.

v0.2 도구는 CLI와 Python API에 남아 있고, MCP에서는 `CAD_AUDIT_TOOLSET=legacy` 또는 `all`로 노출합니다.


**AI 에이전트가 CAD 도면을 이미지로 눈대중하지 않도록.**

`cad-audit-mcp`는 AI 에이전트가 DXF 도면을 **결정론적으로 파싱**해 기하·레이어·블록·치수와 길이/면적/블록 물량(BOM)을 정확하게 추출하는 무료 오픈소스 **MCP 서버 + CLI + Agent Skill**입니다.

또한 **도면 품질 게이트**(`cad_audit`)로서 중복선, 제로 길이 객체, 미세하게 닫히지 않은 폴리라인, `0` 레이어에 방치된 객체, 빈 레이어, `Z ≠ 0` 3D 오염, 치수 문자 수동 변조를 찾아내고, 각 결함마다 정확한 좌표·`fix_hint`·저해상도 결함 크롭 PNG를 제공합니다.

## v0.2.0 새 기능: 검사에서 산출물까지

- `dxf_auto_fix`: 길이 0 객체·중복 객체를 지우고 모델 공간의 0 레이어 객체를 옮겨 `<이름>_clean.dxf` 사본을 만듭니다. 원본은 절대 바꾸지 않습니다.
- `dxf_to_boq_xlsx`: 레이어별·레이어×유형별·블록별 길이·면적·개수를 수식이 들어간 엑셀 산출근거표로 저장합니다.
- `dxf_qa_report_html`: 결함 확대 이미지가 포함된 자체 완결형 HTML 검수 보고서를 만듭니다.

![정리 전후 비교(합성 데모)](docs/demo/before_after.png)

개발자가 아니어도 쓸 수 있는 설치 방법: [docs/INSTALL.ko.md](docs/INSTALL.ko.md)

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
| `dxf_auto_fix` | 정리된 `*_clean.dxf` 사본 생성(검증 결과 포함) |
| `dxf_to_boq_xlsx` | 수식 포함 엑셀 산출근거표 |
| `dxf_qa_report_html` | 결함 크롭 포함 HTML 검수 보고서 |

## CLI

```bash
cad-audit inspect plan.dxf
cad-audit bom plan.dxf --group-by layer --unit m --format markdown
cad-audit audit plan.dxf --output-dir ./audit_out   # 통과 0, 실패/오류 1
cad-audit render plan.dxf preview.png --layers WALL,DOOR
cad-audit credits
cad-audit fix plan.dxf                 # plan_clean.dxf 생성
cad-audit boq-xlsx plan_clean.dxf --unit m
cad-audit qa-report plan_clean.dxf --compare-with plan.dxf
```

## 보안

- 로컬 `.dxf`만 읽습니다. URL, UNC 경로, `..` 경로 탈출, 심볼릭 링크/Junction, Windows 예약 장치명, NTFS ADS를 차단합니다.
- 파일 최대 100MB, DXF 객체 최대 500,000개.
- `CAD_AUDIT_ALLOWED_DIRS`로 읽기/쓰기 허용 폴더를 제한할 수 있습니다.

## 제한 사항

- DWG는 직접 읽지 않습니다(DXF로 변환 후 사용).
- 스플라인/타원 길이는 근사값입니다.
- 각도 치수의 문자 덮어쓰기는 검사하지 않습니다.
- `dxf_auto_fix`는 같은 종류의 객체가 완전히 겹친 중복만 지웁니다. 일부만 겹친 선은 합치지 않고, 닫히지 않은 폴리선·Z≠0·치수 문자 수정은 자동으로 고치지 않습니다. 같은 도형이 서로 다른 레이어에 있으면 레이어마다 한 개씩 남기고 각 레이어 안의 중복만 지웁니다(`remove_cross_layer_duplicates=true`이면 레이어와 상관없이 한 개만 남깁니다).
- 모델 공간의 `0` 레이어 객체는 기본적으로 `LAYER0_MOVED` 레이어로 옮깁니다(블록 정의 안의 0 레이어 객체는 CAD 규칙상 정상이므로 그대로 둡니다).

## 라이선스

MIT
