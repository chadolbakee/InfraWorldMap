# -*- coding: utf-8 -*-
"""
인프라 뉴스 모니터 — 일일 스냅샷 엑셀 생성기 (재사용)

실행:
  python snapshot_export.py

배포된 API(infra-world-map.vercel.app)에서 44개국 뉴스 + 실측 재난을 받아
'세계지도' 폴더에 인프라뉴스_스냅샷_YYYYMMDD_HHMM.xlsx 로 저장한다.
시트: 뉴스 / 실측재난 / 요약. (openpyxl 필요: pip install openpyxl)
"""
import os, re, json, time, sys
import urllib.request, urllib.parse
import datetime as dt
from email.utils import parsedate_to_datetime
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

BASE = "https://infra-world-map.vercel.app"
OUT_DIR = os.path.dirname(os.path.abspath(__file__))

COUNTRIES = [
 ("South Korea","대한민국"),("Japan","일본"),("China","중국"),("Taiwan","대만"),
 ("Hong Kong","홍콩"),("Singapore","싱가포르"),("India","인도"),("Indonesia","인도네시아"),
 ("Vietnam","베트남"),("Thailand","태국"),("Philippines","필리핀"),("Malaysia","말레이시아"),
 ("Australia","호주"),("United States","미국"),("Canada","캐나다"),("Mexico","멕시코"),
 ("Brazil","브라질"),("Chile","칠레"),("Argentina","아르헨티나"),("United Kingdom","영국"),
 ("Germany","독일"),("France","프랑스"),("Netherlands","네덜란드"),("Spain","스페인"),
 ("Italy","이탈리아"),("Ireland","아일랜드"),("Poland","폴란드"),("Sweden","스웨덴"),
 ("Turkey","튀르키예"),("Saudi Arabia","사우디아라비아"),("United Arab Emirates","아랍에미리트"),
 ("Israel","이스라엘"),("Egypt","이집트"),("South Africa","남아프리카공화국"),("Nigeria","나이지리아"),
 ("Russia","러시아"),("Ukraine","우크라이나"),("Belgium","벨기에"),("Portugal","포르투갈"),
 ("Finland","핀란드"),("Luxembourg","룩셈부르크"),("Norway","노르웨이"),("Austria","오스트리아"),
 ("Colombia","콜롬비아"),
]
KO = dict(COUNTRIES)
EN_LIST = [c[0] for c in COUNTRIES]
SEV_KO = {"critical":"경고","warning":"주의","normal":"정상","unknown":"기타"}
SEV_ORD = {"critical":0,"warning":1,"normal":2,"unknown":3}
KST = dt.timezone(dt.timedelta(hours=9))

# --- 규모 6.0 미만 뉴스 지진 강등(배포 전/후 모두 올바르게) ---
_QMAG_RE = re.compile(
    r"(?:magnitude|규모|richter)\s*[-]?\s*([0-9]{1,2}(?:\.[0-9])?)"
    r"|\b([0-9]{1,2}(?:\.[0-9])?)\s*[-]?\s*magnitude\b"
    r"|\bM[w]?\s?([0-9]{1,2}(?:\.[0-9])?)\b", re.I)
_CAS_RE = re.compile(r"\b(kill|killed|kills|dead|deaths|death toll|fatal|injured|"
                     r"injuries|missing|trapped)\b|사망|부상|실종|사상자", re.I)

def quake_magnitude(text):
    best=None
    for m in _QMAG_RE.finditer(text or ""):
        g=m.group(1) or m.group(2) or m.group(3)
        if not g: continue
        try: v=float(g)
        except ValueError: continue
        if best is None or v>best: best=v
    return best

# --- 제목에서 세부 위치(도시) 추정 ---
_COUNTRY_WORDS = set()
for en,ko in COUNTRIES:
    for w in en.lower().split(): _COUNTRY_WORDS.add(w)
    _COUNTRY_WORDS.add(en.lower()); _COUNTRY_WORDS.add(ko)
_COUNTRY_WORDS |= {"us","u.s.","u.s","usa","american","america","uk","russian","russia",
    "ukrainian","ukraine","chinese","china","japanese","japan","korean","korea","saudi",
    "israeli","israel","indian","india","british","european","eu","gaza","west","east",
    "north","south","central"}
