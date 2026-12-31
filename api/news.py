# -*- coding: utf-8 -*-
"""
Vercel 서버리스 함수 버전: /api/news

server.py 와 동일한 스크래핑/분류 로직을 Vercel의 Python 런타임
(BaseHTTPRequestHandler 기반) 형식에 맞게 옮긴 것입니다.
"""

import json
import re
import time
import threading
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler
from html import unescape
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone

MAX_ARTICLES = 8
MAX_AGE_HOURS = 48
PER_TAG_LIMIT = 2
CACHE_TTL = 300
REQUEST_TIMEOUT = 6   # 서버리스 함수 실행시간 제한 때문에 여유있게 짧게

# 위험 유형별 (한국어 태그 -> 키워드들). 기사 옆에 #홍수 같은 한국어 태그 표시용.
CRITICAL_CATEGORIES = {
    "지진":     ["earthquake", "지진", "magnitude"],
    "쓰나미":   ["tsunami", "쓰나미", "지진해일", "해일"],
    "태풍":     ["typhoon", "태풍", "hurricane", "허리케인", "cyclone"],
    "홍수":     ["flooding", "floods", "홍수", "침수"],
    "산불":     ["wildfire", "wildfires", "산불"],
    "화산":     ["volcano", "화산", "eruption"],
    "산사태":   ["landslide", "산사태", "mudslide"],
    "정전":     ["power outage", "blackout", "정전", "grid failure", "grid collapse"],
    "폭발":     ["explosion", "explosions", "폭발"],
    "붕괴":     ["building collapse", "bridge collapse", "붕괴", "derailment"],
    "인프라피해": ["pipeline rupture", "송유관", "data center outage", "데이터센터 화재"],
    "LNG터미널": ["lng terminal", "lng plant", "LNG 터미널", "액화천연가스 터미널"],
    "해저케이블": ["submarine cable", "subsea cable", "해저케이블", "해저 케이블"],
    "공습":     ["airstrike", "air strike", "drone strike", "drone attack",
                 "missile attack", "air raid", "공습", "missile strike",
                 "invasion", "침공"],
    "테러":     ["terror attack", "테러", "sabotage"],
    "쿠데타":   ["coup", "쿠데타"],
    "대피":     ["evacuation ordered", "evacuate", "대피령", "대피"],
    "비상사태": ["state of emergency", "비상사태"],
    "사상자":   ["death toll"],
    "원전사고": ["meltdown"],
}

WARNING_CATEGORIES = {
    "폭풍":     ["storm", "폭풍", "storm warning"],
    "폭우":     ["heavy rain", "폭우"],
    "폭염":     ["heatwave", "heat wave", "폭염"],
    "가뭄":     ["drought", "가뭄"],
    "홍수주의": ["flood warning", "홍수 주의"],
    "시위":     ["protest", "시위", "unrest", "riot", "폭동"],
    "파업":     ["strike", "파업"],
    "전쟁":     ["war", "전쟁"],
    "미사일":   ["missile", "미사일"],
    "제재":     ["sanction", "제재"],
    "긴장":     ["tension", "긴장", "military", "border clash"],
    "장애":     ["outage", "장애", "disruption", "차질"],
    "부족":     ["shortage", "부족"],
}

CRITICAL_KEYWORDS = [kw for kws in CRITICAL_CATEGORIES.values() for kw in kws]
WARNING_KEYWORDS = [kw for kws in WARNING_CATEGORIES.values() for kw in kws]
_KW_TAG = {}
for _tag, _kws in {**CRITICAL_CATEGORIES, **WARNING_CATEGORIES}.items():
    for _kw in _kws:
        _KW_TAG[_kw] = _tag
_KW_TAG["refinery"] = "정유시설"
_KW_TAG["infra_incident"] = "인프라피해"
_KW_TAG["spill_incident"] = "유출오염"

# 정유시설 특례: 사고 상황일 때만 + 아래 지역에서만 노출
REFINERY_REGIONS = {"South Korea", "Saudi Arabia", "Mexico",
                    "United States", "Canada"}
_REFINERY_RE = re.compile(r"\brefinery\b|\bsatorp\b|\bsasref\b|정유공장|정유시설", re.I)
_ACCIDENT_RE = re.compile(
    r"\b(fire|blaze|explosion|blast|exploded|leak|leaks|spill|outage|"
    r"evacuat\w*|killed|injured|injuries|damage\w*|destroyed|blackout)\b"
    r"|화재|폭발|누출|유출|사고|폭음", re.I)


def refinery_incident(text):
    return bool(_REFINERY_RE.search(text) and _ACCIDENT_RE.search(text))


def _compile(keywords):
    pats = []
    for kw in keywords:
        if re.search(r"[a-zA-Z]", kw) and not re.search(r"[가-힣]", kw):
            pats.append((kw, re.compile(r"\b" + re.escape(kw) + r"\b", re.I)))
        else:
            pats.append((kw, re.compile(re.escape(kw))))
    return pats


_CRIT_PATS = _compile(CRITICAL_KEYWORDS)
_WARN_PATS = _compile(WARNING_KEYWORDS)

# 인프라 영향 신호 — 경고(빨강)는 인프라 자산/운영 피해가 있을 때만 (한국 인명피해 예외)
INFRA_IMPACT_KEYWORDS = [
    "power plant", "power station", "발전소", "wind turbine", "wind farm",
    "풍력", "solar farm", "태양광", "substation", "변전소", "transformer",
    "변압기", "power line", "transmission line", "송전", "power grid",
    "grid", "전력망", "power outage", "blackout", "정전", "단전",
    "pipeline", "송유관", "가스관", "petroline", "refinery", "정유공장", "정유시설",
    "lng terminal", "oil terminal", "gas terminal",
    "pumping station", "pumping stations", "pump station", "pump stations",
    "oil station", "oil stations", "펌핑스테이션", "가압장",
    "desalination", "담수화", "combined cycle", "복합화력", "복합발전", "gas-fired",
    "oil facility", "oil field", "gas facility", "oil installation",
    "satorp", "sasref",
    "port", "항만", "항구", "airport", "공항", "railway", "railroad",
    "철도", "highway", "고속도로", "bridge", "교량", "tunnel", "터널",
    "data center", "데이터센터", "submarine cable", "subsea cable",
    "해저케이블", "telecom", "통신망", "network outage",
    "dam", "댐", "reservoir", "저수지", "water treatment", "정수장",
    "factory", "공장", "plant closure", "가동중단", "가동 중단",
    "infrastructure", "인프라", "critical infrastructure",
    "damaged", "damage to", "destroyed", "파손", "손상",
    "shutdown", "shut down", "supply disruption", "공급 중단",
    "operations suspended", "운영 중단", "service disruption", "outage",
]
_INFRA_PATS = _compile(INFRA_IMPACT_KEYWORDS)


def has_infra_impact(text):
    for _kw, pat in _INFRA_PATS:
        if pat.search(text):
            return True
    return False


CASUALTY_KEYWORDS = [
    "death toll", "kill", "kills", "killed", "killing", "dead", "deaths",
    "die", "dies", "died", "fatal", "fatalities", "casualty", "casualties",
    "injure", "injures", "injured", "injury", "injuries",
    "missing", "trapped", "buries", "buried",
    "사망", "숨져", "숨진", "숨졌", "부상", "실종", "매몰", "인명피해", "희생", "사상자",
]
_CASUALTY_PATS = _compile(CASUALTY_KEYWORDS)


