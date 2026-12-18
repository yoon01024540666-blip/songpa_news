# 카포스 송파구지회 모닝 브리핑 생성기 (1차)

매일 데이터를 모아 B4 디자인의 카드뉴스 HTML 한 장(`out/YYYYMMDD.html`)을 만듭니다.

## 1차 범위
| 영역 | 상태 | 출처 |
|---|---|---|
| 날짜·호수 | 동작 | 자동 (월별 발행 순번) |
| 생활정보 (유가·날씨) | 키 넣으면 동작 · 없으면 "—" | 오피넷 / 기상청 단기예보 |
| 공동구매 현황 | **더미** | `data/groupbuys.json` |
| 공동구매 신청창 | **더미** (화면 흐름만, 저장 안 됨) | `GROUPBUY_APPLY_URL` 연결 시 실제 전송 |
| 01 리콜·무상수리 | 동작 | 자동차리콜센터 목록 + 상세(결함·조치·생산기간·대수·기간·문의) |
| 02 공지사항 | 동작 (수동 입력) | `data/notices.json` |
| 03 뉴스 · 자동차·정비 | 동작 | Google 뉴스 검색(정비업계·보험 정비요금·부품·전기차 정비 등) 최근 2일, 키워드 점수 + 여러 매체 보도 가산, 같은 사건 1건만 · 3건 |
| 03 뉴스 · 주요 뉴스 | 동작 | 한성사업본부 브리핑 상위 2건 → 오늘자 미발행이면 경향·한경 RSS |
| 쇼핑몰 | **더미** | `MALL_URL` (지금은 기존 쇼핑몰 주소) |

## 실행
```bash
pip install -r requirements.txt
cp .env.example .env     # OPINET_API_KEY, KMA_SERVICE_KEY 입력
python generate.py       # → out/오늘날짜.html
```

## 데이터 수정
- 자동차·정비 뉴스 검색어·가중치: `generate.py` 의 `AUTO_QUERIES`, `AUTO_W`, `AUTO_BAD`(내릴 기사)
- 공지: `data/notices.json` — `cat`(교육/행사/공지), `title`, `when`, `body`, `rows`([항목, 값]), `hide_after`(이 날짜 지나면 자동 숨김)
- 공동구매: `data/groupbuys.json` — `name`, `until`(마감일), `cur`/`goal`(신청/목표 수량), `price`/`sale`
  - 게이지 색: 40% 미만 회색 · 40~74% 파랑 · 75% 이상 주황. 마감일 지나면 자동 숨김

## 자동 발행 (GitHub Actions → Cloudflare Pages)

`.github/workflows/publish.yml` 이 월~금 07:10 · 08:10 · 09:10(한국시간)에 실행됩니다.
- 07·08시 시도: 한성 브리핑 오늘자가 올라와 있을 때만 발행, 없으면 건너뜀
- 09시 시도: 한성이 아직 없으면 경향·한경 RSS로 대체해서라도 발행
- 결과는 Cloudflare Pages 고정 주소(`https://songpa-brief.pro`, 예비 `https://songpa-brief.pages.dev`)에 덮어쓰기
- GitHub 예약 실행은 몇 분~수십 분 늦게 시작될 수 있습니다

### 처음 한 번 설정 (저장소 Settings → Secrets and variables → Actions)
Secrets 4개 등록
| 이름 | 값 |
|---|---|
| `OPINET_API_KEY` | 오피넷 인증키 |
| `KMA_SERVICE_KEY` | 공공데이터포털 기상청 인증키 |
| `CLOUDFLARE_API_TOKEN` | Cloudflare API 토큰 (권한: Account › Cloudflare Pages › Edit) |
| `CLOUDFLARE_ACCOUNT_ID` | Cloudflare 계정 ID |

(선택) Variables: `CF_PROJECT`(Pages 프로젝트 이름, 기본 songpa-brief), `SITE_URL`(카톡 미리보기용 주소)

등록 후 Actions 탭 → "모닝 브리핑 발행" → Run workflow 로 수동 실행해 확인합니다.
발행 요일을 바꾸려면 workflow 의 cron 과 `PUBLISH_DAYS`(호수 계산용, 0=월)를 함께 고칩니다.

## 2차 예정
Supabase(공지·공구·신청 저장, 관리자 로그인) · 신청 메일 알림(Resend) · Cloudflare Pages 배포 · 쇼핑몰 재구축

## 주소
| 사이트 | 주소 | 예비 |
|---|---|---|
| 모닝 브리핑 | https://songpa-brief.pro | songpa-brief.pages.dev |
| 쇼핑몰 | https://mall.songpa-brief.pro | songpa-mall.pages.dev |
| 관리자 | https://admin.songpa-brief.pro | songpa-admin.pages.dev |

배포는 GitHub Actions가 완성본을 올리는 방식. Cloudflare 쪽 GitHub 자동 빌드는 꺼둘 것 (켜면 저장소 전체를 올려 사이트를 덮어씀).
