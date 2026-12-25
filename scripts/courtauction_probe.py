#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""법원경매정보(courtauction.go.kr) 접속·조회 프로브 (GitHub Actions 테스트용)

- 메인 GET 1회 -> Nexacro 세션 페이지 GET 1회(쿠키 발급) -> 매각예정물건 검색 POST 1회(서울 양천구 신월동 1페이지)
- 외부 패키지 없음(Python 표준 라이브러리만). 개인정보/비밀값 없음. 쿠키는 이름만 출력.
- 성공(HTTP 200 + API status 200 + totalCnt 숫자)이면 exit 0, 아니면 exit 1.
"""
import json, time, ssl, urllib.request, urllib.error, http.cookiejar
from datetime import datetime, timedelta, timezone

UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
HOME_URL = "https://www.courtauction.go.kr/"
WARM_URL = "https://www.courtauction.go.kr/pgj/index.on?w2xPath=/pgj/ui/pgj100/PGJ157M00.xml&pgjId=157M00"
POST_URL = "https://www.courtauction.go.kr/pgj/pgjsearch/searchControllerMain.on"
BLOCK_WORDS = ["Access Denied", "차단", "비정상", "자동화", "captcha", "CAPTCHA", "로봇", "Forbidden", "요청이 거부"]

kst = timezone(timedelta(hours=9))
today = datetime.now(kst).date()
d_from = (today + timedelta(days=15)).strftime("%Y%m%d")
d_to = (today + timedelta(days=60)).strftime("%Y%m%d")

result = {
    "started_kst": datetime.now(kst).strftime("%Y-%m-%d %H:%M:%S"),
    "runner": __import__("os").environ.get("GHA_RUNNER"),
    "tls": ssl.OPENSSL_VERSION,
    "target": "서울특별시 양천구 신월동 / 매각예정물건(기일 " + d_from + "~" + d_to + ")",
    "steps": {},
}

def note(name, **kw):
    result["steps"][name] = kw
    print("[" + name + "] " + json.dumps(kw, ensure_ascii=False), flush=True)

def find_block(text):
    return [w for w in BLOCK_WORDS if w in text]

# 0) runner egress country (진단용, 실패해도 계속)
try:
    with urllib.request.urlopen("https://ipinfo.io/json", timeout=10) as r:
        ipj = json.loads(r.read().decode("utf-8", "ignore"))
        note("runner_ip", country=ipj.get("country"), city=ipj.get("city"), org=ipj.get("org"))
except Exception as e:
    note("runner_ip", error=repr(e)[:200])

cj = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
base_headers = {
    "User-Agent": UA,
    "Accept-Language": "ko-KR,ko;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Upgrade-Insecure-Requests": "1",
    "sec-ch-ua": '"Chromium";v="131", "Not_A Brand";v="24"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Sec-Fetch-User": "?1",
}

def do_get(url, headers):
    t0 = time.time()
    try:
        r = opener.open(urllib.request.Request(url, headers=headers), timeout=30)
        body = r.read()
        return {"status": r.status, "final_url": r.geturl(), "bytes": len(body),
                "content_type": r.headers.get("Content-Type"), "server": r.headers.get("Server"),
                "sec": round(time.time() - t0, 2), "body": body}
    except urllib.error.HTTPError as e:
        body = e.read()
        return {"status": e.code, "final_url": url, "bytes": len(body),
                "content_type": e.headers.get("Content-Type"), "server": e.headers.get("Server"),
                "sec": round(time.time() - t0, 2), "body": body, "http_error": True}
    except Exception as e:
        return {"status": None, "error": repr(e)[:300], "sec": round(time.time() - t0, 2), "body": b""}

# 1) 메인 페이지 GET
try:
    r1 = do_get(HOME_URL, base_headers)
    body1 = r1.pop("body").decode("utf-8", "ignore")
    r1["title"] = ("법원경매정보" in body1)
    r1["block_words"] = find_block(body1)
    note("step1_home", **r1)
except Exception as e:
    note("step1_home", error=repr(e)[:300])

# 2) Nexacro 세션 페이지 GET (쿠키 발급)
try:
    r2 = do_get(WARM_URL, base_headers)
    body2 = r2.pop("body").decode("utf-8", "ignore")
    r2["nexacro_shell"] = ("nexacro" in body2.lower() or "pgj" in body2.lower())
    r2["block_words"] = find_block(body2)
    r2["cookies"] = [c.name for c in cj]
    note("step2_warm", **r2)
except Exception as e:
    note("step2_warm", error=repr(e)[:300])

# 3) 매각예정물건 검색 POST 1회 (신월동, 1페이지)
payload = {
    "dma_srchGdsDtlSrchInfo": {
        "statNum": "1", "cortAuctnMbrsId": "", "pgmId": "PGJ157M01", "lafjOrderBy": "",
        "bidDvsCd": "000331", "cortAuctnSrchCondCd": "0004602", "cortStDvs": "2",
        "cortOfcCd": "", "jdbnCd": "", "csNo": "",
        "rprsAdongSdCd": "11", "rprsAdongSggCd": "470", "rprsAdongEmdCd": "103",
        "rdnmSdCd": "", "rdnmSggCd": "", "rdnmNo": "",
        "lclDspslGdsLstUsgCd": "", "mclDspslGdsLstUsgCd": "", "sclDspslGdsLstUsgCd": "",
        "aeeEvlAmtMin": "", "aeeEvlAmtMax": "", "lwsDspslPrcMin": "", "lwsDspslPrcMax": "",
        "lwsDspslPrcRateMin": "", "lwsDspslPrcRateMax": "", "flbdNcntMin": "", "flbdNcntMax": "",
        "objctArDtsMin": "", "objctArDtsMax": "",
        "bidBgngYmd": d_from, "bidEndYmd": d_to,
    },
    "dma_pageInfo": {
        "pageNo": 1, "pageSize": 40, "bfPageNo": "", "startRowNo": "",
        "totalCnt": "", "totalYn": "Y", "groupTotalCount": "",
    },
}
post_headers = {
    "User-Agent": UA,
    "Accept": "application/json",
    "Accept-Language": "ko-KR,ko;q=0.9",
    "Content-Type": "application/json;charset=UTF-8",
    "Referer": WARM_URL,
    "Origin": "https://www.courtauction.go.kr",
    "submissionid": "mf_wfm_mainFrame_sbm_selectGdsDtlSrch",
    "sc-userid": "SYSTEM",
    "sec-ch-ua": '"Chromium";v="131", "Not_A Brand";v="24"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
}
ok = False
t0 = time.time()
try:
    req = urllib.request.Request(POST_URL, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                                 headers=post_headers, method="POST")
    try:
        r3 = opener.open(req, timeout=40)
        status, body = r3.status, r3.read()
    except urllib.error.HTTPError as e:
        status, body = e.code, e.read()
    text = body.decode("utf-8", "ignore")
    info = {"status": status, "bytes": len(body), "sec": round(time.time() - t0, 2),
            "content_type": "application/json" if text.lstrip().startswith("{") else "other"}
    try:
        j = json.loads(text)
        d = j.get("data") or {}
        page = d.get("dma_pageInfo") or {}
        items = d.get("dlt_srchResult") or []
        errs = j.get("errors")
        info.update({
            "api_status": j.get("status"),
            "message": j.get("message"),
            "errors": (json.dumps(errs, ensure_ascii=False)[:300] if errs else None),
            "ipcheck": d.get("ipcheck"),
            "totalCnt": page.get("totalCnt"),
            "items_returned": len(items),
            "sample_first": ((items[0].get("printCsNo") or "").replace("<br/>", " ").strip()[:60] if items else None),
        })
        info["block_words"] = find_block(text[:2000]) if errs else []
        ok = bool(status == 200 and j.get("status") == 200 and errs in (None, [], {}) and str(page.get("totalCnt", "")).isdigit())
    except Exception as pe:
        info["parse_error"] = repr(pe)[:200]
        info["block_words"] = find_block(text[:2000])
        info["body_head"] = text[:200]
    note("step3_search_post", **info)
except Exception as e:
    note("step3_search_post", status=None, error=repr(e)[:300], sec=round(time.time() - t0, 2))

result["verdict"] = "SUCCESS" if ok else "FAILED"
print("COURTAUCTION_GHA_TEST_RESULT " + json.dumps(result, ensure_ascii=False), flush=True)

summary = ["## courtauction.go.kr GitHub Actions 접속 테스트", "",
           "- 실행: " + result["started_kst"] + " KST / runner " + str(result["runner"]),
           "- 대상: " + result["target"],
           "- 판정: **" + result["verdict"] + "**", "",
           "```json", json.dumps(result["steps"], ensure_ascii=False, indent=1), "```"]
try:
    with open(__import__("os").environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
        f.write("\n".join(summary) + "\n")
except Exception:
    pass

raise SystemExit(0 if ok else 1)