_CAS_EN = (r"killed|kills|killing|dead|deaths|death toll|die|dies|died|fatal|"
           r"fatalities|casualty|casualties|injure|injures|injured|injuring|"
           r"injury|injuries|wounded|missing|trapped|buries|buried")
_CAS_KO = r"사망|숨져|숨진|숨졌|부상|실종|매몰|인명피해|희생|사상자"
_CASUALTY_RE = re.compile(
    rf"(?<!no )(?<!without )(?<!zero )\b(?:{_CAS_EN})\b|{_CAS_KO}", re.I)


def has_casualty(text):
    return bool(_CASUALTY_RE.search(text))


_MAG_RE = re.compile(r"\bmagnitude\b|규모|\brichter\b", re.I)

# 규모 숫자 추출 — 뉴스 지진은 규모 6.0 이상일 때만 경고로 유지(그 미만은 강등)
_QMAG_RE = re.compile(
    r"(?:magnitude|규모|richter)\s*[-]?\s*([0-9]{1,2}(?:\.[0-9])?)"
    r"|\b([0-9]{1,2}(?:\.[0-9])?)\s*[-]?\s*magnitude\b"
    r"|\bM[w]?\s?([0-9]{1,2}(?:\.[0-9])?)\b", re.I)

MIN_NEWS_QUAKE_MAG = 6.0


def quake_magnitude(text):
    """헤드라인에서 지진 규모 숫자를 뽑아 최댓값 반환(없으면 None)."""
    best = None
    for m in _QMAG_RE.finditer(text):
        g = m.group(1) or m.group(2) or m.group(3)
        if not g:
            continue
        try:
            v = float(g)
        except ValueError:
            continue
        if best is None or v > best:
            best = v
    return best

_INCIDENT_RE = re.compile(
    r"\b(fire|blaze|explosion|blast|exploded|leak|leaks|spill|rupture|outage|"
    r"shutdown|shut down|halt|halts|halted|damage\w*|destroyed|attack|attacked|"
    r"drone\w*|struck|missile\w*|rocket\w*|shelling|shelled|bombard\w*|"
    r"sabotage|evacuat\w*|disrupt\w*|suspend\w*|offline|blackout)\b"
    r"|화재|폭발|누출|유출|사고|파손|손상|가동중단|가동 중단|공격|폭음|피격|타격|포격", re.I)


_STORM_RE = re.compile(
    r"\b(?:typhoon|hurricane|cyclone|tropical storm|tropical depression|storm)"
    r"\s+([A-Z][a-z]+)", re.I)


def event_key(a):
    m = _STORM_RE.search(a.get("title", ""))
    if m:
        return "storm:" + m.group(1).lower()
    return a.get("tag") or None


# 과거 사건 / 회고 / 창작물 맥락 신호 -> 위험 키워드가 있어도 경고 강등
HISTORICAL_KEYWORDS = [
    "anniversary", "주년", "기념", "추모", "추도", "memorial", "commemorat",
    "remembrance", "회고", "회상", "on this day", "years ago", "decades ago",
    "veteran", "veterans", "참전", "documentary", "다큐멘터리", "다큐",
    "archive", "archival", "history of", "armistice", "정전협정", "종전",
    "film", "movie", "영화", "drama", "드라마", "novel", "소설",
    "webtoon", "웹툰", "trailer", "예고편", "box office", "박스오피스",
    "actor", "actress", "배우", "album", "앨범",
    # 회고/설명 기사체 (과거 사건을 되짚음)
    "years after", "year after", "decade after", "decades after",
    "looking back", "in retrospect", "revisit", "revisiting",
    "lessons from", "throwback", "flashback", "retrospective",
    "년 전", "년 후", "되돌아", "돌아본",
]
_HIST_PATS = _compile(HISTORICAL_KEYWORDS)
# 19xx 또는 20xx 연도. 단, "현재보다 2년 이상 과거"의 연도만 과거사건 신호로 본다
# (올해·작년·미래 연도·목표연도는 제외).
_YEAR_RE = re.compile(r"\b(19\d{2}|20\d{2})\b")
# 비교 표현("since 2015", "worst ... since 2011")의 연도는 현재 사건의 기준점이라 제외
_SINCE_YEAR_RE = re.compile(
    r"\b(?:since|from)\s+(?:\w+\s+){0,3}?(19\d{2}|20\d{2})\b", re.I)


def _has_historical_year(text):
    cur = datetime.now(timezone.utc).year
    # "since/from 2011" 같은 비교 기준 연도는 과거사건 신호에서 제외
    compare = set(_SINCE_YEAR_RE.findall(text))
    for m in _YEAR_RE.finditer(text):
        if m.group(1) in compare:
            continue
        if int(m.group(1)) <= cur - 2:
            return True
    return False


def looks_historical(text):
    if _has_historical_year(text):
        return True
    for _kw, pat in _HIST_PATS:
        if pat.search(text):
            return True
    return False


