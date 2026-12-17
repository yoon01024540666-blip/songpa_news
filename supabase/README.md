# Supabase (songpa_news · 서울 리전)

프로젝트: `palomftvlsdibzejedov` — https://palomftvlsdibzejedov.supabase.co

| 테이블 | 용도 | 비로그인 | 관리자 |
|---|---|---|---|
| site_settings | 지회명·전화·카톡 링크 | 읽기 | 수정 |
| admin_settings | 알림 받을 메일 | ✕ | 수정 |
| notices | 카드뉴스 02 공지 (공지/교육/행사, 노출 기간) | 기간 내 읽기 | 전체 |
| groupbuys | 공동구매 (목표·마감·현재 수량 자동 집계) | 게시분 읽기 | 전체 |
| groupbuy_applications | 공동구매 신청 | 쓰기만 | 전체 |
| product_categories / products | 쇼핑몰 품목 60종 (대분류 → 중분류 parent_id → 품목) | 게시분 읽기 | 전체 |
| order_requests | 쇼핑몰 주문 요청 | 쓰기만 | 전체 |
| admins | 관리자 계정 목록 | ✕ | 읽기 |

- 페이지에 들어가는 키는 공개용(publishable) 키뿐. 신청·주문 내역은 비로그인 상태로 읽을 수 없음(RLS).
- 내부 함수(`is_admin`, 수량 집계 트리거)는 `private` 스키마에 둬 API로 호출 불가.
- 관리자 추가: Authentication에서 사용자 생성 → `insert into public.admins(user_id, name) values ('<uuid>', '이름');`

## 관리자
- 관리자 페이지: web/admin (Cloudflare Pages `songpa-admin`)
- 관리자 = `admin_emails`에 등록된 메일 + 인증된 계정 (또는 `admins` 테이블)
- 사진: Storage `media` 버킷 (공개 읽기, 관리자만 올리기·지우기). 올릴 때 긴 변 1600px JPEG로 줄임
