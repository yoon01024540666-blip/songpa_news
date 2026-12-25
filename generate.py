#!/usr/bin/env python3
"""
송파 데일리 브리프 카드뉴스 생성기

구조 (원본과 동일한 3분할):
  1) 수집   — 뉴스(한성사업본부 브리핑, 미발행 시 RSS), 자동차리콜센터 리콜/무상수리, 오피넷 유가, 기상청 날씨
  2) LLM    — (선택) RSS 대체 경로의 뉴스 선별·요약 + 한 줄 팁. 키 없으면 생략
  3) 템플릿 — templates/card.html 에 주입 → out/YYYYMMDD.html (CSS·이미지 내장 단일 파일)

사용:
  python generate.py                 # 오늘 날짜로 생성
  python generate.py --date 20261209 # 날짜 지정 (뉴스는 해당 시점 RSS 기준)
  python generate.py --no-llm        # LLM 없이 (RSS 요약문 사용)

환경변수(.env): ANTHROPIC_API_KEY, OPINET_API_KEY, KMA_SERVICE_KEY 등 — .env.example 참고
"""
from __future__ import annotations

import argparse
import base64
import calendar
import datetime as dt
import email.utils
import html
import json
import logging
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import quote

import requests
from bs4 import BeautifulSoup
from jinja2 import Environment, FileSystemLoader

ROOT = Path(__file__).resolve().parent
KST = dt.timezone(dt.timedelta(hours=9))
UA = {"User-Agent": "Mozilla/5.0 (CARPOS cardnews bot)"}
WEEKDAY_KO = "월화수목금토일"

log = logging.getLogger("cardnews")