# 스포츠 / 연예 / 가십 맥락 -> 비유적 위험 키워드를 실제 재난으로 오인하지 않게 강등
NOISE_KEYWORDS = [
    "football", "soccer", "축구", "basketball", "농구", "baseball", "야구",
    "world cup", "월드컵", "olympic", "올림픽", "league", "리그",
    "fans", "striker", "midfielder", "goalkeeper", "transfer window",
    "river plate", "boca juniors", "real madrid", "manchester united",
    "derby", "playoff", "플레이오프", "nba", "nfl", "mlb",
    "trophy", "tournament", "championship", "선수권", "coach",
    "rising star", "the story of", "idol", "아이돌", "celebrity",
    "가수", "rapper", "influencer",
    # 야구 등 스포츠 동음이의어 방지 (baseball 'strike' 오탐)
    "strikeout", "strike three", "삼진", "투수", "홈런", "home run",
    "no-hitter", "grand slam", "이닝",
    # 비즈니스/마케팅 경쟁 비유 ("war"를 시장 경쟁·유행에 비유)
    "price war", "trade war", "tariff war", "burger war", "streaming war",
    "bidding war", "turf war", "culture war", "war of words", "fare war",
    "console war", "format war", "talent war", "chip war", "brand war",
    "price battle", "burger", "noodles", "market share", "startup",
    "ipo", "e-commerce", "quarterly earnings",
    # 외교 분쟁 (물리적 위협 아님) — 영유권 항의/외교적 항의
    "lodge a protest", "lodges a protest", "lodged a protest",
    "diplomatic protest", "formal protest", "protest note",
    "territorial dispute", "disputed island", "독도", "dokdo",
    "takeshima", "senkaku",
    # 구호 / 모금 / 자선 (실제 재난은 다른 곳/과거)
    "appeal for", "relief effort", "relief fund", "relief appeal",
    "aid appeal", "fundraiser", "fundraising", "charity", "donation",
    "성금", "모금", "구호",
    # 해외 원조/구호 (재난은 다른 나라, 이 나라는 돕는 쪽)
    "humanitarian", "humanitarian aid", "sends aid", "sending aid",
    "aid convoy", "relief team", "rescue team to", "인도적", "구호물자", "긴급 지원",
    # 스포츠 대회 (축구 등)
    "cup", "matchday", "goalless", "final eight", "quarter-final", "semi-final",
    # 게임 / 소프트웨어 (예: "US-China war" 가 게임 mod 이야기)
    "video game", "videogame", "게임", "gaming", "gameplay", "game mod",
    "modding", "esports", "e-sports", "playstation", "xbox", "nintendo",
    "company of heroes",
    # 정책 / 입법 / 규제 (실제 사건이 아니라 제도·법안 뉴스)
    "regulation", "regulations", "legislation", "lawmakers", "ordinance",
    "rules", "building code", "zoning", "법안", "규제", "조례", "입법",
    # 해외 대사관/영사관 여행경보 (재난은 주재국, 예: "U.S. Embassy in Peru")
    "embassy", "consulate", "consular", "travel advisory", "travel alert",
    "대사관", "영사관",
    # 사이버/보안 작전·차단 발표 (인프라 '피격'이 아니라 위협 차단·경고)
    "cyber operation", "cyber campaign", "cyberattack", "cyberespionage",
    "cyber espionage", "cybersecurity", "hackers", "hacking", "malware",
    "ransomware", "phishing", "foils", "thwarts", "foiled", "thwarted",
    # 데이터/정보 유출 (사이버·개인정보 — 물리적 인프라 피해 아님)
    #  예) "Singapore Changi Airport data leak affected 1.7 million passengers"
    "data leak", "data leaks", "data breach", "data breaches",
    "leaked data", "personal data", "customer data", "user data",
    "passenger data", "records exposed", "records leaked", "info leak",
    "information leak", "데이터 유출", "정보 유출", "개인정보",
    # 기업·규제성 영업 중단/철수 (시장 압박·규제로 사업 종료 — 인프라 피해 아님)
    #  예) "Telecom company agrees to halt US operations under pressure"
    "agrees to halt", "agreed to halt", "agrees to shut", "agreed to shut",
    "agrees to cease", "agreed to cease", "agrees to suspend", "agreed to suspend",
    "operations under pressure", "wind down", "winding down",
    "divest", "divestiture", "divestment", "exit the market", "market exit",
    "regulatory pressure",
    # 정치적 비유·비교·논평 (실제 사건이 아니라 수사적 비교/논평)
    #  예) "Trump downplays Iran war with Vietnam death toll comparison"
    "downplays", "downplay", "likens", "likened", "analogy",
    "death toll comparison", "casualty comparison", "war comparison",
    # 도박 / 카지노 / iGaming 업계 (전력 'blackout' 아님 — 베팅/규제 맥락)
    #  예) "Can Austria's offshore casinos win back players after the blackout?"
    "casino", "casinos", "igaming", "i-gaming", "gambling", "gambler",
    "gamblers", "betting", "bettor", "bettors", "sportsbook", "poker",
    "roulette", "slot machine", "jackpot", "lottery", "bookmaker",
    "wager", "wagering", "카지노", "도박", "베팅",
    # 연대·애도 표명 (사건은 '다른 나라'에서 발생, 이 나라는 위로하는 쪽)
    #  예) "Egypt expresses solidarity with Serbia over factory explosion"
    "solidarity with", "expresses solidarity", "in solidarity with",
    "offers condolences", "sends condolences", "extends condolences",
    "condolences to", "condolences over", "expresses condolences",
    "expresses sympathy", "sympathy with", "애도 표", "위로 전", "연대 표",
]
_NOISE_PATS = _compile(NOISE_KEYWORDS)

# 출처(언론사) 기반 노이즈 — 게임·스포츠·연예·도박 전문 매체는 통째로 강등
_NOISE_SOURCE_RE = re.compile(
    r"\.games\b|\bign\b|polygon|kotaku|pc\s*gamer|gamesradar|eurogamer|"
    r"gamespot|rock paper shotgun|gamerant|dexerto|dot esports|"
    r"goal\.com|\bespn\b|sky\s*sports|football|soccer|"
    r"igaming|casino|gambling|sbcnews|pokernews|"
    r"billboard|pitchfork|variety|hollywood", re.I)


def is_noise_source(source):
    return bool(source and _NOISE_SOURCE_RE.search(source))


def looks_noise(text):
    for _kw, pat in _NOISE_PATS:
        if pat.search(text):
            return True
    return False


# 기상 '기록/마일스톤' 뉴스 (온도 기록이 주제). 기록적 폭우/홍수는 안 건드림.
_WEATHER_RECORD_RE = re.compile(
    r"\bhottest\b.{0,25}\b(ever|on record|in history)\b"
    r"|\bwarmest\b.{0,25}\b(ever|on record|in history)\b"
    r"|\brecord[- ]high temperature"
    r"|\bhighest temperature\b.{0,20}\b(ever|recorded|on record)\b"
    r"|가장\s*더운|역대\s*최고\s*기온|최고\s*기온\s*경신",
    re.I)


def looks_weather_record(text):
    return bool(_WEATHER_RECORD_RE.search(text))


# "under fire"(비유: 공격·비난받는 중)가 실제 kinetic 신호(드론·미사일·포격·폭발·
#  사상자 등) 없이 쓰이면 기사체 비유로 보고 강등. 실제 피격엔 kinetic 단어가 동반됨.
#  예) "Rebuilding Under Fire: How AI Is Shaping Ukraine's Future Infrastructure"
_UNDERFIRE_RE = re.compile(r"\bunder\s+fire\b", re.I)
_KINETIC_RE = re.compile(
    r"\b(?:drones?|missiles?|rockets?|shell(?:ing|ed)?|bomb\w*|air\s*strikes?|"
    r"artillery|blaze|explosion|exploded|struck|killed|dead|wounded|injured|"
    r"destroyed|casualt\w*|피격|포격|폭발|사상|사망)\b", re.I)


def looks_figurative_fire(text):
    return bool(_UNDERFIRE_RE.search(text) and not _KINETIC_RE.search(text))


# "pipeline"이 물리 배관이 아니라 비유(인재/영입/신약/영업 파이프라인 등)로 쓰인 경우 강등.
#  예) "Proposed NCAA rule change poised to disrupt Canadian hockey talent pipeline"
#  단, 실제 송유관/가스관 맥락(oil·gas·crude 등)이나 kinetic 신호가 있으면 강등하지 않음.
_FIG_PIPELINE_RE = re.compile(
    r"\b(?:talent|recruit\w*|hiring|sales|deal|deals|revenue|product|project|"
    r"develop\w*|data|content|candidate|prospect|immigration|migration|drug|"
    r"vaccine|clinical|innovation|startup|funding|investment|job|jobs|career|"
    r"academic|education\w*|student|draft|customer|user|growth|marketing|"
    r"supply[- ]chain|인재|영입|채용|신약)\s+pipeline\b", re.I)
_PHYS_PIPELINE_RE = re.compile(
    r"\b(?:oil|gas|crude|fuel|petroleum|petro|lng|water|pump\w*|energy|"
    r"refinery|pipe\s*burst|송유관|가스관|원유|천연가스)\b", re.I)


def looks_figurative_pipeline(text):
    return bool(_FIG_PIPELINE_RE.search(text)
                and not _PHYS_PIPELINE_RE.search(text)
                and not _KINETIC_RE.search(text))