_EVENT_NOISE = {"massive","major","deadly","breaking","latest","new","nuclear","weapons",
    "center","centre","missile","drone","strike","strikes","attack","war","flood","floods",
    "fire","wildfire","wildfires","storm","typhoon","hurricane","earthquake","explosion",
    "power","oil","gas","pipeline","report","video","news","world","the","amid","after",
    "significant","light","moderate","strong"}
# 강한 위치 단서 우선: 거리표현 of / near / off / on(공격 대상)
_PLACE_PATS = [
    re.compile(r"\bkm\b[^,]*?\bof\s+([A-Z][\w.'’-]+(?:\s+[A-Z][\w.'’-]+){0,2})"),
    re.compile(r"\b(?:near|off|outside)\s+([A-Z][\w.'’-]+(?:\s+[A-Z][\w.'’-]+){0,2})"),
    re.compile(r"\b(?:strike|strikes|attack|raid|shelling)\s+on\s+([A-Z][\w.'’-]+(?:\s+[A-Z][\w.'’-]+){0,2})"),
    re.compile(r"\bin\s+([A-Z][\w.'’-]+(?:\s+[A-Z][\w.'’-]+){0,2})"),
    re.compile(r"\bof\s+([A-Z][\w.'’-]+(?:\s+[A-Z][\w.'’-]+){0,2})"),
]

def extract_place(title, en):
    if not title: return ""
    for pat in _PLACE_PATS:
        for mt in pat.finditer(title):
            p=mt.group(1).strip(" ,.'’-")
            p=re.sub(r"['’]s$","",p).strip()          # 소유격 제거 (Russia's -> Russia)
            toks=[t for t in p.split() if t]
            pl=p.lower()
            if not toks: continue
            # 국가명/흔한 노이즈 제외
            if pl==en.lower() or pl in _COUNTRY_WORDS: continue
            if any(t.lower() in _EVENT_NOISE for t in toks): continue
            if all(t.lower() in _COUNTRY_WORDS for t in toks): continue
            return p
    return ""

def to_kst(val):
    if val is None or val=="": return ""
    try:
        if isinstance(val,(int,float)):
            return dt.datetime.fromtimestamp(val/1000, KST).strftime("%Y-%m-%d %H:%M")
        d=parsedate_to_datetime(str(val))
        if d.tzinfo is None: d=d.replace(tzinfo=dt.timezone.utc)
        return d.astimezone(KST).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return str(val)

def get(url):
    return json.loads(urllib.request.urlopen(
        urllib.request.Request(url, headers={"User-Agent":"snapshot-export"}), timeout=90).read().decode("utf-8"))

def fetch():
    news={}; B=6
    for i in range(0,len(EN_LIST),B):
        batch=EN_LIST[i:i+B]; q=urllib.parse.quote(",".join(batch))
        for attempt in (1,2):
            try:
                d=get(f"{BASE}/api/news?countries={q}")
                news.update({k:v for k,v in d.items() if isinstance(v,dict)})
                print(f"  batch {i//B+1}/{(len(EN_LIST)+B-1)//B} OK"); break
            except Exception as e:
                print(f"  batch {i//B+1} try{attempt} 실패: {e}")
                if attempt==2:
                    for c in batch: news.setdefault(c,{"level":"unknown","articles":[],"error":True})
                else: time.sleep(3)
    dis={"events":[]}
    for i in range(3):
        try:
            d=get(f"{BASE}/api/disasters"); n=len(d.get("events",[]))
            if n>len(dis["events"]): dis=d
            if n>0: break
        except Exception as e: print("  disasters try",i+1,"실패:",e)
        time.sleep(3)
    return news, dis