# ─────────────────────────── 설정 ───────────────────────────
def load_env(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def cfg(key: str, default: str = "") -> str:
    return os.environ.get(key, default)


# ─────────────────────────── 공통 ───────────────────────────
def get(url: str, tries: int = 3, **kw) -> requests.Response:
    for n in range(tries):
        try:
            r = requests.get(url, headers=UA, timeout=20, **kw)
            r.raise_for_status()
            return r
        except requests.RequestException:
            if n == tries - 1:
                raise
            time.sleep(1.5 * (n + 1))


def clean(text: str) -> str:
    text = html.unescape(text or "")
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


# ─────────────────────────── 1-A. 뉴스: 한성사업본부 DAILY BRIEF (원본 방식) ───────────────────────────
def build_hansung(today: dt.date, k: int) -> list[dict]:
    """한성 브리핑 '주요 뉴스' 상위 k건을 그대로 사용 (이미 선별·요약된 상태).
    페이지는 항상 '최신호'만 보여주므로 날짜가 오늘과 다르면 빈 목록 반환 → RSS 방식으로 대체."""
    base = cfg("HANSUNG_URL", "https://hansung-cardnews-production.up.railway.app").rstrip("/")
    try:
        soup = BeautifulSoup(get(f"{base}/daily").text, "lxml")
    except Exception as e:
        log.warning("한성 브리핑 실패: %s", e)
        return []
    big = soup.select_one(".date-big")
    m = re.match(r"(\d{1,2})\.(\d{1,2})", big.get_text(strip=True) if big else "")
    if not m or (int(m.group(1)), int(m.group(2))) != (today.month, today.day):
        log.warning("한성 브리핑 날짜 불일치(%s) → 아직 오늘자 미발행", big.get_text(strip=True) if big else "?")
        return []
    tag = next((t for t in soup.select(".section-tag") if "주요" in t.get_text()), None)
    box = tag.find_next_sibling("div", class_="news") if tag else None
    out = []
    for i, ni in enumerate(box.select("details.ni") if box else [], 1):
        head = ni.select_one(".headline")
        src = head.select_one(".src") if head else None
        source = clean(src.get_text()).lstrip("·").strip() if src else ""
        if src:
            src.decompose()
        summary = clean(ni.select_one(".detail").get_text(" ")) if ni.select_one(".detail") else ""
        if not head or not summary:
            continue
        headline = clean(head.get_text())
        url = find_article(headline, source) or f"{base}/daily?d={today:%Y%m%d}&hn={i:02d}"
        out.append({"headline": headline, "summary": summary, "source": source, "url": url})
        if len(out) == k:
            break
    log.info("한성 브리핑 뉴스 %d건", len(out))
    return out


# ─────────────────────────── 1-B. 뉴스: RSS 직접 수집 (대체 경로) ───────────────────────────
NEWS_FEEDS = [
    # (출처명, RSS URL)
    ("경향신문", "https://www.khan.co.kr/rss/rssdata/total_news.xml"),
    ("한국경제", "https://www.hankyung.com/feed/all-news"),
    ("한국경제", "https://www.hankyung.com/feed/economy"),
    ("한국경제", "https://www.hankyung.com/feed/realestate"),
    ("한국경제", "https://www.hankyung.com/feed/international"),
]
SKIP_TITLE = re.compile(r"^\[(포토|사진|영상|부고|인사|오늘의 운세|모닝브리핑)\]|부고|인사\]|운세|날씨\]")


def fetch_news_candidates(now: dt.datetime, hours: int = 24) -> list[dict]:
    seen, items = set(), []
    for source, url in NEWS_FEEDS:
        try:
            soup = BeautifulSoup(get(url).content, "xml")
        except Exception as e:
            log.warning("RSS 실패 %s: %s", url, e)
            continue
        for it in soup.find_all("item"):
            title = clean(it.title.text if it.title else "")
            link = clean(it.link.text if it.link else "")
            link = re.sub(r"[?&]utm_[^#]*", "", link).rstrip("/")
            if not title or not link or link in seen or SKIP_TITLE.search(title):
                continue
            pub = None
            if it.find("pubDate"):
                try:
                    pub = email.utils.parsedate_to_datetime(it.find("pubDate").text)
                except Exception:
                    pass
            elif it.find("dc:date") or it.find("date"):
                try:
                    pub = dt.datetime.fromisoformat((it.find("dc:date") or it.find("date")).text.strip())
                except Exception:
                    pass
            if pub and not (now - dt.timedelta(hours=hours) <= pub <= now + dt.timedelta(hours=1)):
                continue
            desc = clean(it.description.text) if it.description else ""
            seen.add(link)
            items.append({"source": source, "title": title, "url": link, "desc": desc, "pub": pub,
                          "category": clean(it.category.text) if it.category else ""})
    # 최신순 정렬 (출처가 섞이도록) — LLM 에는 상위 150건만 보냄
    items.sort(key=lambda x: x["pub"] or dt.datetime(1970, 1, 1, tzinfo=KST), reverse=True)
    log.info("뉴스 후보 %d건", len(items))
    return items


def fetch_article_text(url: str, limit: int = 2500) -> str:
    """기사 본문 추출 (경향: p.content_text / 한경: #articletxt), 실패 시 og:description"""
    try:
        soup = BeautifulSoup(get(url).content, "html.parser")
    except Exception as e:
        log.warning("본문 실패 %s: %s", url, e)
        return ""
    parts: list[str] = []
    if "khan.co.kr" in url:
        parts = [p.get_text(" ", strip=True) for p in soup.select("p.content_text")]
    elif "hankyung.com" in url:
        box = soup.select_one("#articletxt")
        if box:
            for t in box.select("figure, figcaption, script, style, .ad-area"):
                t.decompose()
            parts = [box.get_text(" ", strip=True)]
    text = clean(" ".join(parts))
    if len(text) < 80:
        og = soup.find("meta", property="og:description")
        text = clean(og["content"]) if og and og.get("content") else text
    return text[:limit]


# ─────────────────────────── 2. LLM ───────────────────────────
AUDIENCE = ("서울 송파구 자동차 정비업체 사장님들(카포스 회원). 경제·부동산·교통·자동차·법/제도·"
            "소상공인 정책·증시 등 생업과 생활에 영향을 주는 뉴스를 선호. 연예·스포츠·사건사고 가십 제외. "
            "정치적으로 한쪽에 치우친 이슈는 피하고 사실 위주로.")


def claude(prompt: str, max_tokens: int = 2000) -> str:
    key = cfg("ANTHROPIC_API_KEY")
    r = requests.post(
        "https://api.anthropic.com/v1/messages",
        headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
        json={"model": cfg("LLM_MODEL", "claude-sonnet-5-5"), "max_tokens": max_tokens,
              "messages": [{"role": "user", "content": prompt}]},
        timeout=120,
    )
    r.raise_for_status()
    return "".join(b.get("text", "") for b in r.json()["content"])


def parse_json(text: str):
    m = re.search(r"(\[.*\]|\{.*\})", text, re.S)
    return json.loads(m.group(1) if m else text)


def select_news(cands: list[dict], k: int) -> list[dict]:
    lines = "\n".join(f"{i}. [{c['source']}] {c['title']}" for i, c in enumerate(cands))
    prompt = (f"독자: {AUDIENCE}\n\n아래 최근 24시간 기사 제목 중 이 독자에게 가장 유용한 {k}건을 고르세요. "
              f"같은 사건은 1건만. 중요도 순.\n\n{lines}\n\n"
              f"JSON 배열(번호만)로만 답하세요. 예: [3, 17, 5]")
    idx = parse_json(claude(prompt, 200))
    return [cands[i] for i in idx if isinstance(i, int) and 0 <= i < len(cands)][:k]


def summarize_news(items: list[dict]) -> list[dict]:
    blocks = "\n\n".join(f"### {i}\n제목: {it['title']}\n본문: {it['body']}" for i, it in enumerate(items))
    prompt = (
        "아래 기사들을 카드뉴스용으로 정리하세요.\n"
        "- headline: 30자 이내 핵심 제목 (원제목의 따옴표·말머리 제거, 사실만)\n"
        "- summary: 2~3문장, 120~220자, 평서문(~했다/~한다), 본문에 있는 사실만. 추측·의견 금지.\n\n"
        f"{blocks}\n\n"
        'JSON 배열로만 답하세요: [{"i":0,"headline":"...","summary":"..."}, ...]'
    )
    out = {d["i"]: d for d in parse_json(claude(prompt, 3000))}
    for i, it in enumerate(items):
        d = out.get(i, {})
        it["headline"] = d.get("headline") or it["title"]
        it["summary"] = d.get("summary") or it["body"][:200]
    return items


def daily_tip(date_label: str) -> str:
    prompt = (f"독자: {AUDIENCE}\n{date_label} 카드뉴스 카카오톡 미리보기용 '정비소 경영 한 줄 팁'을 "
              "40자 내외 한 문장으로. 따옴표 없이 문장만.")
    return clean(claude(prompt, 100)).strip('"')


KEYWORDS = {
    3: ["자동차", "차량", "전기차", "정비", "리콜", "유가", "기름값", "휘발유", "경유", "보험료", "자동차보험",
        "소상공인", "자영업", "부가세", "종합소득세", "최저임금", "카드수수료"],
    2: ["금리", "기준금리", "대출", "부동산", "아파트", "전세", "교통", "GTX", "철도", "환율", "물가",
        "증시", "코스피", "세금", "세법", "규제", "법 개정", "정부", "송파", "서울시"],
    1: ["경제", "수출", "반도체", "AI", "고용", "임금"],
}
DEMOTE = re.compile(r"연예|배우|가수|아이돌|야구|축구|배드민턴|골프|올림픽|드라마|살인|폭행|성범죄|탄핵|국민의힘|민주당|\[포토\]|\[단독\]")


def first_sentences(text: str, limit: int = 220) -> str:
    """문장 단위로 limit 자 이내까지 자름"""
    sents = re.split(r"(?<=[다요음함])\.\s+", text.strip())
    out = ""
    for snt in sents:
        snt = snt.rstrip(".") + "."
        if out and len(out) + len(snt) > limit:
            break
        out = (out + " " + snt).strip()
    return out if len(out) <= limit + 60 else out[:limit].rstrip() + "…"


def rule_select(cands: list[dict], k: int) -> list[dict]:
    """LLM 없이 쓰는 키워드 점수 선별 (출처 균형: 출처당 최대 3건)"""
    def score(c):
        t = (c["title"] + " " + c["desc"][:120]).replace("유가족", "")
        s = sum(w for w, kws in KEYWORDS.items() for kw in kws if kw in t)
        return s - (10 if DEMOTE.search(c["title"]) else 0)
    picked, per_src = [], {}
    for c in sorted(cands, key=score, reverse=True):
        if per_src.get(c["source"], 0) >= 3:
            continue
        if any(c["title"][:12] == p["title"][:12] for p in picked):
            continue
        picked.append(c)
        per_src[c["source"]] = per_src.get(c["source"], 0) + 1
        if len(picked) == k:
            break
    return picked


def build_news(now: dt.datetime, k: int, use_llm: bool) -> list[dict]:
    cands = fetch_news_candidates(now)
    if not cands:
        return []
    if use_llm:
        try:
            picked = select_news(cands[:150], k)
        except Exception as e:
            log.warning("LLM 선별 실패 → 기본 선별: %s", e)
            picked = cands[:k]
    else:
        picked = rule_select(cands, k)
    for it in picked:
        it["body"] = fetch_article_text(it["url"]) or it["desc"]
    if use_llm:
        try:
            return summarize_news(picked)
        except Exception as e:
            log.warning("LLM 요약 실패 → 원문 발췌: %s", e)
    for it in picked:
        it["headline"] = it["title"]
        it["summary"] = first_sentences(it["body"] or it["desc"], 150)
    return picked


# ─────────────────────────── 2-B. 자동차·정비 뉴스 (Google 뉴스 검색 RSS) ───────────────────────────
AUTO_QUERIES = [
    "정비업계 OR 정비업체 OR 정비공임 OR 정비요금 OR 카센터",
    "자동차보험 정비 OR 자동차보험료 OR 수리비 OR 보험 수리",
    "자동차관리법 OR 자동차검사 OR 자동차 부품 가격 OR 애프터마켓",
    "전기차 정비 OR 전기차 수리 OR 배터리 수리 OR 하이브리드 정비",
]
AUTO_W = {
    6: ["정비업", "정비공임", "정비요금", "공임", "카센터", "정비업체", "정비소", "애프터마켓", "출장정비"],
    4: ["자동차보험", "보험료", "수리비", "부품", "자동차관리법", "자동차검사", "정비"],
    2: ["전기차", "하이브리드", "배터리", "국토부", "국토교통부", "금융위", "손보", "보험사", "단속", "과태료"],
}
AUTO_BAD = re.compile(r"기능사|자격증 취득|직업전문학교|고등학교|학생|업무협약|MOU|협약 체결|사회공헌|봉사|기부|"
                      r"포토|화보|영상|중학생|황당|충격|경악|페라리|람보르기니|슈퍼카|연예|배우|가수|"
                      r"재건축|재개발|정비사업|정비구역|정비계획|추진위|도시정비|주거환경|하천 정비|도로 정비|"
                      r"주택|분양|아파트|건설사|시공사|국토부 - 정비업계|LH")
AUTO_BAD_SRC = {"vietnam.vn"}  # 번역 재게시 사이트 등
GN = "https://news.google.com/rss/search?hl=ko&gl=KR&ceid=KR:ko&q="


def _norm(t: str) -> str:
    return re.sub(r"[^가-힣A-Za-z0-9]", "", t)


def _similar(a: str, b: str) -> bool:
    """제목 글자 2-gram 겹침으로 같은 사건인지 판단"""
    ga = {a[i:i + 2] for i in range(len(a) - 1)}
    gb = {b[i:i + 2] for i in range(len(b) - 1)}
    return bool(ga and gb) and len(ga & gb) / min(len(ga), len(gb)) >= 0.45


def ago(t: dt.datetime, now: dt.datetime) -> str:
    h = int((now - t).total_seconds() // 3600)
    return "방금" if h < 1 else (f"{h}시간 전" if h < 24 else f"{h // 24}일 전")


AUTO_TOPICS = [  # 위에서부터 먼저 맞는 주제로 분류 (정비수가처럼 보험+정비 겹치면 정비업계)
    ("정비업계", ["정비업", "정비수가", "수가", "정비공임", "정비요금", "공임", "카센터", "정비소", "정비업체", "출장정비", "애프터마켓"]),
    ("보험", ["보험", "손해율", "손보", "보상"]),
    ("전기차", ["전기차", "배터리", "하이브리드", "충전"]),
    ("부품", ["부품", "타이어", "엔진오일", "필터"]),
    ("제도", ["자동차관리법", "자동차검사", "국토부", "국토교통부", "단속", "과태료", "리콜"]),
]


def _topic(title: str) -> str:
    for name, kws in AUTO_TOPICS:
        if any(kw in title for kw in kws):
            return name
    return "기타"


def find_article(headline: str, source: str) -> str | None:
    """한성 브리핑에는 원문 링크가 없어서, 제목·언론사로 구글 뉴스에서 원문 기사를 찾는다."""
    try:
        soup = BeautifulSoup(get(GN + quote(f"{headline} when:3d")).content, "xml")
    except Exception as e:
        log.warning("원문 기사 검색 실패 (%s): %s", headline[:12], e)
        return None
    best = None
    hn = _norm(headline)
    for it in soup.find_all("item")[:15]:
        src = clean(it.source.text) if it.source else ""
        title = clean(it.title.text)
        if src and title.endswith(" - " + src):
            title = title[: -len(src) - 3].strip()
        same_src = bool(source) and (source in src or src in source)
        similar = _similar(hn, _norm(title))
        if same_src and similar:
            return clean(it.link.text)
        if best is None and (same_src or similar):
            best = clean(it.link.text)
    time.sleep(0.3)
    return best


def build_auto_news(now: dt.datetime, k: int = 3, hours: int = 24) -> list[dict]:
    raw = []
    for q in AUTO_QUERIES:
        try:
            soup = BeautifulSoup(get(GN + quote(q + " when:1d")).content, "xml")
        except Exception as e:
            log.warning("구글뉴스 실패 (%s): %s", q[:12], e)
            continue
        for it in soup.find_all("item"):
            src = clean(it.source.text) if it.source else ""
            title = clean(it.title.text)
            if src and title.endswith(" - " + src):
                title = title[: -len(src) - 3].strip()
            try:
                t = email.utils.parsedate_to_datetime(it.pubDate.text)
            except Exception:
                continue
            if now - t > dt.timedelta(hours=hours) or not title:
                continue
            if src.lower() in AUTO_BAD_SRC:
                continue
            raw.append({"title": title, "source": src, "url": clean(it.link.text), "t": t})
        time.sleep(0.5)
    # 같은 사건끼리 묶기 → 여러 언론이 다룬 이슈일수록 가산점
    clusters: list[list[dict]] = []
    for r in sorted(raw, key=lambda x: x["t"], reverse=True):
        n = _norm(r["title"])
        for c in clusters:
            if _similar(n, _norm(c[0]["title"])):
                if all(x["source"] != r["source"] for x in c):
                    c.append(r)
                break
        else:
            clusters.append([r])
    scored = []
    for c in clusters:
        head = c[0]
        txt = " ".join(x["title"] for x in c)
        sc = sum(w for w, ks in AUTO_W.items() for kw in ks if kw in txt)
        sc += min(len(c) - 1, 4) * 3  # 여러 매체 보도
        if AUTO_BAD.search(head["title"]):
            sc -= 20
        if sc > 0:
            scored.append((sc, head["t"], {**head, "outlets": len(c), "when": ago(head["t"], now)}))
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)
    # 한 주제(보험 등)가 몰리지 않게 주제당 1건씩 먼저 고르고, 모자라면 점수순으로 채움
    out, used = [], set()
    for x in scored:
        tp = _topic(x[2]["title"])
        if tp not in used:
            out.append(x[2]); used.add(tp)
        if len(out) == k:
            break
    for x in scored:
        if len(out) == k:
            break
        if x[2] not in out and _topic(x[2]["title"]) != "보험":
            out.append(x[2])
    log.info("자동차·정비 뉴스 후보 %d건(묶음 %d) → %d건", len(raw), len(clusters), len(out))
    return out


# ─────────────────────────── 3. 리콜·무상수리 (car.go.kr) ───────────────────────────
CAR = "https://www.car.go.kr"
ID_RE = re.compile(r"detailView\('(\d+)'")


def month_window(d: dt.date) -> tuple[str, str]:
    """원본 링크 규칙: 전월 1일 ~ 익월 말일"""
    y, m = (d.year, d.month - 1) if d.month > 1 else (d.year - 1, 12)
    start = dt.date(y, m, 1)
    y2, m2 = (d.year, d.month + 1) if d.month < 12 else (d.year + 1, 1)
    end = dt.date(y2, m2, calendar.monthrange(y2, m2)[1])
    return start.isoformat(), end.isoformat()


RECALL_FAILED = False  # 리콜센터 접속 자체가 실패했는지 (진짜 '새 리콜 없음'과 구분)


def scrape_car_list(path: str, today: dt.date, extra: str = "", pages: int = 4) -> list[dict]:
    """목록은 날짜 내림차순 + 미래 시정개시일이 앞에 오므로 몇 페이지 읽는다.
    무상수리 목록은 </li> 가 없는 HTML 이라 lxml 파서로 읽어야 항목이 분리된다."""
    frm = (today - dt.timedelta(days=45)).isoformat()
    to = (today + dt.timedelta(days=90)).isoformat()
    rows = []
    for page in range(1, pages + 1):
        url = f"{CAR}{path}?currentPageNo={page}&searchFromDate={frm}&searchToDate={to}{extra}"
        try:
            soup = BeautifulSoup(get(url).text, "lxml")
        except Exception as e:
            log.warning("리콜센터 %s p%d 실패: %s", path, page, e)
            if page == 1:
                global RECALL_FAILED
                RECALL_FAILED = True
            break
        time.sleep(0.5)
        found = 0
        for li in soup.select("ul.board-hrznt-list > li"):
            a = li.select_one("a")
            strong = li.select_one("a strong")
            meta = [x.get_text(strip=True) for x in li.select("ol li")]
            if not a or not strong or len(meta) < 2:
                continue
            try:
                date = dt.date.fromisoformat(meta[1])
            except ValueError:
                continue
            m = ID_RE.search(a.get("onclick", ""))
            rows.append({"title": clean(strong.get_text(" ")), "date": date, "id": m.group(1) if m else None})
            found += 1
        if not found:
            break
        if pages > 4:  # 모아보기 채우기: 한 달 전 건까지 닿을 때까지
            if min(r["date"] for r in rows) < today - dt.timedelta(days=31):
                break
        elif len([r for r in rows if r["date"] <= today]) >= 6:
            break
    return rows


def fetch_car_detail(kind: str, rid: str) -> dict:
    """상세 페이지 표(th→td)를 dict 로. kind: grts(무상수리) / stat(리콜)"""
    path, key = ("/ri/grts/detail.do", "gratischeckId") if kind == "grts" else ("/ri/stat/detail.do", "recallId")
    r = None
    for n in range(4):
        try:
            r = requests.post(f"{CAR}{path}", data={key: rid, "ctype": "O"}, headers=UA, timeout=20)
            r.raise_for_status()
            break
        except Exception as e:
            r = None
            if n == 3:
                log.warning("리콜 상세 실패 %s %s: %s", kind, rid, e)
                return {}
            time.sleep(2 * (n + 1))
    soup = BeautifulSoup(r.text, "lxml")
    out = {}
    for tr in soup.select("table tr"):
        ths, tds = tr.select("th"), tr.select("td")
        for th, td in zip(ths, tds):
            out[th.get_text(" ", strip=True)] = clean(td.get_text(" "))
    time.sleep(1.0)
    return out


def split_recall_title(title: str):
    """'[현대] 아반떼 N - 엔진제어장치(ECU) 관련 무상수리' → ('현대', '아반떼 N', '엔진제어장치(ECU) 관련 무상수리')"""
    m = re.match(r"\[(.+?)\]\s*(.+?)\s+-\s+(.+)", title)
    if not m:
        return None
    return m.group(1).strip(), m.group(2).strip(), m.group(3).strip()


MAKER_ALIAS = {"비엠더블유": "BMW", "메르세데스벤츠": "벤츠", "메르세데스-벤츠": "벤츠", "폭스바겐그룹코리아": "폭스바겐",
               "아우디폭스바겐코리아": "아우디", "포르쉐코리아": "포르쉐", "한국토요타자동차": "토요타", "혼다코리아": "혼다",
               "스텔란티스코리아": "스텔란티스", "볼보자동차코리아": "볼보", "재규어랜드로버코리아": "재규어랜드로버"}


def maker_label(maker: str, models: str) -> str:
    m = MAKER_ALIAS.get(maker, maker)
    return "" if models.upper().startswith(m.upper()) else m


def short_model(models: str, limit: int = 14) -> str:
    """차종명: 'A7 55 TFSI e qu. Premium 등 2차종' → 'A7 55 TFSI e… 등 2차종'"""
    m = re.match(r"(.+?)(\s*등\s*\d+\s*차종)$", models)
    base, tail = (m.group(1), m.group(2)) if m else (models, "")
    if len(base) > limit:
        base = base[:limit].rstrip(" .,") + "…"
    return base + tail


def short_part(part: str, limit: int = 14) -> str:
    """부위 이름: '… 관련 무상수리/리콜' 꼬리 제거, 너무 길면 자름"""
    part = re.sub(r"\s*(관련\s*)?(무상\s*수리|무상\s*점검|리콜|시정조치)\s*$", "", part).strip()
    part = re.sub(r"\s*관련$", "", part).strip()
    return part if len(part) <= limit else part[:limit].rstrip() + "…"


def short_desc(text: str, limit: int = 70) -> str:
    """결함 내용 한 줄 요약 (AI 없이 정형 문구 정리)"""
    t = clean(text)
    t = re.sub(r"(이|가)?\s*확인됨에\s*따른\s*(무상\s*수리|무상\s*점검|리콜|시정조치).*$", "", t)
    t = re.sub(r"에\s*따른\s*(무상\s*수리|무상\s*점검|리콜|시정조치).*$", "", t)
    t = re.sub(r"(으)?로\s*인(해|하여)", "로", t)
    t = t.strip(" .,")
    if t.endswith("가능성"):
        t += " 있음"
    if len(t) > limit:
        cut = t[:limit]
        sp = max(cut.rfind(","), cut.rfind(" "))
        t = (cut[:sp] if sp > limit * 0.6 else cut).rstrip(" ,") + "…"
    return t


def fmt_span(s: str, unit: str = "month") -> str:
    """'2021-01-06 ~ 2026-10-30' → '2021.01 ~ 2026.10' (unit=day 이면 일까지)"""
    def one(x):
        x = x.strip()
        m = re.match(r"(\d{4})-(\d{2})-(\d{2})", x)
        if not m:
            return x
        return f"{m.group(1)}.{m.group(2)}" + (f".{m.group(3)}" if unit == "day" else "")
    parts = [p for p in s.split("~")]
    return " ~ ".join(one(p) for p in parts).strip()


def build_recalls(today: dt.date, k: int) -> list[dict]:
    out = []
    sources = [("grts", "/ri/grts/list.do", "", "무상수리"), ("stat", "/ri/stat/list.do", "&ctype=O", "리콜")]
    for kind, path, extra, label in sources:
        try:
            rows = scrape_car_list(path, today, extra, pages=RECALL_PAGES)
        except Exception as e:
            log.warning("리콜센터 실패 %s: %s", path, e)
            continue
        for r in rows:
            if r["date"] > today:  # 시정개시일이 미래인 건 제외
                continue
            sp = split_recall_title(r["title"])
            if not sp:
                continue
            maker, models, part = sp
            model_key = re.sub(r"\s*등\s*\d+\s*차종$", "", models).strip()
            frm, to = month_window(r["date"])
            if kind == "grts":
                url = (f"{CAR}/ri/grts/list.do?currentPageNo=1&searchFld=3&searchWord={quote(model_key)}"
                       f"&searchFromDate={frm}&searchToDate={to}")
            else:
                url = (f"{CAR}/ri/stat/list.do?ctype=O&currentPageNo=1&searchProductName={quote(model_key)}"
                       f"&searchFromDate={frm}&searchToDate={to}")
            out.append({"kind": label, "src": kind, "id": r["id"], "maker": maker, "models": models,
                        "headline": " ".join(x for x in [maker_label(maker, models), short_model(models)] if x) + f" — {short_part(part)}", "date": r["date"], "url": url})
    out.sort(key=lambda x: x["date"], reverse=True)
    global RECALL_ALL
    RECALL_ALL = list(out)
    out = out[:k]
    for it in out:  # 상세 정보는 보여줄 건만 조회
        fill_recall_detail(it)
    log.info("리콜·무상수리 %d건 (최근 목록 %d건)", len(out), len(RECALL_ALL))
    return out


def fill_recall_detail(it: dict) -> None:
    d = fetch_car_detail(it["src"], it["id"]) if it.get("id") else {}
    desc = d.get("무상점검내용") or d.get("결함내용") or ""
    n = re.sub(r"\D", "", d.get("대수") or d.get("대상수량") or "")
    qty = f"{int(n):,}대" if n else ""
    prod = fmt_span(d.get("생산기간", ""))
    period = d.get("무상수리기간") or d.get("시정기간") or ""
    it.update({
        "desc": short_desc(desc) if desc else "",
        "action": d.get("조치사항") or d.get("시정방법") or "",
        "target": " · ".join(x for x in [f"{prod} 생산" if prod else "", qty] if x),
        "period": fmt_span(period, "day"),
        "contact": d.get("기타문의", ""),
        "date_label": f"{it['date']:%Y.%m.%d}" if isinstance(it["date"], dt.date) else str(it["date"]).replace("-", "."),
        "detail": bool(d),
    })


RECALL_ALL: list[dict] = []
RECALL_PAGES = 4  # 모아보기가 비어 있는 첫 실행만 더 깊게 읽음


def build_recall_archive(today: dt.date, top: list[dict], prev: list[dict], days: int = 31, fetch_max: int = 15) -> list[dict]:
    """최근 한 달 리콜·무상수리 모아보기. 지난번 목록에 새로 잡힌 건을 더하고, 상세는 새 건만 조금씩 조회."""
    since = (today - dt.timedelta(days=days)).isoformat()
    iso = lambda d: d.isoformat() if isinstance(d, dt.date) else str(d)[:10]
    arc = {}
    for it in prev or []:
        if isinstance(it, dict) and iso(it.get("date", "")) >= since:
            arc[(it.get("src"), str(it.get("id")))] = {**it, "date": iso(it["date"])}
    for it in RECALL_ALL + top:
        if iso(it["date"]) < since:
            continue
        key = (it["src"], str(it["id"]))
        old = arc.get(key, {})
        arc[key] = {**old, **{k: v for k, v in it.items() if v not in ("", None)}, "date": iso(it["date"])}
    items = sorted(arc.values(), key=lambda x: x["date"], reverse=True)
    n, t0 = 0, time.time()
    for it in items:
        if it.get("detail") or n >= fetch_max or time.time() - t0 > 60:  # 리콜센터가 느릴 때 발행이 늦어지지 않게
            continue
        try:
            fill_recall_detail(it); n += 1
        except Exception as e:  # noqa: BLE001
            log.warning("리콜 상세 실패 %s: %s", it.get("id"), e)
    for it in items:
        it.setdefault("date_label", it["date"].replace("-", "."))
    log.info("리콜 모아보기 %d건 (상세 새로 조회 %d건)", len(items), n)
    return items


# ─────────────────────────── 4. 유가 (오피넷) ───────────────────────────
OPINET = "https://www.opinet.co.kr/api"


def build_oil(today: dt.date) -> dict | None:
    key = cfg("OPINET_API_KEY")
    if not key:
        log.info("OPINET_API_KEY 없음 → 유가 생략")
        return None
    sido, area = cfg("OPINET_SIDO", "01"), cfg("REGION_GU", "송파구")
    try:
        sigun = cfg("OPINET_SIGUN")
        if not sigun:  # 지역명으로 시군구 코드 조회
            codes = get(f"{OPINET}/areaCode.do", params={"out": "json", "code": key, "area": sido}).json()
            sigun = next(a["AREA_CD"] for a in codes["RESULT"]["OIL"] if a["AREA_NM"] == area)
        data = get(f"{OPINET}/avgSigunPrice.do",
                   params={"out": "json", "code": key, "sido": sido, "sigun": sigun}).json()
        prices = {o["PRODCD"]: float(o["PRICE"]) for o in data["RESULT"]["OIL"]}
        return {"gasoline": f"{prices['B027']:,.0f}", "diesel": f"{prices['D047']:,.0f}",
                "area": area, "asof": f"{today.month}/{today.day}"}
    except Exception as e:
        log.warning("유가 실패: %s", e)
        return None


# ─────────────────────────── 4-1. 코스피·코스닥 (전 거래일 종가) ───────────────────────────
def _num(v) -> float:
    return float(str(v).replace(",", ""))


def build_market() -> dict | None:
    """코스피·코스닥 전 거래일 종가와 전날 대비 방향. 네이버 증권 → 실패 시 야후 파이낸스."""
    out = {}
    for key, naver, yahoo in (("kospi", "KOSPI", "%5EKS11"), ("kosdaq", "KOSDAQ", "%5EKQ11")):
        try:
            d = get(f"https://m.stock.naver.com/api/index/{naver}/basic").json()
            val, chg = _num(d["closePrice"]), _num(d["compareToPreviousClosePrice"])
        except Exception as e:  # noqa: BLE001
            log.warning("%s 네이버 실패: %s → 야후", naver, e)
            try:
                m = get(f"https://query1.finance.yahoo.com/v8/finance/chart/{yahoo}?range=5d&interval=1d",
                        ).json()["chart"]["result"][0]
                closes = [c for c in m["indicators"]["quote"][0]["close"] if c is not None]
                val, chg = closes[-1], closes[-1] - closes[-2]
            except Exception as e2:  # noqa: BLE001
                log.warning("%s 야후도 실패: %s", naver, e2)
                continue
        out[key] = {"value": f"{val:,.2f}", "chg": f"{abs(chg):,.2f}",
                    "dir": "up" if chg > 0 else "down" if chg < 0 else "flat"}
    return out or None


# ─────────────────────────── 5. 날씨 (기상청 단기예보) ───────────────────────────
KMA = "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/getVilageFcst"
SKY = {"1": "맑음", "3": "구름많음", "4": "흐림"}
PTY = {"1": "비", "2": "비/눈", "3": "눈", "4": "소나기"}


def build_weather(now: dt.datetime) -> dict | None:
    """오늘 하루 날씨: 대표 하늘상태 · 최고/최저 · (발행 시각 이후) 최대 강수확률"""
    key = cfg("KMA_SERVICE_KEY")
    if not key:
        log.info("KMA_SERVICE_KEY 없음 → 날씨 생략")
        return None
    # 02시 발표분(02:10 이후 제공)은 당일 최고/최저를 모두 포함
    base = now if now.hour * 60 + now.minute >= 2 * 60 + 15 else now - dt.timedelta(days=1)
    base_date, base_time = base.strftime("%Y%m%d"), ("0200" if base.date() == now.date() else "2300")
    params = {"serviceKey": key, "dataType": "JSON", "numOfRows": 1000, "pageNo": 1,
              "base_date": base_date, "base_time": base_time,
              "nx": cfg("KMA_NX", "62"), "ny": cfg("KMA_NY", "126")}
    items = None
    for url in (KMA, KMA.replace("https://", "http://")):  # https 가 끊기는 환경 대비
        try:
            j = get(url, tries=2, params=params).json()
            if j["response"]["header"]["resultCode"] != "00":
                raise ValueError(j["response"]["header"]["resultMsg"])
            items = j["response"]["body"]["items"]["item"]
            break
        except Exception as e:
            log.warning("날씨 요청 실패(%s): %s", url.split(":")[0], e)
    if not items:
        return build_weather_backup(now)
    today = now.strftime("%Y%m%d")
    by: dict[str, dict[str, str]] = {}
    for it in items:
        if it["fcstDate"] == today:
            by.setdefault(it["fcstTime"], {})[it["category"]] = it["fcstValue"]
    if not by:
        return None
    temps = [float(v["TMP"]) for v in by.values() if "TMP" in v]
    tmax = next((float(v["TMX"]) for v in by.values() if "TMX" in v), max(temps))
    tmin = next((float(v["TMN"]) for v in by.values() if "TMN" in v), min(temps))
    from_t = max(now.strftime("%H00"), "0600")
    later = {t: v for t, v in by.items() if t >= from_t} or by
    pop = max(int(v.get("POP", 0)) for v in later.values())
    # 대표 하늘: 낮(06~21시)에 비·눈이 있으면 그것, 아니면 가장 흐린 상태
    day = {t: v for t, v in by.items() if "0600" <= t <= "2100"} or by
    ptys = [v.get("PTY", "0") for v in day.values() if v.get("PTY", "0") != "0"]
    if ptys:
        sky = PTY.get(max(set(ptys), key=ptys.count), "비")
    else:
        skys = [v.get("SKY", "1") for v in day.values()]
        sky = SKY.get(max(set(skys), key=skys.count), "")
    return {"sky": sky, "tmax": round(tmax), "tmin": round(tmin), "rain": pop}


def build_weather_backup(now: dt.datetime) -> dict | None:
    """기상청 접속이 안 될 때 예비: Open-Meteo (송파구 좌표, 키 없음)"""
    try:
        d = get("https://api.open-meteo.com/v1/forecast", params={
            "latitude": cfg("WX_LAT", "37.5145"), "longitude": cfg("WX_LON", "127.1059"),
            "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
            "timezone": "Asia/Seoul", "forecast_days": 1}).json()["daily"]
        c = int(d["weather_code"][0])
        sky = ("맑음" if c == 0 else "구름많음" if c in (1, 2) else "흐림" if c in (3, 45, 48)
               else "눈" if c in (71, 73, 75, 77, 85, 86) else "비")
        log.warning("기상청 대신 예비 날씨(Open-Meteo) 사용")
        return {"sky": sky, "tmax": round(d["temperature_2m_max"][0]), "tmin": round(d["temperature_2m_min"][0]),
                "rain": int(d["precipitation_probability_max"][0] or 0)}
    except Exception as e:  # noqa: BLE001
        log.warning("예비 날씨도 실패: %s", e)
        return None


def load_prev_archive() -> list:
    base = (cfg("OG_URL") or "").rstrip("/")
    if not base:
        return []
    try:
        j = requests.get(f"{base}/data/recalls.json?t={int(time.time())}", timeout=10).json()
        return j.get("items", []) if isinstance(j, dict) else []
    except Exception:  # noqa: BLE001
        return []


def load_last(today: dt.date) -> dict:
    """직전에 발행된 페이지의 data/last.json (리콜·날씨 예비용)"""
    base = (cfg("OG_URL") or "").rstrip("/")
    if not base:
        return {}
    try:
        j = requests.get(f"{base}/data/last.json?t={int(time.time())}", timeout=10).json()
        return j if isinstance(j, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


# ─────────────────────────── 6. 공지·공동구매 (1차: data/*.json 더미) ───────────────────────────
def load_json(name: str, default):
    p = ROOT / "data" / name
    if not p.exists():
        return default
    return json.loads(p.read_text(encoding="utf-8"))


def gb_tone(p: int, light: bool) -> str:
    if p >= 75:
        return "#C2410C" if light else "#FF7A1A"
    if p >= 40:
        return "#0083A8" if light else "#22B8E0"
    return "#8E8E93"


SB_URL = cfg("SUPABASE_URL", "https://palomftvlsdibzejedov.supabase.co")
SB_KEY = cfg("SUPABASE_KEY", "sb_publishable__4CPefprBJN75B11TKW7CA_WXYBMf9-")  # 공개용 키 (읽기·신청만 가능)


def sb_get(path: str):
    """관리자 페이지에서 관리하는 데이터를 Supabase에서 읽는다. 실패하면 None."""
    try:
        r = requests.get(f"{SB_URL}/rest/v1/{path}", headers={"apikey": SB_KEY, "Authorization": f"Bearer {SB_KEY}"}, timeout=15)
        r.raise_for_status()
        return r.json()
    except Exception as e:  # noqa: BLE001
        log.warning("Supabase 읽기 실패 (%s): %s — data/*.json 으로 대체", path.split("?")[0], e)
        return None


def _won(n) -> str:
    return f"{int(n):,}원" if n not in (None, "") else ""


def build_groupbuys(today: dt.date) -> list[dict]:
    rows = sb_get("groupbuys?select=id,name,regular_price,sale_price,unit,goal,ends_on,cur_count,cur_offset,images,image_url"
                  f"&published=eq.true&ends_on=gte.{today:%Y-%m-%d}&order=ends_on")
    if rows is None:
        src = [{**g, "unit": "개", "live": False} for g in load_json("groupbuys.json", [])]
    else:
        src = [{"id": g["id"], "name": g["name"], "until": g["ends_on"], "cur": (g["cur_count"] or 0) + (g["cur_offset"] or 0),
                "goal": g["goal"], "unit": g.get("unit") or "개", "live": True,
                "img": (g.get("images") or [None])[0] or g.get("image_url"),
                "price": _won(g["regular_price"]) if g["regular_price"] and g["sale_price"] and g["regular_price"] > g["sale_price"] else "",
                "sale": _won(g["sale_price"]) or "가격 문의"} for g in rows]
    out = []
    for g in src:
        end = dt.date.fromisoformat(g["until"])
        if end < today:
            continue
        pct = min(100, round(g["cur"] / max(1, g["goal"]) * 100))
        out.append({**g, "pct": pct, "color": gb_tone(pct, False), "lcolor": gb_tone(pct, True),
                    "until": f"{end.month}.{end.day}({WEEKDAY_KO[end.weekday()]})",
                    "dday": "D-DAY" if end == today else f"D-{(end - today).days}"})
    return out


def build_notices(today: dt.date) -> list[dict]:
    rows = sb_get("notices?select=category,title,when_text,body,rows,show_from,hide_after&published=eq.true&order=sort")
    if rows is None:
        src = load_json("notices.json", [])
    else:
        src = [{"cat": n["category"], "title": n["title"], "when": n.get("when_text") or "", "body": n.get("body") or "",
                "rows": n.get("rows") or [], "show_from": n.get("show_from"), "hide_after": n.get("hide_after")} for n in rows]
    out = []
    for n in src:
        if n.get("hide_after") and dt.date.fromisoformat(n["hide_after"]) < today:
            continue
        if n.get("show_from") and dt.date.fromisoformat(n["show_from"]) > today:
            continue
        out.append({**n, "rows": [tuple(r) for r in n.get("rows", [])]})
    return out


# ─────────────────────────── 8. 카톡 공유 썸네일·소개 글 ───────────────────────────
INTRO = "서울특별시자동차전문정비사업조합 송파구지회가 매일 아침 전하는 정비업 브리핑"


def today_line(recalls, auto_news, market, weather) -> str:
    parts = []
    if recalls:
        parts.append(f"리콜·무상수리 {len(recalls)}건")
    if auto_news:
        parts.append(f"정비뉴스 {len(auto_news)}건")
    if market and market.get("kospi"):
        k = market["kospi"]
        parts.append(f"코스피 {k['value']}{ {'up': '▲', 'down': '▼'}.get(k['dir'], '') }")
    if weather:
        parts.append(f"{weather['sky']} {weather['tmax']}/{weather['tmin']}°")
    return " · ".join(parts)


def make_og_image(path: Path, today: dt.date, line: str) -> None:
    """1200×630 카톡·SNS 미리보기 이미지"""
    from PIL import Image, ImageDraw, ImageFont
    F = ROOT / "assets" / "fonts"
    W, H = 1200, 630
    im = Image.new("RGB", (W, H), "#0A0A0B")
    d = ImageDraw.Draw(im)
    pt_xb = lambda s: ImageFont.truetype(str(F / "Pretendard-ExtraBold.otf"), s)
    pt_sb = lambda s: ImageFont.truetype(str(F / "Pretendard-SemiBold.otf"), s)
    bc_sb = lambda s: ImageFont.truetype(str(F / "BarlowCondensed-SemiBold.ttf"), s)
    bc_b = lambda s: ImageFont.truetype(str(F / "BarlowCondensed-Bold.ttf"), s)
    # 워드마크 (로고 대신)
    d.text((72, 64), "SONGPA", font=bc_b(72), fill="#FFFFFF", anchor="lt")
    d.text((76, 146), " ".join("DAILY BRIEF"), font=bc_sb(32), fill="#22B8E0", anchor="lt")
    # 오른쪽 위 호수
    f = bc_sb(30)
    txt = f"NO. {next_issue_no(today)}"
    w = d.textlength(" ".join(txt), font=f)
    d.text((W - 72 - w, 72), " ".join(txt), font=f, fill="#8E8E93")
    # 날짜
    big = bc_sb(250)
    mmdd = f"{today:%m.%d}"
    x0, y_base = 64, 470
    d.text((x0, y_base), mmdd, font=big, fill="#FFFFFF", anchor="ls")
    wx = x0 + d.textlength(mmdd, font=big) + 20
    d.text((wx, y_base - 62), today.strftime("%a").upper(), font=bc_b(58), fill="#22B8E0", anchor="ls")
    d.text((wx, y_base - 8), str(today.year), font=bc_sb(42), fill="#8E8E93", anchor="ls")
    # 제목·요약
    d.text((W - 72, 330), "송파 모닝", font=pt_xb(64), fill="#FFFFFF", anchor="rs")
    d.text((W - 72, 410), "브리핑", font=pt_xb(64), fill="#FFFFFF", anchor="rs")
    d.line([(72, 528), (W - 72, 528)], fill="#26262A", width=2)
    f = pt_sb(32)
    while line and d.textlength(line, font=f) > W - 144:
        line = line.rsplit(" · ", 1)[0]
    d.text((72, 578), line or INTRO, font=f, fill="#C7C7CC", anchor="ls")
    im.save(path, optimize=True)


# ─────────────────────────── 7. 렌더링 ───────────────────────────
def data_uri(path: Path) -> str:
    mime = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
    return f"data:{mime};base64,{base64.b64encode(path.read_bytes()).decode()}"


def next_issue_no(d: dt.date) -> str:
    """이번 달 발행 요일(PUBLISH_DAYS, 기본 매일) 중 몇 번째인지로 호수 계산 → '2612-07'"""
    days = {int(x) for x in cfg("PUBLISH_DAYS", "0,1,2,3,4,5,6").split(",") if x.strip()}
    n = sum(1 for k in range(1, d.day + 1) if dt.date(d.year, d.month, k).weekday() in days)
    return f"{d:%y%m}-{max(n, 1):02d}"


def render(ctx: dict) -> str:
    env = Environment(loader=FileSystemLoader(ROOT / "templates"), autoescape=True)
    return env.get_template("card.html").render(**ctx)


class _Collect(logging.Handler):
    def __init__(self):
        super().__init__(logging.WARNING)
        self.items = []

    def emit(self, record):
        msg = re.sub(r"(serviceKey|certkey|code|key)=[^&\s'\"]+", r"\1=***", record.getMessage())
        self.items.append(msg[:300])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="YYYYMMDD (기본: 오늘)")
    ap.add_argument("--no-llm", action="store_true")
    ap.add_argument("--news", type=int, default=2, help="일반 뉴스(한성) 건수")
    ap.add_argument("--auto-news", type=int, default=3, help="자동차·정비 뉴스 건수")
    ap.add_argument("--recalls", type=int, default=3)
    ap.add_argument("--out", help="출력 파일 경로")
    ap.add_argument("--require-hansung", action="store_true",
                    help="한성 브리핑 오늘자가 없으면 생성하지 않고 종료코드 3 (자동 발행의 이른 시도용)")
    ap.add_argument("--extra-head", default="", help="(테스트용) <head>에 추가할 HTML 파일 경로")
    args = ap.parse_args()

    load_env(ROOT / ".env")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    warn = _Collect()
    logging.getLogger().addHandler(warn)
    started = dt.datetime.now(KST)

    now = dt.datetime.now(KST)
    if args.date:
        d = dt.datetime.strptime(args.date, "%Y%m%d").date()
        now = now.replace(year=d.year, month=d.month, day=d.day)
    today = now.date()
    use_llm = not args.no_llm and bool(cfg("ANTHROPIC_API_KEY"))

    weekday = WEEKDAY_KO[today.weekday()]
    org = cfg("ORG_NAME", "송파구지회")

    news = []
    if cfg("NEWS_SOURCE", "hansung") == "hansung":
        news = build_hansung(today, args.news)
    if not news and args.require_hansung:
        log.info("한성 브리핑 오늘자 없음 → 이번 시도는 건너뜀 (다음 시도 때 다시 확인)")
        return 3
    if not news:
        log.info("RSS 직접 수집으로 뉴스 구성")
        news = build_news(now, args.news, use_llm)
    auto_news = build_auto_news(now, args.auto_news)
    global RECALL_PAGES
    prev_archive = load_prev_archive()
    oldest = min((str(x.get("date", ""))[:10] for x in prev_archive), default="")
    if not prev_archive or oldest > (today - dt.timedelta(days=28)).isoformat():
        RECALL_PAGES = 12  # 모아보기가 아직 한 달을 못 채웠으면 깊게 읽음
    recalls = build_recalls(today, args.recalls)
    last = load_last(today)
    if not recalls and RECALL_FAILED and last.get("recalls"):
        recalls = last["recalls"]
        log.warning("리콜센터 접속 실패 → 직전 발행(%s)의 리콜 목록 사용", last.get("date"))
    market = build_market()
    weather = build_weather(now)
    if not weather and last.get("weather") and last.get("weather_date") == today.isoformat():
        weather = last["weather"]
        log.warning("날씨 접속 실패 → 오늘 앞서 발행한 날씨 사용")
    groupbuys = build_groupbuys(today)
    notices = build_notices(today)

    line = today_line(recalls, auto_news, market, weather)
    tip = cfg("OG_DESCRIPTION") or (f"{INTRO}. 오늘 {line}" if line else INTRO)
    logo = ROOT / "assets" / "logo_white.png"
    apply_url = cfg("GROUPBUY_APPLY_URL")  # 1차: 비어 있음 → 신청은 화면 흐름만(더미)
    ctx = {
        "org": org, "org_full": cfg("ORG_FULL", "서울특별시자동차전문정비사업조합 송파구지회"),
        "tel": cfg("TEL", "02-448-4550"),
        "issue_no": next_issue_no(today),
        "d": {"mmdd": f"{today:%m.%d}", "year": today.year, "wd_ko": weekday,
              "wd_en": today.strftime("%a").upper(), "full_ko": f"{today.year}년 {today.month}월 {today.day}일 {weekday}요일"},
        "og_site_name": cfg("OG_SITE_NAME", "SONGPA DAILY BRIEF"),
        "og_title": f"송파 모닝 브리핑 · {today.month}월 {today.day}일({weekday})",
        "og_description": tip, "og_url": cfg("OG_URL"),
        "og_image": cfg("OG_IMAGE") or ((cfg("OG_URL").rstrip("/") + f"/og.png?d={today:%Y%m%d}") if cfg("OG_URL") else ""),
        "logo_src": data_uri(logo),
        "news": news, "auto_news": auto_news, "recalls": recalls, "market": market, "weather": weather,
        "groupbuys": groupbuys, "notices": notices,
        "groupbuys_json": json.dumps([{k: g.get(k) for k in ("id", "img", "name", "until", "dday", "cur", "goal", "unit", "live", "pct", "lcolor", "price", "sale")} for g in groupbuys], ensure_ascii=False).replace("</", "<\\/"),
        "apply_url_json": json.dumps(apply_url or None),
        "sb_json": json.dumps({"url": SB_URL, "key": SB_KEY}),
        "mall_url": cfg("MALL_URL", "https://mall.songpa-brief.pro/"),
        "homepage_url": cfg("HOMEPAGE_URL", "https://aiview.insightworks.io/shop-homepage"),
        "extra_head": Path(args.extra_head).read_text(encoding="utf-8") if args.extra_head else "",
    }
    out = Path(args.out) if args.out else ROOT / "out" / f"{today:%Y%m%d}.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(ctx), encoding="utf-8")
    try:
        make_og_image(out.parent / "og.png", today, line)
    except Exception as e:
        log.warning("썸네일 생성 실패: %s", e)
    status = {
        "generated_at": dt.datetime.now(KST).isoformat(timespec="seconds"),
        "elapsed_sec": round((dt.datetime.now(KST) - started).total_seconds(), 1),
        "date": today.isoformat(), "issue_no": ctx["issue_no"],
        "news_source": "hansung" if news and "hansung" in (news[0].get("url") or "") else ("rss" if news else "none"),
        "counts": {"auto_news": len(auto_news), "news": len(news), "recalls": len(recalls),
                   "notices": len(notices), "groupbuys": len(groupbuys)},
        "market": bool(market), "weather": bool(weather),
        "runner": os.environ.get("RUNNER_NAME") or "local",
        "warnings": warn.items[-30:],
    }
    (out.parent / "data").mkdir(exist_ok=True)
    (out.parent / "data" / "last.json").write_text(json.dumps({
        "date": today.isoformat(), "recalls": recalls,
        "weather": weather, "weather_date": today.isoformat() if weather else None}, ensure_ascii=False, default=str), encoding="utf-8")
    try:
        archive = build_recall_archive(today, [] if RECALL_FAILED else recalls, prev_archive)
        (out.parent / "data" / "recalls.json").write_text(json.dumps({
            "updated": dt.datetime.now(KST).isoformat(timespec="minutes"), "days": 31, "items": archive},
            ensure_ascii=False, default=str), encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        log.warning("리콜 모아보기 저장 실패: %s", e)
    (out.parent / "status.json").write_text(json.dumps(status, ensure_ascii=False, indent=1), encoding="utf-8")
    log.info("완료 → %s (자동차뉴스 %d · 뉴스 %d · 리콜 %d · 공지 %d · 공구 %d · 증시 %s · 날씨 %s)", out, len(auto_news), len(news), len(recalls),
             len(notices), len(groupbuys), "O" if market else "X", "O" if weather else "X")
    return 0


if __name__ == "__main__":
    sys.exit(main())