# 축제·행사(불꽃축제·빛축제·불꽃놀이 등)의 'fire/light'는 사고가 아님 → 강등.
#  예) "Busan's Jangnim Port Hosts Christmas Eve Light and Fire Festival"
#  단, 실제 피해 신호(폭발·사상·대피·전소·붕괴 등)가 있으면 강등하지 않음.
_FESTIVE_RE = re.compile(
    r"\b(?:fire\s+festival|light\s+festival|lantern\s+festival|"
    r"fireworks?(?:\s+(?:display|show|festival))?|light\s+show|"
    r"festival|carnival|parade|celebration\w*|ceremony|gala|fiesta|"
    r"불꽃\s*축제|빛\s*축제|등\s*축제|불꽃놀이|축제|행사|기념식|카니발|퍼레이드)\b",
    re.I)
_FESTIVE_HARM_RE = re.compile(
    r"\b(?:explosion|exploded|blast|killed|dead|death|wounded|injured|injur\w*|"
    r"casualt\w*|evacuat\w*|destroyed|gutted|burns?\s+down|burned\s+down|"
    r"trapped|collaps\w*|stampede|hospitaliz\w*|"
    r"폭발|사망|사상|부상|대피|전소|붕괴|압사)\b", re.I)


def looks_festive_fire(text):
    return bool(_FESTIVE_RE.search(text) and not _FESTIVE_HARM_RE.search(text))


# 법원·규제당국의 '가동중단/폐쇄 명령'은 물리 사고가 아니라 법적·행정 조치 → 강등.
#  예) "Chilean court orders extension of shutdown at Anglo American's copper mine"
#  단, 실제 피해 신호(폭발·화재·유출·사상 등)가 함께 있으면 강등하지 않음.
_LEGAL_ACTOR_RE = re.compile(
    r"\b(?:court|courts|judge|judges|tribunal|supreme\s+court|regulator\w*|"
    r"watchdog|prosecutor\w*|injunction|lawsuit|sues?|sued|ruling|verdict|"
    r"법원|판결|대법원|재판|가처분|소송|규제당국)\b", re.I)
_LEGAL_SHUTDOWN_RE = re.compile(
    r"\b(?:shutdown|shut\s+down|suspension|suspend\w*|halt\w*|closure|"
    r"close\w*|ban|banned|가동\s*중단|폐쇄|운영\s*중단)\b", re.I)
_SHUTDOWN_HARM_RE = re.compile(
    r"\b(?:explos\w*|exploded|blast|fire|blaze|leak\w*|spill\w*|rupture\w*|"
    r"killed|dead|death|wounded|injur\w*|casualt\w*|collaps\w*|"
    r"폭발|화재|누출|유출|파열|사망|사상|부상|붕괴)\b", re.I)


def looks_legal_shutdown(text):
    return bool(_LEGAL_ACTOR_RE.search(text) and _LEGAL_SHUTDOWN_RE.search(text)
                and not _SHUTDOWN_HARM_RE.search(text))


# 유해물질 유출(환경오염 사고)은 경고로 승격한다. (단순 'spill' 비유가 아니라 특정 유형)
#  예) "copper mining metal spill in the Mapocho River", "Chile Mine Spill"
_SPILL_RE = re.compile(
    r"\b(?:oil|crude|fuel|diesel|petroleum|chemical|toxic|hazardous|metal|"
    r"heavy[- ]metal|mine|mining|tailings|cyanide|mercury|arsenic|acid|"
    r"sewage|wastewater|radioactive)\s+spills?\b"
    r"|기름\s*유출|원유\s*유출|중금속\s*유출|화학물질\s*유출|유독물질\s*유출|"
    r"광미\s*유출|오염물질\s*유출", re.I)


def looks_hazard_spill(text):
    return bool(_SPILL_RE.search(text))


def should_demote(text):
    return (looks_historical(text) or looks_noise(text)
            or looks_weather_record(text) or looks_figurative_fire(text)
            or looks_figurative_pipeline(text) or looks_festive_fire(text)
            or looks_legal_shutdown(text))


# 지명 필터: 언론사명(예: Yahoo News Singapore)만으로 걸린 엉뚱한 지역 기사 제외.
# 헤드라인 본문에 그 나라/도시가 실제 언급된 기사만 남긴다.
LOCATION_ALIASES = {
    "South Korea": ["south korea", "korea", "korean", "seoul", "한국", "대한민국", "서울"],
    "Japan": ["japan", "japanese", "tokyo", "osaka", "일본", "도쿄"],
    "China": ["china", "chinese", "beijing", "shanghai", "중국", "베이징", "상하이"],
    "Taiwan": ["taiwan", "taiwanese", "taipei", "대만", "타이완", "타이베이"],
    "Hong Kong": ["hong kong", "hongkong", "홍콩"],
    "Singapore": ["singapore", "singaporean", "싱가포르"],
    "India": ["india", "indian", "delhi", "mumbai", "인도"],
    "Indonesia": ["indonesia", "indonesian", "jakarta", "인도네시아", "자카르타"],
    "Vietnam": ["vietnam", "vietnamese", "hanoi", "베트남", "하노이"],
    "Thailand": ["thailand", "thai", "bangkok", "태국", "방콕"],
    "Philippines": ["philippines", "philippine", "filipino", "manila", "필리핀", "마닐라"],
    "Malaysia": ["malaysia", "malaysian", "kuala lumpur", "말레이시아"],
    "Australia": ["australia", "australian", "sydney", "melbourne", "canberra", "호주"],
    "United States": ["united states", "u.s.", "u.s.a", "america", "american",
                       "washington", "new york", "california", "texas", "florida", "미국"],
    "Canada": ["canada", "canadian", "ottawa", "toronto", "vancouver", "캐나다"],
    "Mexico": ["mexico", "mexican", "멕시코"],
    "Brazil": ["brazil", "brazilian", "brasilia", "sao paulo", "브라질"],
    "Chile": ["chile", "chilean", "santiago", "칠레"],
    "Argentina": ["argentina", "argentine", "buenos aires", "아르헨티나"],
    "United Kingdom": ["united kingdom", "u.k.", "britain", "british", "england",
                        "london", "scotland", "wales", "영국", "런던"],
    "Germany": ["germany", "german", "berlin", "munich", "독일", "베를린"],
    "France": ["france", "french", "paris", "프랑스", "파리"],
    "Netherlands": ["netherlands", "dutch", "amsterdam", "네덜란드"],
    "Spain": ["spain", "spanish", "madrid", "barcelona", "스페인", "마드리드"],
    "Italy": ["italy", "italian", "rome", "milan", "이탈리아", "로마"],
    "Ireland": ["ireland", "irish", "dublin", "아일랜드"],
    "Poland": ["poland", "polish", "warsaw", "폴란드"],
    "Sweden": ["sweden", "swedish", "stockholm", "스웨덴"],
    "Turkey": ["turkey", "turkish", "türkiye", "istanbul", "ankara", "튀르키예", "터키"],
    "Saudi Arabia": ["saudi", "riyadh", "jeddah", "사우디"],
    "United Arab Emirates": ["united arab emirates", "uae", "dubai", "abu dhabi",
                             "아랍에미리트", "두바이"],
    "Israel": ["israel", "israeli", "tel aviv", "jerusalem", "이스라엘"],
    "Egypt": ["egypt", "egyptian", "cairo", "이집트", "카이로"],
    "South Africa": ["south africa", "south african", "johannesburg", "cape town",
                     "남아프리카", "남아공"],
    "Nigeria": ["nigeria", "nigerian", "lagos", "abuja", "나이지리아"],
    "Russia": ["russia", "russian", "moscow", "러시아", "모스크바"],
    "Ukraine": ["ukraine", "ukrainian", "kyiv", "kiev", "우크라이나", "키이우", "키예프"],
    "Belgium": ["belgium", "belgian", "brussels", "벨기에", "브뤼셀"],
    "Portugal": ["portugal", "portuguese", "lisbon", "porto", "포르투갈", "리스본"],
    "Finland": ["finland", "finnish", "helsinki", "핀란드", "헬싱키"],
    "Luxembourg": ["luxembourg", "룩셈부르크"],
    "Norway": ["norway", "norwegian", "oslo", "노르웨이", "오슬로"],
    "Austria": ["austria", "austrian", "vienna", "오스트리아", "비엔나"],
    "Colombia": ["colombia", "colombian", "bogota", "bogotá", "medellin", "콜롬비아", "보고타"],
}