def build(news, dis):
    fetched=dt.datetime.now(KST); stamp=fetched.strftime("%Y-%m-%d %H:%M")
    FONT="Arial"
    f_base=Font(name=FONT,size=10); f_hdr=Font(name=FONT,size=10,bold=True,color="FFFFFF")
    f_title=Font(name=FONT,size=14,bold=True); f_sub=Font(name=FONT,size=9,color="666666")
    hdr_fill=PatternFill("solid",fgColor="305070")
    sev_fill={"경고":PatternFill("solid",fgColor="F8D7DA"),"주의":PatternFill("solid",fgColor="FFF3CD"),
              "정상":PatternFill("solid",fgColor="D4EDDA"),"기타":PatternFill("solid",fgColor="E2E3E5")}
    thin=Side(style="thin",color="D0D0D0"); border=Border(thin,thin,thin,thin)
    wrap=Alignment(wrap_text=True,vertical="top"); top=Alignment(vertical="top")
    wb=Workbook(); HROW=4
    def style_header(ws,row,ncol):
        for c in range(1,ncol+1):
            cell=ws.cell(row=row,column=c); cell.font=f_hdr; cell.fill=hdr_fill
            cell.alignment=Alignment(vertical="center",horizontal="center",wrap_text=True); cell.border=border

    ws=wb.active; ws.title="뉴스"
    ws["A1"]="인프라 자산 뉴스 모니터 — 스냅샷"; ws["A1"].font=f_title
    ws["A2"]=f"조회시각(KST): {stamp}   ·   출처: infra-world-map.vercel.app (Google News RSS)   ·   심각도: 경고>주의>정상"; ws["A2"].font=f_sub
    hdr=["국가(한글)","Country","심각도","태그","지역(식별)","세부위치(추정)","인프라","제목","출처","발행(KST)","링크"]
    for i,h in enumerate(hdr,1): ws.cell(row=HROW,column=i,value=h)
    style_header(ws,HROW,len(hdr))
    rows=[]
    for en,v in news.items():
        if not isinstance(v,dict): continue
        for a in v.get("articles",[]):
            sev=a.get("severity","unknown"); tag=a.get("tag","") or ""
            title=a.get("title","")
            infra=bool(a.get("infra"))
            # 규모 6.0 미만 지진 강등(배포 지연 대비 로컬 보정)
            if sev=="critical" and tag=="지진":
                mg=quake_magnitude(title)
                if (mg is not None and mg<6.0) and not _CAS_RE.search(title) and not infra:
                    sev="warning"
            region=a.get("region","") or ""
            place=extract_place(title, en)
            if place and region and place.lower()==region.lower(): place=""
            rows.append((SEV_ORD.get(sev,3),en,{"ko":KO.get(en,en),"en":en,"sev":SEV_KO.get(sev,"기타"),
                "tag":tag,"region":region,"place":place,"infra":"Y" if infra else "",
                "title":title,"source":a.get("source",""),"pub":to_kst(a.get("pubDate","")),"link":a.get("link","")}))
    rows.sort(key=lambda x:(x[0],x[1]))
    r=HROW+1
    for _,_,d in rows:
        vals=[d["ko"],d["en"],d["sev"],d["tag"],d["region"],d["place"],d["infra"],d["title"],d["source"],d["pub"],d["link"]]
        for c,val in enumerate(vals,1):
            cell=ws.cell(row=r,column=c,value=val); cell.font=f_base; cell.border=border
            cell.alignment=wrap if c==8 else top
        ws.cell(row=r,column=3).fill=sev_fill.get(d["sev"],sev_fill["기타"])
        if d["link"]:
            lk=ws.cell(row=r,column=11); lk.hyperlink=d["link"]; lk.font=Font(name=FONT,size=10,color="0563C1",underline="single")
        r+=1
    NROWS=r-1
    for i,w in enumerate([13,15,8,11,14,16,7,52,18,15,16],1): ws.column_dimensions[get_column_letter(i)].width=w
    ws.freeze_panes=f"A{HROW+1}"; ws.auto_filter.ref=f"A{HROW}:{get_column_letter(len(hdr))}{max(NROWS,HROW)}"

    ws2=wb.create_sheet("실측재난")
    ws2["A1"]="실측 재난 (USGS 지진 M6.0+ · GDACS 태풍/홍수/화산 등)"; ws2["A1"].font=f_title
    ws2["A2"]=f"조회시각(KST): {stamp}   ·   출처: USGS, GDACS(UN/EU)"; ws2["A2"].font=f_sub
    hdr2=["유형","심각도","규모","제목","세부위치","발생시각(KST)","출처","링크"]
    for i,h in enumerate(hdr2,1): ws2.cell(row=HROW,column=i,value=h)
    style_header(ws2,HROW,len(hdr2))
    evs=sorted(dis.get("events",[]),key=lambda e:SEV_ORD.get(e.get("severity","unknown"),3))
    r=HROW+1
    for e in evs:
        sev=SEV_KO.get(e.get("severity","unknown"),"기타")
        vals=[e.get("type",""),sev,e.get("mag",""),e.get("title",""),e.get("place",""),to_kst(e.get("time")),e.get("source",""),e.get("url","")]
        for c,val in enumerate(vals,1):
            cell=ws2.cell(row=r,column=c,value=val); cell.font=f_base; cell.border=border
            cell.alignment=wrap if c==4 else top
        ws2.cell(row=r,column=2).fill=sev_fill.get(sev,sev_fill["기타"])
        if e.get("url"):
            lk=ws2.cell(row=r,column=8); lk.hyperlink=e["url"]; lk.font=Font(name=FONT,size=10,color="0563C1",underline="single")
        r+=1
    if not evs:
        ws2.cell(row=HROW+1,column=1,value="조회 시점 활성 실측 재난 없음 (규모 6.0+ 지진 / GDACS 주황·빨강 경보 0건)").font=Font(name=FONT,size=10,italic=True,color="888888")
    for i,w in enumerate([10,8,7,52,30,16,10,16],1): ws2.column_dimensions[get_column_letter(i)].width=w
    ws2.freeze_panes=f"A{HROW+1}"

    ws3=wb.create_sheet("요약")
    ws3["A1"]="국가별 요약"; ws3["A1"].font=f_title
    ws3["A2"]=f"조회시각(KST): {stamp}  ·  '뉴스' 시트의 국가별 집계값(스냅샷)."; ws3["A2"].font=f_sub
    sh=["국가(한글)","Country","경고","주의","정상","합계"]
    for i,h in enumerate(sh,1): ws3.cell(row=HROW,column=i,value=h)
    style_header(ws3,HROW,len(sh))
    cnt={}
    for _,en,d in rows:
        c=cnt.setdefault(en,{"경고":0,"주의":0,"정상":0,"기타":0}); c[d["sev"]]=c.get(d["sev"],0)+1
    order=sorted(cnt.keys(), key=lambda en:(-sum(cnt[en].values()), en))
    tC=tW=tN=0; r=HROW+1
    for en in order:
        c=cnt[en]; cc,cw,cn=c.get("경고",0),c.get("주의",0),c.get("정상",0)+c.get("기타",0)
        tC+=cc; tW+=cw; tN+=cn
        for ci,val in enumerate([KO.get(en,en),en,cc,cw,cn,cc+cw+cn],1):
            cell=ws3.cell(row=r,column=ci,value=val); cell.border=border; cell.font=f_base
            if ci>=3: cell.alignment=Alignment(horizontal="center")
        r+=1
    tr=r
    for ci,(val,bold) in enumerate([("합계",True),("",False),(tC,True),(tW,True),(tN,True),(tC+tW+tN,True)],1):
        cell=ws3.cell(row=tr,column=ci,value=val); cell.border=border; cell.font=Font(name=FONT,bold=bold)
        if ci>=3: cell.alignment=Alignment(horizontal="center")
    for i,w in enumerate([16,18,8,8,8,8],1): ws3.column_dimensions[get_column_letter(i)].width=w
    ws3.freeze_panes=f"A{HROW+1}"

    out=os.path.join(OUT_DIR, "인프라뉴스_스냅샷_"+fetched.strftime("%Y%m%d_%H%M")+".xlsx")
    wb.save(out)
    print(f"저장: {out}")
    print(f"뉴스 {NROWS-HROW}건, 재난 {len(evs)}건, 요약국가 {len(order)}개, 경고 {tC}·주의 {tW}·정상 {tN}")
    return out

if __name__ == "__main__":
    print("데이터 수집 중...")
    news, dis = fetch()
    build(news, dis)