def _loc_pattern(alias):
    if re.search(r"[가-힣]", alias):
        return re.compile(re.escape(alias))
    esc = re.escape(alias)
    lead = r"\b" if alias[0].isalnum() else ""
    trail = r"\b" if alias[-1].isalnum() else ""
    return re.compile(lead + esc + trail, re.I)


_LOC_PATS = {c: [_loc_pattern(a) for a in aliases]
             for c, aliases in LOCATION_ALIASES.items()}


def strip_source(title, source):
    if source and title.endswith(source):
        return title[:-len(source)].rstrip().rstrip("-–—·|").rstrip()
    return title


def mentions_country(text, country):
    pats = _LOC_PATS.get(country)
    if pats and any(p.search(text) for p in pats):
        return True
    for _lab, cpats in _CITY_PATS.get(country, []):   # 주요 도시/자산 지명도 인정
        if any(p.search(text) for p in cpats):
            return True
    if not pats:
        return country.lower() in text.lower()
    return False


# 국가별 주요 도시/지역 — 기사에서 감지해 '어느 지역인지'(📍) 표시
COUNTRY_CITIES = {
    "South Korea": [("서울",["seoul","서울"]),("부산",["busan","부산"]),("인천",["incheon","인천"]),
        ("울산",["ulsan","울산"]),("대전",["daejeon","대전"]),("대구",["daegu","대구"]),
        ("광주",["gwangju","광주"]),("여수",["yeosu","여수"]),("포항",["pohang","포항"]),
        ("창원",["changwon","창원"]),("당진",["dangjin","당진"]),("광양",["gwangyang","광양"]),
        ("평택",["pyeongtaek","평택"]),("거제",["geoje","거제"]),("제주",["jeju","제주"]),("경기",["gyeonggi","경기"])],
    "Japan": [("도쿄",["tokyo","도쿄"]),("오사카",["osaka","오사카"]),("요코하마",["yokohama"]),
        ("나고야",["nagoya"]),("후쿠오카",["fukuoka"]),("삿포로",["sapporo"]),("센다이",["sendai"]),
        ("오키나와",["okinawa","오키나와"]),("고베",["kobe"]),("교토",["kyoto"]),("히로시마",["hiroshima"]),
        ("후쿠시마",["fukushima","후쿠시마"]),("가와사키",["kawasaki"]),("지바",["chiba"])],
    "China": [("베이징",["beijing","베이징"]),("상하이",["shanghai","상하이"]),("광저우",["guangzhou"]),
        ("선전",["shenzhen"]),("톈진",["tianjin"]),("청두",["chengdu"]),("우한",["wuhan"]),
        ("충칭",["chongqing"]),("시안",["xi'an","xian"]),("항저우",["hangzhou"]),("난징",["nanjing"]),
        ("다롄",["dalian"]),("칭다오",["qingdao"]),("쓰촨",["sichuan"]),("광둥",["guangdong"])],
    "Saudi Arabia": [("SATORP",["satorp"]),("SASREF",["sasref"]),
        ("리야드",["riyadh","리야드"]),("제다",["jeddah","제다"]),("담맘",["dammam","담맘"]),
        ("메카",["mecca"]),("얀부",["yanbu","얀부"]),("주바일",["jubail","주바일"]),
        ("아브카이크",["abqaiq","아브카이크"]),("라스타누라",["ras tanura","라스타누라"]),
        ("메디나",["medina"]),("타이프",["taif"]),("코바르",["khobar"]),("카티프",["qatif"]),
        ("라빅",["rabigh","rabec","라빅"]),("라스알카이르",["ras al-khair","ras al khair","ras al-ju'aymah"]),
        ("샤이바",["shaybah"]),("가와르",["ghawar"]),("쿠라이스",["khurais"]),
        ("사파니야",["safaniya"]),("동서송유관",["petroline","east-west pipeline","east–west pipeline"])],
    "United States": [("뉴욕",["new york"]),("로스앤젤레스",["los angeles"]),("휴스턴",["houston"]),
        ("시카고",["chicago"]),("워싱턴",["washington"]),("샌프란시스코",["san francisco"]),
        ("텍사스",["texas"]),("캘리포니아",["california"]),("플로리다",["florida"]),("루이지애나",["louisiana"]),
        ("뉴올리언스",["new orleans"]),("시애틀",["seattle"]),("보스턴",["boston"]),("애틀랜타",["atlanta"]),
        ("마이애미",["miami"]),("댈러스",["dallas"]),("필라델피아",["philadelphia"]),("오하이오",["ohio"]),
        ("조지아",["georgia"]),("애리조나",["arizona"]),("네바다",["nevada"]),("오리건",["oregon"]),
        ("콜로라도",["colorado"]),("알래스카",["alaska"]),("하와이",["hawaii"]),("뉴저지",["new jersey"])],
    "Canada": [("토론토",["toronto"]),("밴쿠버",["vancouver"]),("몬트리올",["montreal"]),
        ("캘거리",["calgary"]),("오타와",["ottawa"]),("앨버타",["alberta"]),("브리티시컬럼비아",["british columbia"]),
        ("에드먼턴",["edmonton"]),("퀘벡",["quebec"]),("온타리오",["ontario"]),("매니토바",["manitoba"])],
    "Mexico": [("멕시코시티",["mexico city"]),("과달라하라",["guadalajara"]),("몬테레이",["monterrey"]),
        ("티후아나",["tijuana"]),("베라크루스",["veracruz"]),("칸쿤",["cancun"]),("푸에블라",["puebla"]),("후아레스",["juarez"])],
    "Germany": [("베를린",["berlin"]),("뮌헨",["munich"]),("함부르크",["hamburg"]),("프랑크푸르트",["frankfurt"]),
        ("쾰른",["cologne"]),("슈투트가르트",["stuttgart"]),("뒤셀도르프",["dusseldorf"]),("라이프치히",["leipzig"])],
    "France": [("파리",["paris"]),("마르세유",["marseille"]),("리옹",["lyon"]),("툴루즈",["toulouse"]),
        ("보르도",["bordeaux"]),("릴",["lille"]),("스트라스부르",["strasbourg"])],
    "India": [("델리",["delhi"]),("뭄바이",["mumbai"]),("첸나이",["chennai"]),("콜카타",["kolkata"]),
        ("벵갈루루",["bengaluru","bangalore"]),("하이데라바드",["hyderabad"]),("아마다바드",["ahmedabad"]),
        ("푸네",["pune"]),("케랄라",["kerala"])],
    "Indonesia": [("자카르타",["jakarta"]),("수라바야",["surabaya"]),("발리",["bali"]),("수마트라",["sumatra"]),
        ("술라웨시",["sulawesi"]),("반둥",["bandung"]),("메단",["medan"]),("자바",["java"]),("보르네오",["borneo"])],
    "Australia": [("시드니",["sydney"]),("멜버른",["melbourne"]),("브리즈번",["brisbane"]),("퍼스",["perth"]),
        ("캔버라",["canberra"]),("애들레이드",["adelaide"]),("퀸즐랜드",["queensland"]),("뉴사우스웨일스",["new south wales"])],
    "United Kingdom": [("런던",["london"]),("맨체스터",["manchester"]),("버밍엄",["birmingham"]),("스코틀랜드",["scotland"]),
        ("리버풀",["liverpool"]),("글래스고",["glasgow"]),("리즈",["leeds"]),("웨일스",["wales"])],
    "Brazil": [("상파울루",["sao paulo"]),("리우데자네이루",["rio de janeiro"]),("브라질리아",["brasilia"]),
        ("살바도르",["salvador"]),("벨루오리존치",["belo horizonte"])],
    "Vietnam": [("하노이",["hanoi"]),("호치민",["ho chi minh"]),("다낭",["da nang"]),("하이퐁",["hai phong"])],
    "Thailand": [("방콕",["bangkok"]),("푸껫",["phuket"]),("치앙마이",["chiang mai"])],
    "Philippines": [("마닐라",["manila"]),("세부",["cebu"]),("다바오",["davao"])],
    "Malaysia": [("쿠알라룸푸르",["kuala lumpur"]),("페낭",["penang"]),("조호르",["johor"])],
    "Taiwan": [("타이베이",["taipei"]),("가오슝",["kaohsiung"]),("타이중",["taichung"])],
    "Hong Kong": [("카오룽",["kowloon"])],
    "Chile": [("산티아고",["santiago"]),("발파라이소",["valparaiso"])],
    "Argentina": [("부에노스아이레스",["buenos aires"]),("코르도바",["cordoba"])],
    "Netherlands": [("암스테르담",["amsterdam"]),("로테르담",["rotterdam"]),("헤이그",["the hague"])],
    "Spain": [("마드리드",["madrid"]),("바르셀로나",["barcelona"]),("발렌시아",["valencia"]),("세비야",["seville"])],
    "Italy": [("로마",["rome"]),("밀라노",["milan"]),("나폴리",["naples"]),("토리노",["turin"]),
        ("베네치아",["venice"]),("시칠리아",["sicily"])],
    "Ireland": [("더블린",["dublin"])],
    "Poland": [("바르샤바",["warsaw"]),("크라쿠프",["krakow"])],
    "Sweden": [("스톡홀름",["stockholm"]),("예테보리",["gothenburg"])],
    "Turkey": [("이스탄불",["istanbul"]),("앙카라",["ankara"]),("이즈미르",["izmir"])],
    "United Arab Emirates": [("두바이",["dubai"]),("아부다비",["abu dhabi"]),("샤르자",["sharjah"])],
    "Israel": [("텔아비브",["tel aviv"]),("예루살렘",["jerusalem"]),("하이파",["haifa"])],
    "Egypt": [("카이로",["cairo"]),("알렉산드리아",["alexandria"]),("수에즈",["suez"])],
    "South Africa": [("요하네스버그",["johannesburg"]),("케이프타운",["cape town"]),("더반",["durban"]),("프리토리아",["pretoria"])],
    "Nigeria": [("라고스",["lagos"]),("아부자",["abuja"]),("카노",["kano"]),("포트하커트",["port harcourt"])],
    "Russia": [("모스크바",["moscow"]),("상트페테르부르크",["st petersburg","saint petersburg"]),("노보시비르스크",["novosibirsk"])],
    "Ukraine": [("키이우",["kyiv","kiev"]),("하르키우",["kharkiv"]),("오데사",["odesa","odessa"]),("마리우폴",["mariupol"])],
    "Belgium": [("브뤼셀",["brussels"]),("앤트워프",["antwerp"]),("겐트",["ghent"]),("리에주",["liege"])],
    "Portugal": [("리스본",["lisbon"]),("포르투",["porto"]),("브라가",["braga"])],
    "Finland": [("헬싱키",["helsinki"]),("탐페레",["tampere"]),("투르쿠",["turku"]),("에스포",["espoo"])],
    "Luxembourg": [("룩셈부르크",["luxembourg"])],
    "Norway": [("오슬로",["oslo"]),("베르겐",["bergen"]),("스타방에르",["stavanger"]),("트론헤임",["trondheim"])],
    "Austria": [("비엔나",["vienna"]),("잘츠부르크",["salzburg"]),("그라츠",["graz"]),("린츠",["linz"])],
    "Colombia": [("보고타",["bogota","bogotá"]),("메데인",["medellin"]),("칼리",["cali"]),("바랑키야",["barranquilla"]),("카르타헤나",["cartagena"])],
}
_CITY_PATS = {c: [(lab, [_loc_pattern(a) for a in al]) for lab, al in cities]
              for c, cities in COUNTRY_CITIES.items()}


def detect_city(text, country):
    for lab, pats in _CITY_PATS.get(country, []):
        if any(p.search(text) for p in pats):
            return lab
    return None


COUNTRY_LOCALE = {
    "South Korea": ("ko", "KR", "KR:ko"),
    "Japan":       ("ja", "JP", "JP:ja"),
    "Germany":     ("de", "DE", "DE:de"),
    "France":      ("fr", "FR", "FR:fr"),
    "Taiwan":      ("zh-TW", "TW", "TW:zh-Hant"),
    "Brazil":      ("pt-BR", "BR", "BR:pt-419"),
    "Mexico":      ("es-419", "MX", "MX:es-419"),
    "Spain":       ("es", "ES", "ES:es"),
    "Italy":       ("it", "IT", "IT:it"),
    "India":       ("en-IN", "IN", "IN:en"),
}
DEFAULT_LOCALE = ("en-US", "US", "US:en")

# fire/leak 은 넓게 수집하되(구글뉴스 구-매칭이 불안정해 실제 사고를 놓치므로),
#  명백한 비유(ceasefire·gunfire·data leak·"fired(해고)" 등)는 아래 _FIRELEAK_METAPHOR_RE
#  로 수집 단계에서 걸러낸다 -> "맥락을 봐서 가져오기"를 우리 코드로 통제.
QUERY_TERMS = (
    'earthquake OR flood OR typhoon OR hurricane OR wildfire OR "power outage" '
    'OR blackout OR explosion OR fire OR leak OR spill '
    'OR pipeline OR refinery OR accident OR collision OR derailment '
    'OR war OR missile OR "data center" '
    'OR infrastructure OR strike OR protest OR "state of emergency"'
)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

# 같은 서버리스 인스턴스가 재사용(warm)되는 동안만 유효한 캐시
_cache = {}
_cache_lock = threading.Lock()


def _clean(text):
    if not text:
        return ""
    text = re.sub(r"<[^>]+>", " ", text)
    text = unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def parse_age_hours(pub_str):
    if not pub_str:
        return None
    try:
        dt = parsedate_to_datetime(pub_str)
        if dt is None:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = datetime.now(timezone.utc) - dt
        return delta.total_seconds() / 3600.0
    except (TypeError, ValueError):
        return None


def classify(text):
    # 위험 키워드가 걸려도 과거/창작물/스포츠/연예 맥락이면 normal 로 강등
    for kw, pat in _CRIT_PATS:
        if pat.search(text):
            return ("normal", None) if should_demote(text) else ("critical", kw)
    for kw, pat in _WARN_PATS:
        if pat.search(text):
            return ("normal", None) if should_demote(text) else ("warning", kw)
    return "normal", None


# 따옴표 안의 위험 단어는 비유/인용이므로 심각도 판정에서 제외
_QUOTE_RE = re.compile(r"[\"'‘’“”「」『』]"
                       r".*?[\"'‘’“”「」『』]")


def strip_quotes(text):
    return _QUOTE_RE.sub(" ", text)


def build_rss_url(country):
    hl, gl, ceid = COUNTRY_LOCALE.get(country, DEFAULT_LOCALE)
    query = f'{country} ({QUERY_TERMS}) when:2d'
    params = urllib.parse.urlencode({"q": query, "hl": hl, "gl": gl, "ceid": ceid})
    return f"https://news.google.com/rss/search?{params}"


def dedupe_by_tag(articles):
    """같은 사건(event_key: 폭풍 이름 또는 태그)은 최신 PER_TAG_LIMIT 개만 남긴다."""
    total = {}
    for a in articles:
        k = event_key(a)
        if k:
            total[k] = total.get(k, 0) + 1
    seen, first_of, kept = {}, {}, []
    for a in articles:
        k = event_key(a)
        if not k:
            kept.append(a)
            continue
        if seen.get(k, 0) < PER_TAG_LIMIT:
            first_of.setdefault(k, a)
            seen[k] = seen.get(k, 0) + 1
            kept.append(a)
    for k, a in first_of.items():
        extra = total[k] - seen[k]
        if extra > 0:
            a["dup_count"] = extra
    return kept


# 가해국(actor) 공습 판별
#  감시국이 '공격을 당한 쪽'이 아니라 '공격을 한 쪽'으로 쓰인 기사를 가려낸다.
#  예) "UAE drone strike killed Somali family in Puntland" -> UAE는 가해자(발생지는 소말리아)
_ACTOR_STRIKE_NOUN = (r"(?:(?:drone|air|aerial|missile|rocket|naval|military)\s+)*"
                      r"(?:strike|strikes|airstrike|airstrikes|air\s+strike|"
                      r"air\s+raid|raid|raids|bombing|shelling|offensive|assault|"
                      r"attack|attacks|forces|military|troops|warplanes|jets|coalition)")
_VICTIM_VERB = r"hit|struck|targeted|attacked|bombed|shelled|damaged|destroyed"


def is_actor_strike(text, country):
    """감시국이 공습의 '가해자'로 쓰였고, 자국이 '당한' 신호가 없으면 True."""
    aliases = LOCATION_ALIASES.get(country)
    if not aliases:
        return False
    alt = "|".join(re.escape(a) for a in aliases)
    actor = re.compile(
        r"\b(?:" + alt + r")(?:['’]s|-led|-backed)?\s+" + _ACTOR_STRIKE_NOUN + r"\b",
        re.I)
    if not actor.search(text):
        return False
    # 그 나라가 '당한' 신호(…on/against <국가>, <국가>…hit/struck 등)가 있으면 취소
    victim = re.compile(
        r"\b(?:on|against|upon|into|near|hits?|striking|targeting)\s+(?:the\s+)?(?:"
        + alt + r")\b"
        r"|\b(?:" + alt + r")(?:['’]s)?\s+(?:\w+\s+){0,3}(?:" + _VICTIM_VERB + r")\b"
        r"|\b(?:" + alt + r")\s+(?:came under|under\s+attack|under\s+fire)\b",
        re.I)
    return not victim.search(text)


# 재외국민 사고: 타국에서 난 재난이 '피해자 국적' 때문에 감시국으로 잡힌 경우
#  (예: "Korea Confirms Bodies of Two Missing in Nepal Floods" -> 사건은 네팔)
#  해당 감시국 기준으로는 자국 인프라/영토 사건이 아니므로 강등한다.
_DISASTER_WORD_RE = re.compile(
    r"\b(?:flood\w*|earthquake|quake|tsunami|typhoon|hurricane|cyclone|"
    r"landslide|mudslide|avalanche|wildfire\w*|eruption|volcano|storm|"
    r"blizzard)\b"
    r"|홍수|침수|지진|쓰나미|해일|태풍|산사태|눈사태|산불|화산|폭풍", re.I)
# 흔히 '사건 발생 타국'으로 등장하는 국가명 (감시 44개국 밖 포함)
_FOREIGN_PLACE_RE = re.compile(
    r"\b(?:nepal|pakistan|bangladesh|sri\s+lanka|myanmar|burma|laos|cambodia|"
    r"mongolia|kazakhstan|uzbekistan|kyrgyz\w*|tajik\w*|afghanistan|bhutan|"
    r"maldives|iran|iraq|syria|yemen|jordan|lebanon|oman|kuwait|qatar|bahrain|"
    r"turkey|t\u00fcrkiye|greece|italy|spain|portugal|france|germany|poland|"
    r"ukraine|russia|morocco|algeria|tunisia|libya|egypt|ethiopia|kenya|"
    r"tanzania|nigeria|ghana|peru|chile|brazil|argentina|bolivia|ecuador|"
    r"colombia|mexico|guatemala|honduras|haiti|cuba|fiji|papua|vanuatu|"
    r"네팔|파키스탄|방글라데시|스리랑카|미얀마|라오스|캄보디아|몽골|"
    r"아프가니스탄|터키|튀르키예|그리스|이탈리아|스페인|프랑스|독일|"
    r"우크라이나|러시아|모로코|이집트|케냐|페루|칠레|브라질|아르헨티나|"
    r"콜롬비아|멕시코|아이티|피지)\b", re.I)
_ABROAD_PREP = r"(?:in|at|near|off|from|across|throughout)\s+(?:the\s+)?"


def victims_abroad(text, country):
    """감시국 국민이 '타국'에서 당한 재난 기사면 True (해당 감시국 기준 강등)."""
    if not has_casualty(text) or not _DISASTER_WORD_RE.search(text):
        return False
    low = text.lower()
    own = [a.lower() for a in LOCATION_ALIASES.get(country, [])]
    # 자국이 사건 현장으로 등장(자국 도시명 or "in <자국>")하면 국내 사건 -> 유지
    if detect_city(text, country):
        return False
    for a in own:
        if re.search(r"\b" + _ABROAD_PREP + re.escape(a) + r"\b", low):
            return False
    # 타국이 사건지로 등장?  "in/at/near <F>" 또는 "<F> <재난>"
    for m in _FOREIGN_PLACE_RE.finditer(low):
        f = m.group(0)
        if f in own:
            continue
        s, e = m.span()
        if re.search(r"\b" + _ABROAD_PREP + re.escape(f) + r"\b", low) \
                or _DISASTER_WORD_RE.search(low[e:e + 22]):
            return True
    return False


# fire/leak 의 '비유·비사고' 용례 — 수집 단계에서 걸러낸다(맥락 판별)
#  예) ceasefire, gunfire, crossfire, fire sale, "fired from job", data leak, leaked photos
_FIRELEAK_METAPHOR_RE = re.compile(
    r"\bcease[\s-]?fire\b|\bgun\s?fire\b|\bcross\s?fire\b|\bfirepower\b"
    r"|\bback\s?fire\b|\bcamp\s?fire\b|\bfire\s?sale\b|\bfire drill\b"
    r"|\bfiring squad\b|\bhire[\s-]and[\s-]fire\b"
    r"|\bfired (?:from|as|by|for|up)\b|\bfiring of\b"
    r"|\bdata leak\b|\binfo(?:rmation)? leak\b|\bmemory leak\b"
    r"|\bleaked (?:photos?|videos?|audio|footage|documents?|emails?|data|reports?)\b",
    re.I)


def fetch_country(country, refinery_ok=None):
    if refinery_ok is None:
        refinery_ok = country in REFINERY_REGIONS
    url = build_rss_url(country)
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    articles = []
    regions_found = set()
    level_rank = {"normal": 0, "warning": 1, "critical": 2}
    worst = "normal"
    try:
        raw = None
        for _att in range(2):   # 일시적 수집 실패 시 1회 재시도
            try:
                with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
                    raw = resp.read()
                break
            except Exception:
                if _att == 0:
                    time.sleep(1)
                    continue
                raise
        root = ET.fromstring(raw)
        for item in root.iter("item"):
            title = _clean(item.findtext("title"))
            desc = _clean(item.findtext("description"))
            link = (item.findtext("link") or "").strip()
            pub = (item.findtext("pubDate") or "").strip()
            source_el = item.find("source")
            source = _clean(source_el.text) if source_el is not None else ""
            if not title:
                continue
            # 언론사명만으로 걸린 엉뚱한 지역 기사 제외
            headline = strip_source(title, source)
            if not mentions_country(headline, country):
                continue
            age = parse_age_hours(pub)
            if age is None or age > MAX_AGE_HOURS:
                continue
            # fire/leak 이 비유(휴전·총격·데이터유출 등)이고 실제 사고 신호가 없으면
            #  수집에서 제외 — fire/leak 은 '맥락을 봐서' 가져온다.
            if _FIRELEAK_METAPHOR_RE.search(headline) \
                    and classify(strip_quotes(headline))[0] == "normal" \
                    and not has_infra_impact(headline):
                continue
            # 심각도는 순수 헤드라인으로만 판정 (따옴표 속 비유는 제외)
            sev, kw = classify(strip_quotes(headline))
            # 게임/스포츠/연예 전문 매체발 기사는 강등
            if sev != "normal" and is_noise_source(source):
                sev, kw = "normal", None
            # 정유시설 특례: 허용 지역 + 사고 상황일 때만 경고로 승격
            if refinery_ok and refinery_incident(headline) \
                    and not should_demote(headline):
                sev, kw = "critical", "refinery"
            # 인프라 자산 사고 승격: 자산 키워드 + 사고 정황이면 경고
            if sev != "critical" and has_infra_impact(headline) \
                    and _INCIDENT_RE.search(headline) and not should_demote(headline):
                sev, kw = "critical", "infra_incident"
            # 유해물질 유출(환경오염) 승격: 특정 유출 유형이면 경고
            if sev != "critical" and looks_hazard_spill(headline) \
                    and not should_demote(headline):
                sev, kw = "critical", "spill_incident"
            # 인프라 영향 게이팅: 인프라 피해 OR 인명피해(전지역) OR 규모 있는 지진/쓰나미면 경고 유지
            infra = (kw in ("refinery", "spill_incident")) or has_infra_impact(headline)
            _tag = _KW_TAG.get(kw, "") if kw else ""
            _qmag = quake_magnitude(headline)
            severe = (has_casualty(headline)
                      or _tag == "쓰나미"
                      or (_tag == "지진" and _qmag is not None
                          and _qmag >= MIN_NEWS_QUAKE_MAG))
            if sev == "critical" and not infra and not severe:
                sev = "warning"
            # 가해국 공습 강등: 감시국이 '공격 주체'이고 '자국이 당한' 신호가 없으면
            #  (= 피격 대상은 타국) 우리 자산과 무관하므로 정상으로 내린다.
            #  is_actor_strike 내부의 victim 검사가 '자국 자산 피격'을 보호하므로
            #  인프라피해/폭발/화재 태그에도 적용한다. (예: "Ukrainian attack on
            #  Russian Taganrog drone factory" -> 발생지는 러시아, 우크라 가해자)
            if sev in ("critical", "warning") \
                    and _tag in ("공습", "테러", "인프라피해", "폭발", "화재") \
                    and is_actor_strike(headline, country):
                sev = "normal"
            # 재외국민 사고 강등: 타국에서 난 재난이 '피해자 국적' 때문에 감시국으로
            #  잡힌 경우(예: 네팔 홍수로 한국인 사망)는 자국 사건이 아니므로 강등.
            if sev in ("critical", "warning") \
                    and victims_abroad(headline, country):
                sev = "normal"
            if level_rank[sev] > level_rank[worst]:
                worst = sev
            region = detect_city(headline, country) or ""
            if region:
                regions_found.add(region)
            articles.append({
                "title": title, "link": link, "pubDate": pub, "source": source,
                "severity": sev, "matched": kw or "",
                "tag": _KW_TAG.get(kw, "") if kw else "",
                "infra": infra, "region": region,
                "age_hours": round(age, 1),
            })
    except Exception as e:  # noqa: BLE001
        return {"country": country, "level": "unknown", "error": str(e),
                "articles": [], "count": 0, "updated": int(time.time())}

    order = {"critical": 0, "warning": 1, "normal": 2}
    articles.sort(key=lambda a: (order[a["severity"]], a.get("age_hours", 9e9)))
    return {
        "country": country,
        "level": worst,
        "count": len(articles),
        "critical_count": sum(1 for a in articles if a["severity"] == "critical"),
        "warning_count": sum(1 for a in articles if a["severity"] == "warning"),
        "regions": sorted(regions_found),
        "articles": dedupe_by_tag(articles)[:MAX_ARTICLES],
        "updated": int(time.time()),
    }


def get_country_cached(country):
    now = time.time()
    with _cache_lock:
        hit = _cache.get(country)
        if hit and now - hit[0] < CACHE_TTL:
            return hit[1]
    data = fetch_country(country)
    with _cache_lock:
        _cache[country] = (now, data)
    return data


class handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _write_json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        try:
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            countries = qs.get("countries", [""])[0]
            names = [c.strip() for c in countries.split(",") if c.strip()]

            # 파라미터 없이 호출 -> 헬스체크 (함수 생존 확인용)
            if not names:
                self._write_json(200, {
                    "ok": True,
                    "message": "news function is alive",
                    "usage": "/api/news?countries=Japan,United States",
                })
                return

            results = {}
            lock = threading.Lock()

            def work(name):
                try:
                    data = get_country_cached(name)
                except Exception as e:  # noqa: BLE001
                    data = {"country": name, "level": "unknown",
                            "error": str(e), "articles": [], "count": 0}
                with lock:
                    results[name] = data

            threads = []
            for n in names[:15]:  # 서버리스 실행시간 한도 보호
                t = threading.Thread(target=work, args=(n,))
                t.start()
                threads.append(t)
            for t in threads:
                t.join()

            self._write_json(200, results)
        except Exception as e:  # noqa: BLE001 - 절대 HTML 에러페이지로 죽지 않게
            self._write_json(500, {"error": "internal", "detail": str(e)})
