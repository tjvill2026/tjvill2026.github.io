#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""양천·강서·은평·서대문·마포·영등포·구로·금천·관악·동작·서초·강남·송파·강동·도봉·강북·성북·부천 통합 경매지도 — 법원경매정보(courtauction.go.kr) 매일 자동 갱신.

순수 Python 표준 라이브러리만 사용 (pip/Playwright 의존성 0, API 키 평문 없음).

  python3 scripts/update_auction_data.py                 # 실제 갱신 (auction-map/data/*.json + manifest.json)
  python3 scripts/update_auction_data.py --dry-run       # 조회·재판정·비교만 하고 저장소 파일은 쓰지 않음
  python3 scripts/update_auction_data.py --dry-run --only bucheon --out-dir /tmp/auction_out
  python3 scripts/update_auction_data.py --self-check    # 네트워크 없이 기존 데이터로 판정 로직만 검증

동작 요약
  1) 매각예정물건(PGJ157M01)   오늘+15일 ~ 오늘+60일  → 양천·강서·부천
  2) 물건상세검색(PGJ151F01)   오늘 ~ 오늘+14일        → 양천·강서·부천 (서울은 보통 0건, 부천은 첫 기일 물건)
     * 기존 build_bucheon_items.py / build_gangseo_full13.py 와 같은 두 구간을 그대로 사용한다.
  3) 정비구역 zones 는 100% 보존하고 경매 items 만 교체한 뒤, 기존 판정 로직 그대로 재계산
     (구역 안 / 경계 60m 이내 인접 / 일반 + 참고 원 안·인접 + 교차(양천↔강서↔부천) 표시)
  4) 좌표: 기존 (saNo, mokmulSer) 캐시의 lat/lon 재사용(좌표 유실 0).
     신규 물건은 법원 좌표(xCordi·yCordi, EPSG:5186 중부원점 2010)를 순수 파이썬 TM 역변환으로 WGS84 변환.
     법원 좌표가 비어 있으면: 환경변수 KAKAO_REST_API_KEY(선택, GitHub Secrets)가 있으면 카카오 주소검색으로 보강,
     없으면 그 동의 기존 물건 중심점에 임시 배치하고 item["needsGeocode"]=True 로 표시 + 보고서에 기록.
  5) 안전 가드: 응답 실패(재시도 1회 후) · 구 전체 건수 50% 이상 급감 · 기존 8건 이상인 동의 건수 50% 이상 급감 ·
     물건상세검색 건수 50% 이상 급감 → 기존 파일을 덮어쓰지 않고 안전 중단(exit 1).
  6) 실전 낙찰용 키워드 자동 태깅: 목록 응답의 물건비고(mulBigo)에서 HUG(허그·주택도시보증공사), 대위변제, SGI(서울보증),
     HF(주택금융공사), LH(한국토지주택공사), 대항력포기(대항력 포기·임차권등기…포기·인수…없음·배당으로…소멸)를 찾아
     매칭된 물건에만 item["specialTags"](예: ["HUG", "대항력포기"]) · item["bigoSnippet"](비고 앞 120자)를 붙인다.
     — 매칭이 없으면 두 필드를 생략하므로 기존 스키마와 100% 호환된다.
"""
import copy
import http.cookiejar
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

# ------------------------------------------------------------------ 경로 / 공통 상수
HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(HERE)
DATA_DIR = os.path.join(REPO_ROOT, "auction-map", "data")
MANIFEST_PATH = os.path.join(DATA_DIR, "manifest.json")

KST = timezone(timedelta(hours=9))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
HOME_URL = "https://www.courtauction.go.kr/"
WARM_SCHED_URL = "https://www.courtauction.go.kr/pgj/index.on?w2xPath=/pgj/ui/pgj100/PGJ157M00.xml&pgjId=157M00"
WARM_DETAIL_URL = "https://www.courtauction.go.kr/pgj/index.on?w2xPath=/pgj/ui/pgj100/PGJ151F00.xml&pgjId=151F00"
POST_URL = "https://www.courtauction.go.kr/pgj/pgjsearch/searchControllerMain.on"

TIMEOUT = 20           # 요청 타임아웃(초)
SLEEP_SECONDS = 1.3    # 요청 간 대기(초) — 1~2초
PAGE_SIZE = 40         # 법원 API 최대 페이지 크기 (100 으로 보내면 HTTP 400)

NEAR_METERS = 60.0     # 경계 60m 이내 = 인접
REF_NEAR_METERS = 60.0
SAFETY_DROP_RATIO = 0.5   # 기존 대비 50% 이상 급감 → 중단
SAFETY_DONG_MIN_OLD = 8   # 동별 가드는 기존 건수가 이 값 이상인 동에만 적용

SRC_NOTE = "대법원 법원경매정보 courtauction.go.kr"

# ------------------------------------------------------------------ 실전 낙찰용 키워드 자동 태깅 (HUG 대항력 포기 등)
# 법원 목록 API 응답의 물건비고(mulBigo) 한 필드에만 이런 문구가 내려온다(2026-12-25 실측: 다른 문자열 필드 0건).
# 그래서 상세조회(PGJ151F01 등) 없이 목록 응답만으로 태깅한다 — 추가 요청 0건.
#  1) 대항력포기 : 대항력 포기 / 임차권등기…포기 / 인수…없음 / 배당으로…소멸
#  2) HUG        : HUG / 허그 / 주택도시보증공사
#  3) 대위변제   : 대위변제
#  4) SGI        : SGI / 서울보증
#  5) HF         : HF / 주택금융공사
#  6) LH         : LH / 한국토지주택공사
TAG_RULES = [
    ("HUG", re.compile(r"HUG|허그|주택도시보증공사", re.I)),
    ("대위변제", re.compile(r"대위변제", re.I)),
    ("SGI", re.compile(r"SGI|서울보증", re.I)),
    ("HF", re.compile(r"\bHF\b|주택금융공사", re.I)),
    ("LH", re.compile(r"\bLH\b|한국토지주택공사", re.I)),
    ("대항력포기", re.compile(r"대항력\s*포기|임차권등기.*포기|인수.*없음|배당으로.*소멸")),
]
BIGO_SNIPPET_LEN = 120


def tag_special(bigo):
    """물건비고 문자열 → (specialTags, bigoSnippet). 매칭이 없으면 (None, None)."""
    if not bigo:
        return None, None
    tags = [name for name, rx in TAG_RULES if rx.search(bigo)]
    if not tags:
        return None, None
    return tags, bigo.strip()[:BIGO_SNIPPET_LEN]

# ------------------------------------------------------------------ 대상 3개 구 설정
# dongs: (dongKey, 법정동명, 짧은이름[, 부천 구])
GUS = [
    dict(
        key="yangcheon", name="양천구", short="양천", file="yangcheon.json",
        sido="서울특별시", sd="11", sggs=["470"], court="서울남부지방법원", courtCode="B000212",
        title="양천구 정비구역 · 경매물건 지도 (통합)",
        manifest_title="양천구 정비구역 · 경매물건 지도",
        judge="yangcheon",
        dongs=[("sinjeong", "신정동", "신정"), ("sinwol", "신월동", "신월"), ("mokdong", "목동", "목동")],
        aliases={},
    ),
    dict(
        key="gangseo", name="강서구", short="강서", file="gangseo.json",
        sido="서울특별시", sd="11", sggs=["500"], court="서울남부지방법원", courtCode="B000212",
        title="강서구 정비구역 · 경매물건 지도 (전체 · 13개 법정동)",
        manifest_title="강서구 정비구역 · 경매물건 지도",
        judge="gangseo",
        dongs=[("hwagok", "화곡동", "화곡"), ("deungchon", "등촌동", "등촌"), ("yeomchang", "염창동", "염창"),
               ("gonghang", "공항동", "공항"), ("balsan", "발산동", "발산"), ("banghwa", "방화동", "방화"),
               ("magok", "마곡동", "마곡"), ("gayang", "가양동", "가양"), ("gaehwa", "개화동", "개화"),
               ("gwahae", "과해동", "과해"), ("ogok", "오곡동", "오곡"), ("osoe", "오쇠동", "오쇠")],
        # 강서구 법정동 13개 중 내발산동·외발산동은 기존 데이터처럼 '발산동'(balsan) 하나로 묶는다.
        aliases={"내발산동": "balsan", "외발산동": "balsan"},
    ),
    dict(
        key="bucheon", name="부천시", short="부천", region="경기도", file="bucheon.json",
        sido="경기도", sd="41", sggs=["192", "194", "196"],   # 원미구 · 소사구 · 오정구
        court="인천지방법원 부천지원", courtCode="B000241",
        title="부천시 정비구역 · 경매물건 지도 (전체 · 24개 법정동)",
        manifest_title="부천시 정비구역 · 경매물건 지도",
        judge="bucheon",
        dongs=[("wonmi", "원미동", "원미", "원미구"), ("simgok", "심곡동", "심곡", "원미구"),
               ("chunui", "춘의동", "춘의", "원미구"), ("dodang", "도당동", "도당", "원미구"),
               ("yakdae", "약대동", "약대", "원미구"), ("sosa", "소사동", "소사", "원미구"),
               ("yeokgok", "역곡동", "역곡", "원미구"), ("jungdong", "중동", "중동", "원미구"),
               ("sangdong", "상동", "상동", "원미구"), ("sosabon", "소사본동", "소사본", "소사구"),
               ("simgokbon", "심곡본동", "심곡본", "소사구"), ("beombak", "범박동", "범박", "소사구"),
               ("goean", "괴안동", "괴안", "소사구"), ("songnae", "송내동", "송내", "소사구"),
               ("okgil", "옥길동", "옥길", "소사구"), ("gyesu", "계수동", "계수", "소사구"),
               ("ojeong", "오정동", "오정", "오정구"), ("yeowol", "여월동", "여월", "오정구"),
               ("jakdong", "작동", "작동", "오정구"), ("wonjong", "원종동", "원종", "오정구"),
               ("gogang", "고강동", "고강", "오정구"), ("daejang", "대장동", "대장", "오정구"),
               ("samjeong", "삼정동", "삼정", "오정구"), ("naedong", "내동", "내동", "오정구")],
        aliases={},
        zoneSource="부천시 정비사업 통합 홈페이지 표로보기(2026-12-25 조회, 197건) · 부천시 정비사업 추진현황(2026.6.30) · 2035 부천 노후계획도시 정비기본계획",
    ),
    dict(
        key="eunpyeong", name="은평구", short="은평", file="eunpyeong.json",
        sido="서울특별시", sd="11", sggs=["380"], court="서울서부지방법원", courtCode="B000215",
        title="은평구 정비구역 · 경매물건 지도 (전체 · 11개 법정동)",
        manifest_title="은평구 정비구역 · 경매물건 지도",
        judge="seoul_new",
        dongs=[("susaek", "수색동", "수색"), ("nokbeon", "녹번동", "녹번"), ("bulgwang", "불광동", "불광"),
               ("galhyeon", "갈현동", "갈현"), ("gusan", "구산동", "구산"), ("daejo", "대조동", "대조"),
               ("eungam", "응암동", "응암"), ("yeokchon", "역촌동", "역촌"), ("sinsa", "신사동", "신사"),
               ("jeungsan", "증산동", "증산"), ("jingwan", "진관동", "진관")],
        aliases={},
        zoneSource="서울시 서울플랜+ 도시계획사업 공간정보(OA-22712, 2026.09 배포 SHP) · 공개 경계 없는 신속통합기획 후보지 5곳은 서울시 선정 공고·정보몽땅 기반 참고 원",
    ),
    dict(
        key="seodaemun", name="서대문구", short="서대문", file="seodaemun.json",
        sido="서울특별시", sd="11", sggs=["410"], court="서울서부지방법원", courtCode="B000215",
        title="서대문구 정비구역 · 경매물건 지도 (전체 · 20개 법정동)",
        manifest_title="서대문구 정비구역 · 경매물건 지도",
        judge="seoul_new",
        dongs=[("chungjeong2", "충정로2가", "충정2"), ("chungjeong3", "충정로3가", "충정3"),
               ("hapdong", "합동", "합동"), ("migeun", "미근동", "미근"), ("naengcheon", "냉천동", "냉천"),
               ("cheonyeon", "천연동", "천연"), ("okcheon", "옥천동", "옥천"), ("yeongcheon", "영천동", "영천"),
               ("hyeonjeo", "현저동", "현저"), ("bukahyeon", "북아현동", "북아현"), ("hongje", "홍제동", "홍제"),
               ("daehyeon", "대현동", "대현"), ("daesin", "대신동", "대신"), ("sinchon", "신촌동", "신촌"),
               ("bongwon", "봉원동", "봉원"), ("changcheon", "창천동", "창천"), ("yeonhui", "연희동", "연희"),
               ("hongeun", "홍은동", "홍은"), ("bukgajwa", "북가좌동", "북가좌"), ("namgajwa", "남가좌동", "남가좌")],
        aliases={},
        zoneSource="서울시 서울플랜+ 도시계획사업 공간정보(OA-22712, 2026.09 배포 SHP) · 공개 경계 없는 신속통합기획 후보지 3곳은 서울시 선정 공고·정보몽땅 기반 참고 원",
    ),
    dict(
        key="mapo", name="마포구", short="마포", file="mapo.json",
        sido="서울특별시", sd="11", sggs=["440"], court="서울서부지방법원", courtCode="B000215",
        title="마포구 정비구역 · 경매물건 지도 (전체 · 26개 법정동)",
        manifest_title="마포구 정비구역 · 경매물건 지도",
        judge="seoul_new",
        dongs=[("ahyeon", "아현동", "아현"), ("gongdeok", "공덕동", "공덕"), ("singongdeok", "신공덕동", "신공덕"),
               ("dohwa", "도화동", "도화"), ("yonggang", "용강동", "용강"), ("tojeong", "토정동", "토정"),
               ("mapo", "마포동", "마포"), ("daeheung", "대흥동", "대흥"), ("yeomni", "염리동", "염리"),
               ("nogosan", "노고산동", "노고산"), ("sinsu", "신수동", "신수"), ("hyeonseok", "현석동", "현석"),
               ("gusu", "구수동", "구수"), ("changjeon", "창전동", "창전"), ("sangsu", "상수동", "상수"),
               ("hajung", "하중동", "하중"), ("mp_sinjeong", "신정동", "신정"), ("dangin", "당인동", "당인"),
               ("seogyo", "서교동", "서교"), ("donggyo", "동교동", "동교"), ("hapjeong", "합정동", "합정"),
               ("mangwon", "망원동", "망원"), ("yeonnam", "연남동", "연남"), ("seongsan", "성산동", "성산"),
               ("mp_jungdong", "중동", "중동"), ("sangam", "상암동", "상암")],
        aliases={},
        zoneSource="서울시 서울플랜+ 도시계획사업 공간정보(OA-22712, 2026.09 배포 SHP) · 공개 경계 없는 신속통합기획 후보지 2곳은 서울시 선정 공고·정보몽땅 기반 참고 원",
    ),
    dict(
        key="yeongdeungpo", name="영등포구", short="영등포", file="yeongdeungpo.json",
        sido="서울특별시", sd="11", sggs=["560"], court="서울남부지방법원", courtCode="B000212",
        title="영등포구 정비구역 · 경매물건 지도 (전체 · 34개 법정동)",
        manifest_title="영등포구 정비구역 · 경매물건 지도",
        judge="seoul_new",
        dongs=[("dangsan", "당산동", "당산"),
               ("dangsan1", "당산동1가", "당산1"), ("dangsan2", "당산동2가", "당산2"), ("dangsan3", "당산동3가", "당산3"),
               ("dangsan4", "당산동4가", "당산4"), ("dangsan5", "당산동5가", "당산5"), ("dangsan6", "당산동6가", "당산6"),
               ("daerim", "대림동", "대림"), ("dorim", "도림동", "도림"),
               ("munrae1", "문래동1가", "문래1"), ("munrae2", "문래동2가", "문래2"), ("munrae3", "문래동3가", "문래3"),
               ("munrae4", "문래동4가", "문래4"), ("munrae5", "문래동5가", "문래5"), ("munrae6", "문래동6가", "문래6"),
               ("singil", "신길동", "신길"),
               ("yangpyeong", "양평동", "양평"),
               ("yangpyeong1", "양평동1가", "양평1"), ("yangpyeong2", "양평동2가", "양평2"), ("yangpyeong3", "양평동3가", "양평3"),
               ("yangpyeong4", "양평동4가", "양평4"), ("yangpyeong5", "양평동5가", "양평5"), ("yangpyeong6", "양평동6가", "양평6"),
               ("yanghwa", "양화동", "양화"), ("yeouido", "여의도동", "여의도"),
               ("yeongdeungpo", "영등포동", "영등포"),
               ("ydp1", "영등포동1가", "영등포1"), ("ydp2", "영등포동2가", "영등포2"), ("ydp3", "영등포동3가", "영등포3"),
               ("ydp4", "영등포동4가", "영등포4"), ("ydp5", "영등포동5가", "영등포5"), ("ydp6", "영등포동6가", "영등포6"),
               ("ydp7", "영등포동7가", "영등포7"), ("ydp8", "영등포동8가", "영등포8")],
        aliases={},
        zoneSource="서울시 서울플랜+ 도시계획사업 공간정보(OA-22712, 2026.09 배포 SHP) · 공개 경계 없는 신속통합기획 후보지 3곳(신길동 113-5·신길동 90-31·대림동 680)은 서울시 선정 공고·정비사업 정보몽땅 기반 참고 원",
    ),
    dict(
        key="guro", name="구로구", short="구로", file="guro.json",
        sido="서울특별시", sd="11", sggs=["530"], court="서울남부지방법원", courtCode="B000212",
        title="구로구 정비구역 · 경매물건 지도 (전체 · 10개 법정동)",
        manifest_title="구로구 정비구역 · 경매물건 지도",
        judge="seoul_new",
        dongs=[("garibong", "가리봉동", "가리봉"), ("gaebong", "개봉동", "개봉"), ("gocheok", "고척동", "고척"),
               ("guro", "구로동", "구로"), ("gung", "궁동", "궁"), ("sindorim", "신도림동", "신도림"),
               ("oryu", "오류동", "오류"), ("onsu", "온수동", "온수"), ("cheonwang", "천왕동", "천왕"),
               ("hang", "항동", "항")],
        aliases={},
        zoneSource="서울시 서울플랜+ 도시계획사업 공간정보(OA-22712, 2026.09 배포 SHP) · 공개 경계 없는 신속통합기획 후보지 5곳(구로동 739-7·개봉동 66-15·구로동 792-33·구로동 400·온수동 62)·공공재개발 후보지 1곳(가리봉동 2-92)·SH참여 모아타운 대상지 2곳(개봉2동 304·305)은 서울시 선정 공고·정비사업 정보몽땅 기반 참고 원",
    ),
    dict(
        key="geumcheon", name="금천구", short="금천", file="geumcheon.json",
        sido="서울특별시", sd="11", sggs=["540"], court="서울남부지방법원", courtCode="B000212",
        title="금천구 정비구역 · 경매물건 지도 (전체 · 3개 법정동)",
        manifest_title="금천구 정비구역 · 경매물건 지도",
        judge="seoul_new",
        dongs=[("gasan", "가산동", "가산"), ("doksan", "독산동", "독산"), ("siheung", "시흥동", "시흥")],
        aliases={},
        zoneSource="서울시 서울플랜+ 도시계획사업 공간정보(OA-22712, 2026.09 배포 SHP) · 공개 경계 없는 신속통합기획 후보지 1곳(독산동 992)·시흥4구역 공공재개발 1곳은 서울시 선정 공고·정비사업 정보몽땅 기반 참고 원",
    ),
    dict(
        key="gwanak", name="관악구", short="관악", file="gwanak.json",
        sido="서울특별시", sd="11", sggs=["620"], court="서울중앙지방법원", courtCode="B000210",
        title="관악구 정비구역 · 경매물건 지도 (전체 · 3개 법정동)",
        manifest_title="관악구 정비구역 · 경매물건 지도",
        judge="seoul_new",
        dongs=[("bongcheon", "봉천동", "봉천"), ("sinlim", "신림동", "신림"), ("namhyeon", "남현동", "남현")],
        aliases={},
        zoneSource="서울시 서울플랜+ 도시계획사업 공간정보(OA-22712, 2026.09 배포 SHP) · 공개 경계가 없는 최근 선정 구역 없음(신통기획 후보지·모아타운 모두 공개 경계 수록)",
    ),
    dict(
        key="dongjak", name="동작구", short="동작", file="dongjak.json",
        sido="서울특별시", sd="11", sggs=["590"], court="서울중앙지방법원", courtCode="B000210",
        title="동작구 정비구역 · 경매물건 지도 (전체 · 9개 법정동)",
        manifest_title="동작구 정비구역 · 경매물건 지도",
        judge="seoul_new",
        dongs=[("noryangjin", "노량진동", "노량진"), ("sangdo", "상도동", "상도"), ("sangdo1", "상도1동", "상도1"),
               ("bon", "본동", "본"), ("heukseok", "흑석동", "흑석"), ("dongjak", "동작동", "동작"),
               ("sadang", "사당동", "사당"), ("daebang", "대방동", "대방"), ("sindaebang", "신대방동", "신대방")],
        aliases={},
        zoneSource="서울시 서울플랜+ 도시계획사업 공간정보(OA-22712, 2026.09 배포 SHP) · 공개 경계 없는 최근 선정 구역 7곳(신통기획 후보지 2·신통기획 재건축 2·SH참여 모아타운 1·모아타운 1·역세권 장기전세 1)은 서울시 선정 공고·정비사업 정보몽땅·국토교통부 공고 기반 참고 원",
    ),
    dict(
        key="seocho", name="서초구", short="서초", file="seocho.json",
        sido="서울특별시", sd="11", sggs=["650"], court="서울중앙지방법원", courtCode="B000210",
        title="서초구 정비구역 · 경매물건 지도 (전체 · 10개 법정동)",
        manifest_title="서초구 정비구역 · 경매물건 지도",
        judge="seoul_new",
        dongs=[("bangbae", "방배동", "방배"), ("yangjae", "양재동", "양재"), ("umyeon", "우면동", "우면"),
               ("wonji", "원지동", "원지"), ("jamwon", "잠원동", "잠원"), ("banpo", "반포동", "반포"),
               ("seocho", "서초동", "서초"), ("naegok", "내곡동", "내곡"), ("yeomgok", "염곡동", "염곡"),
               ("sinwon", "신원동", "신원")],
        aliases={},
        zoneSource="서울시 서울플랜+ 도시계획사업 공간정보(OA-22712, 2026.09 배포 SHP) · 공개 경계 없는 최근 선정 구역 7곳(모아타운 5·도심공공주택복합 1·신통기획 재건축 1)은 서울시 선정 공고·국토교통부 공고 기반 참고 원",
    ),
    dict(
        key="gangnam", name="강남구", short="강남", file="gangnam.json",
        sido="서울특별시", sd="11", sggs=["680"], court="서울중앙지방법원", courtCode="B000210",
        title="강남구 정비구역 · 경매물건 지도 (전체 · 14개 법정동)",
        manifest_title="강남구 정비구역 · 경매물건 지도",
        judge="seoul_new",
        dongs=[("yeoksam", "역삼동", "역삼"), ("gaepo", "개포동", "개포"), ("cheongdam", "청담동", "청담"),
               ("samseong", "삼성동", "삼성"), ("daechi", "대치동", "대치"), ("sinsa", "신사동", "신사"),
               ("nonhyeon", "논현동", "논현"), ("apgujeong", "압구정동", "압구정"), ("segok", "세곡동", "세곡"),
               ("jagok", "자곡동", "자곡"), ("yulhyeon", "율현동", "율현"), ("ilwon", "일원동", "일원"),
               ("suseo", "수서동", "수서"), ("dogok", "도곡동", "도곡")],
        aliases={},
        zoneSource="서울시 서울플랜+ 도시계획사업 공간정보(OA-22712, 2026.09 배포 SHP) · 공개 경계 없는 최근 선정 구역 6곳(모아타운 1·신통기획 재건축 5)은 서울시 선정 공고·정비사업 정보몽땅 기반 참고 원",
    ),
    dict(
        key="songpa", name="송파구", short="송파", file="songpa.json",
        sido="서울특별시", sd="11", sggs=["710"], court="서울동부지방법원", courtCode="B000211",
        title="송파구 정비구역 · 경매물건 지도 (전체 · 13개 법정동)",
        manifest_title="송파구 정비구역 · 경매물건 지도",
        judge="seoul_new",
        dongs=[("jamsil", "잠실동", "잠실"), ("sincheon", "신천동", "신천"), ("pungnap", "풍납동", "풍납"),
               ("songpa", "송파동", "송파"), ("seokchon", "석촌동", "석촌"), ("samjeon", "삼전동", "삼전"),
               ("garak", "가락동", "가락"), ("munjeong", "문정동", "문정"), ("jangji", "장지동", "장지"),
               ("bangyi", "방이동", "방이"), ("ogeum", "오금동", "오금"), ("geoyeo", "거여동", "거여"),
               ("macheon", "마천동", "마천")],
        aliases={},
        zoneSource="서울시 서울플랜+ 도시계획사업 공간정보(OA-22712, 2026.09 배포 SHP) · 공개 경계 없는 최근 선정 구역 4곳(모아타운 2·도심공공주택복합 1·신통기획 재건축 1)은 서울시 선정 공고·국토교통부 공고 기반 참고 원",
    ),
    dict(
        key="gangdong", name="강동구", short="강동", file="gangdong.json",
        sido="서울특별시", sd="11", sggs=["740"], court="서울동부지방법원", courtCode="B000211",
        title="강동구 정비구역 · 경매물건 지도 (전체 · 9개 법정동)",
        manifest_title="강동구 정비구역 · 경매물건 지도",
        judge="seoul_new",
        dongs=[("myeongil", "명일동", "명일"), ("godeok", "고덕동", "고덕"), ("sangil", "상일동", "상일"),
               ("gil", "길동", "길"), ("dunchon", "둔촌동", "둔촌"), ("amsa", "암사동", "암사"),
               ("seongnae", "성내동", "성내"), ("cheonho", "천호동", "천호"), ("gangil", "강일동", "강일")],
        aliases={},
        zoneSource="서울시 서울플랜+ 도시계획사업 공간정보(OA-22712, 2026.09 배포 SHP) · 공개 경계 없는 최근 선정 구역 4곳(신통기획 재개발 2·역세권 장기전세주택 2)은 서울시 선정 공고·정비사업 정보몽땅 기반 참고 원",
    ),
    dict(
        key="dobong", name="도봉구", short="도봉", file="dobong.json",
        sido="서울특별시", sd="11", sggs=["320"], court="서울북부지방법원", courtCode="B000213",
        title="도봉구 정비구역 · 경매물건 지도 (전체 · 4개 법정동)",
        manifest_title="도봉구 정비구역 · 경매물건 지도",
        judge="seoul_new",
        dongs=[("ssangmun", "쌍문동", "쌍문"), ("banghak", "방학동", "방학"),
               ("dobong", "도봉동", "도봉"), ("chang", "창동", "창")],
        aliases={},
        zoneSource="서울시 서울플랜+ 도시계획사업 공간정보(OA-22712, 2026.09 배포 SHP) · 공개 경계 없는 최근 선정 구역 2곳(신통기획 재개발 2)은 서울시 선정 공고 기반 참고 원",
    ),
    dict(
        key="gangbuk", name="강북구", short="강북", file="gangbuk.json",
        sido="서울특별시", sd="11", sggs=["300"], court="서울북부지방법원", courtCode="B000213",
        title="강북구 정비구역 · 경매물건 지도 (전체 · 4개 법정동)",
        manifest_title="강북구 정비구역 · 경매물건 지도",
        judge="seoul_new",
        dongs=[("mia", "미아동", "미아"), ("beon", "번동", "번"),
               ("suyu", "수유동", "수유"), ("ui", "우이동", "우이")],
        aliases={},
        zoneSource="서울시 서울플랜+ 도시계획사업 공간정보(OA-22712, 2026.09 배포 SHP) · 공개 경계 없는 최근 선정 구역 4곳(신통기획 재개발 2·공공재개발 1·모아타운 1)은 서울시 선정 공고·정비사업 정보몽땅 기반 참고 원",
    ),
    dict(
        key="seongbuk", name="성북구", short="성북", file="seongbuk.json",
        sido="서울특별시", sd="11", sggs=["290"], court="서울북부지방법원", courtCode="B000213",
        title="성북구 정비구역 · 경매물건 지도 (전체 · 39개 법정동)",
        manifest_title="성북구 정비구역 · 경매물건 지도",
        judge="seoul_new",
        dongs=[("seongbuk", "성북동", "성북"), ("seongbuk1", "성북동1가", "성북1"),
               ("donam", "돈암동", "돈암"),
               ("dongsomun1", "동소문동1가", "동소문1"), ("dongsomun2", "동소문동2가", "동소문2"),
               ("dongsomun3", "동소문동3가", "동소문3"), ("dongsomun4", "동소문동4가", "동소문4"),
               ("dongsomun5", "동소문동5가", "동소문5"), ("dongsomun6", "동소문동6가", "동소문6"),
               ("dongsomun7", "동소문동7가", "동소문7"),
               ("samseon1", "삼선동1가", "삼선1"), ("samseon2", "삼선동2가", "삼선2"),
               ("samseon3", "삼선동3가", "삼선3"), ("samseon4", "삼선동4가", "삼선4"),
               ("samseon5", "삼선동5가", "삼선5"),
               ("dongseon1", "동선동1가", "동선1"), ("dongseon2", "동선동2가", "동선2"),
               ("dongseon3", "동선동3가", "동선3"), ("dongseon4", "동선동4가", "동선4"),
               ("dongseon5", "동선동5가", "동선5"),
               ("anam1", "안암동1가", "안암1"), ("anam2", "안암동2가", "안암2"),
               ("anam3", "안암동3가", "안암3"), ("anam4", "안암동4가", "안암4"),
               ("anam5", "안암동5가", "안암5"),
               ("bomun1", "보문동1가", "보문1"), ("bomun2", "보문동2가", "보문2"),
               ("bomun3", "보문동3가", "보문3"), ("bomun4", "보문동4가", "보문4"),
               ("bomun5", "보문동5가", "보문5"), ("bomun6", "보문동6가", "보문6"),
               ("bomun7", "보문동7가", "보문7"),
               ("jeongneung", "정릉동", "정릉"), ("gireum", "길음동", "길음"),
               ("jongam", "종암동", "종암"), ("hawolgok", "하월곡동", "하월곡"),
               ("sangwolgok", "상월곡동", "상월곡"), ("jangwi", "장위동", "장위"),
               ("seokgwan", "석관동", "석관")],
        aliases={},
        zoneSource="서울시 서울플랜+ 도시계획사업 공간정보(OA-22712, 2026.09 배포 SHP) · 공개 경계 없는 최근 선정 구역 9곳(모아타운 7·신통기획 재개발 1·도심공공주택복합 1)은 서울시 선정 공고·정비사업 정보몽땅·국토교통부 공고 기반 참고 원",
    ),
]

# ------------------------------------------------------------------ 기하 유틸 (build_*.py 와 동일)
def pip_ring(x, y, ring):
    ins = False
    for i in range(len(ring) - 1):
        x1, y1 = ring[i]
        x2, y2 = ring[i + 1]
        if (y1 > y) != (y2 > y):
            xi = x1 + (y - y1) * (x2 - x1) / (y2 - y1)
            if x < xi:
                ins = not ins
    return ins


def ring_dist_m(x, y, ring):
    k = math.cos(math.radians(y))
    best = 1e9
    for i in range(len(ring) - 1):
        ax = (ring[i][0] - x) * k * 111320.0
        ay = (ring[i][1] - y) * 111320.0
        bx = (ring[i + 1][0] - x) * k * 111320.0
        by = (ring[i + 1][1] - y) * 111320.0
        vx, vy = bx - ax, by - ay
        wx, wy = -ax, -ay
        L2 = vx * vx + vy * vy
        t = 0 if L2 == 0 else max(0, min(1, (wx * vx + wy * vy) / L2))
        best = min(best, math.hypot(ax + t * vx, ay + t * vy))
    return best


def dist_point_m(x, y, x2, y2):
    k = math.cos(math.radians((y + y2) / 2))
    return math.hypot((x2 - x) * k * 111320.0, (y2 - y) * 111320.0)


# ------------------------------------------------------------------ 좌표 변환: EPSG:5186(KGD2002 중부원점 2010) → WGS84
# 법원 xCordi/yCordi 는 기존 빌드처럼 (x-111807, y-297) 보정 후 EPSG:5186 로 해석한다.
_TM_A = 6378137.0
_TM_F = 1 / 298.257222101          # GRS80
_TM_E2 = _TM_F * (2 - _TM_F)
_TM_EP2 = _TM_E2 / (1 - _TM_E2)
_TM_K0 = 1.0
_TM_LAT0 = math.radians(38.0)
_TM_LON0 = math.radians(127.0)
_TM_X0 = 200000.0
_TM_Y0 = 600000.0


def _meridional_arc(phi):
    e2 = _TM_E2
    return _TM_A * (
        (1 - e2 / 4 - 3 * e2 ** 2 / 64 - 5 * e2 ** 3 / 256) * phi
        - (3 * e2 / 8 + 3 * e2 ** 2 / 32 + 45 * e2 ** 3 / 1024) * math.sin(2 * phi)
        + (15 * e2 ** 2 / 256 + 45 * e2 ** 3 / 1024) * math.sin(4 * phi)
        - (35 * e2 ** 3 / 3072) * math.sin(6 * phi)
    )


_TM_M0 = _meridional_arc(_TM_LAT0)


def epsg5186_to_wgs84(x, y):
    """EPSG:5186 (TM) → (lon, lat) 도 단위. pyproj 결과와 1e-10° 이내 일치, 소수 6자리 반올림 시 완전 동일."""
    M = _TM_M0 + (y - _TM_Y0) / _TM_K0
    mu = M / (_TM_A * (1 - _TM_E2 / 4 - 3 * _TM_E2 ** 2 / 64 - 5 * _TM_E2 ** 3 / 256))
    e1 = (1 - math.sqrt(1 - _TM_E2)) / (1 + math.sqrt(1 - _TM_E2))
    p1 = (mu + (3 * e1 / 2 - 27 * e1 ** 3 / 32) * math.sin(2 * mu)
          + (21 * e1 ** 2 / 16 - 55 * e1 ** 4 / 32) * math.sin(4 * mu)
          + (151 * e1 ** 3 / 96) * math.sin(6 * mu)
          + (1097 * e1 ** 4 / 512) * math.sin(8 * mu))
    sp, cp, tp = math.sin(p1), math.cos(p1), math.tan(p1)
    C1 = _TM_EP2 * cp * cp
    T1 = tp * tp
    N1 = _TM_A / math.sqrt(1 - _TM_E2 * sp * sp)
    R1 = _TM_A * (1 - _TM_E2) / (1 - _TM_E2 * sp * sp) ** 1.5
    D = (x - _TM_X0) / (N1 * _TM_K0)
    phi = p1 - (N1 * tp / R1) * (
        D ** 2 / 2 - (5 + 3 * T1 + 10 * C1 - 4 * C1 * C1 - 9 * _TM_EP2) * D ** 4 / 24
        + (61 + 90 * T1 + 298 * C1 + 45 * T1 * T1 - 252 * _TM_EP2 - 3 * C1 * C1) * D ** 6 / 720)
    lam = _TM_LON0 + (D - (1 + 2 * T1 + C1) * D ** 3 / 6
                      + (5 - 2 * C1 + 28 * T1 - 3 * C1 * C1 + 8 * _TM_EP2 + 24 * T1 * T1) * D ** 5 / 120) / cp
    return math.degrees(lam), math.degrees(phi)


def court_xy_to_latlon(xc, yc):
    """법원 xCordi/yCordi → (lat, lon) 소수 6자리. 값이 없거나 0 이면 None."""
    try:
        xi = int(float(xc))
        yi = int(float(yc))
    except Exception:
        return None
    if xi == 0 or yi == 0:
        return None
    lon, lat = epsg5186_to_wgs84(xi - 111807, yi - 297)
    return round(lat, 6), round(lon, 6)


# ------------------------------------------------------------------ HTTP (Nexacro POST)
HTML_HEADERS = {
    "User-Agent": UA,
    "Accept-Language": "ko-KR,ko;q=0.9",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Upgrade-Insecure-Requests": "1",
}
POST_HEADERS = {
    "User-Agent": UA,
    "Accept": "application/json",
    "Accept-Language": "ko-KR,ko;q=0.9",
    "Content-Type": "application/json;charset=UTF-8",
    "Origin": "https://www.courtauction.go.kr",
    "submissionid": "mf_wfm_mainFrame_sbm_selectGdsDtlSrch",
    "sc-userid": "SYSTEM",
    "Sec-Fetch-Dest": "empty",
    "Sec-Fetch-Mode": "cors",
    "Sec-Fetch-Site": "same-origin",
}


class FetchError(Exception):
    pass


class CourtSession:
    """메인 GET → Nexacro 화면 GET(쿠키 발급) 후 searchControllerMain.on 에 JSON POST."""

    def __init__(self, warm_url, label):
        self.warm_url = warm_url
        self.label = label
        self.cj = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cj))
        self.warmed = False
        self.post_count = 0

    def _get(self, url):
        req = urllib.request.Request(url, headers=HTML_HEADERS)
        with self.opener.open(req, timeout=TIMEOUT) as r:
            return r.status, r.read()

    def warm(self):
        self.cj.clear()
        self._get(HOME_URL)
        self._get(self.warm_url)
        self.warmed = True

    def post(self, payload):
        headers = dict(POST_HEADERS)
        headers["Referer"] = self.warm_url
        body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        last_err = None
        for attempt in range(2):          # 1회 재시도
            try:
                if not self.warmed:
                    self.warm()
                    time.sleep(SLEEP_SECONDS)
                req = urllib.request.Request(POST_URL, data=body_bytes, headers=headers, method="POST")
                try:
                    r = self.opener.open(req, timeout=TIMEOUT)
                    status, body = r.status, r.read()
                except urllib.error.HTTPError as e:
                    status, body = e.code, e.read()
                self.post_count += 1
                text = body.decode("utf-8", "ignore")
                j = json.loads(text)
                errs = j.get("errors")
                if status != 200 or j.get("status") != 200 or errs:
                    raise FetchError("HTTP %s / api %s / errors %s" % (status, j.get("status"), str(errs)[:200]))
                d = j.get("data") or {}
                pg = d.get("dma_pageInfo") or {}
                if not str(pg.get("totalCnt", "")).isdigit():
                    raise FetchError("totalCnt 없음: %r" % (pg.get("totalCnt"),))
                return pg, d.get("dlt_srchResult") or []
            except Exception as e:      # noqa: BLE001 - 어떤 실패든 재시도 후 중단
                last_err = e
                self.warmed = False
                if attempt == 0:
                    time.sleep(2.0)
        raise FetchError("%s 요청 실패(재시도 1회 후): %r" % (self.label, last_err))


def make_sched_payload(sd, sgg, d_from, d_to, page, size=PAGE_SIZE):
    """매각예정물건 목록 (PGJ157M00 화면 → PGJ157M01) — courtauction_probe.py 와 동일 형식."""
    return {
        "dma_srchGdsDtlSrchInfo": {
            "statNum": "1", "cortAuctnMbrsId": "", "pgmId": "PGJ157M01", "lafjOrderBy": "",
            "bidDvsCd": "000331", "cortAuctnSrchCondCd": "0004602", "cortStDvs": "2",
            "cortOfcCd": "", "jdbnCd": "", "csNo": "",
            "rprsAdongSdCd": sd, "rprsAdongSggCd": sgg, "rprsAdongEmdCd": "",
            "rdnmSdCd": "", "rdnmSggCd": "", "rdnmNo": "",
            "lclDspslGdsLstUsgCd": "", "mclDspslGdsLstUsgCd": "", "sclDspslGdsLstUsgCd": "",
            "aeeEvlAmtMin": "", "aeeEvlAmtMax": "", "lwsDspslPrcMin": "", "lwsDspslPrcMax": "",
            "lwsDspslPrcRateMin": "", "lwsDspslPrcRateMax": "", "flbdNcntMin": "", "flbdNcntMax": "",
            "objctArDtsMin": "", "objctArDtsMax": "",
            "bidBgngYmd": d_from, "bidEndYmd": d_to,
        },
        "dma_pageInfo": {
            "pageNo": page, "pageSize": size, "bfPageNo": "", "startRowNo": "",
            "totalCnt": "", "totalYn": "Y", "groupTotalCount": "",
        },
    }


def make_detail_payload(sd, sgg, d_from, d_to, page, size=PAGE_SIZE):
    """물건상세검색 (PGJ151F00 화면 → PGJ151F01, 검색조건 0004601) — 매각기일 오늘~+14일."""
    return {
        "dma_pageInfo": {"pageNo": page, "pageSize": size, "bfPageNo": "", "startRowNo": "",
                         "totalCnt": "", "totalYn": "Y", "groupTotalCount": ""},
        "dma_srchGdsDtlSrchInfo": {
            "rletDspslSpcCondCd": "", "bidDvsCd": "000331", "mvprpRletDvsCd": "00031R",
            "cortAuctnSrchCondCd": "0004601",
            "rprsAdongSdCd": sd, "rprsAdongSggCd": sgg, "rprsAdongEmdCd": "",
            "rdnmSdCd": "", "rdnmSggCd": "", "rdnmNo": "",
            "mvprpDspslPlcAdongSdCd": "", "mvprpDspslPlcAdongSggCd": "", "mvprpDspslPlcAdongEmdCd": "",
            "rdDspslPlcAdongSdCd": "", "rdDspslPlcAdongSggCd": "", "rdDspslPlcAdongEmdCd": "",
            "cortOfcCd": "", "jdbnCd": "", "execrOfcDvsCd": "",
            "lclDspslGdsLstUsgCd": "", "mclDspslGdsLstUsgCd": "", "sclDspslGdsLstUsgCd": "",
            "cortAuctnMbrsId": "",
            "aeeEvlAmtMin": "", "aeeEvlAmtMax": "",
            "lwsDspslPrcRateMin": "", "lwsDspslPrcRateMax": "",
            "flbdNcntMin": "", "flbdNcntMax": "", "objctArDtsMin": "", "objctArDtsMax": "",
            "mvprpArtclKndCd": "", "mvprpArtclNm": "", "mvprpAtchmPlcTypCd": "", "notifyLoc": "off",
            "lafjOrderBy": "", "pgmId": "PGJ151F01", "csNo": "", "cortStDvs": "2", "statNum": 1,
            "bidBgngYmd": d_from, "bidEndYmd": d_to,
            "dspslDxdyYmd": "", "fstDspslHm": "", "scndDspslHm": "", "thrdDspslHm": "", "fothDspslHm": "",
            "dspslPlcNm": "", "lwsDspslPrcMin": "", "lwsDspslPrcMax": "",
            "grbxTypCd": "", "gdsVendNm": "", "fuelKndCd": "", "carMdyrMax": "", "carMdyrMin": "",
            "carMdlNm": "", "sideDvsCd": "",
        },
    }


def fetch_window(session, gu, kind, d_from, d_to):
    """한 구(구 안의 모든 시군구 코드)에 대해 기간 구간 전체를 페이지네이션으로 수집."""
    payload_fn = make_sched_payload if kind == "sched" else make_detail_payload
    raw = []
    per_sgg = []
    for sgg in gu["sggs"]:
        total = None
        page = 1
        got = 0
        while True:
            pg, its = session.post(payload_fn(gu["sd"], sgg, d_from, d_to, page))
            t = int(pg["totalCnt"])
            if total is None:
                total = t
            elif t != total:
                total = max(total, t)       # 페이지 수집 중 목록이 바뀐 경우 넉넉한 쪽으로
            raw.extend(its)
            got += len(its)
            if page * PAGE_SIZE >= total or not its:
                break
            page += 1
            time.sleep(SLEEP_SECONDS)
        per_sgg.append(dict(sgg=sgg, total=total, fetched=got))
        time.sleep(SLEEP_SECONDS)
    # 같은 물건이 두 번 들어올 수 있어 (saNo, mokmulSer)로 중복 제거
    seen = set()
    uniq = []
    for it in raw:
        k = (it.get("saNo"), it.get("mokmulSer"))
        if k in seen:
            continue
        seen.add(k)
        uniq.append(it)
    return dict(total=sum(x["total"] for x in per_sgg), fetched=len(uniq), per_sgg=per_sgg, items=uniq)


# ------------------------------------------------------------------ 아이템 변환
def dong_lookup_maps(gu):
    by_name = {}
    for d in gu["dongs"]:
        by_name[d[1]] = d[0]
    for alias, dk in (gu.get("aliases") or {}).items():
        by_name[alias] = dk
    return by_name


def resolve_dong(gu, it, by_name):
    """응답의 hjguDong(물건 소재지 법정동) 우선, 없으면 주소 문자열에서 동 이름 매칭."""
    cand = (it.get("hjguDong") or "").strip()
    if cand in by_name:
        return by_name[cand]
    text = (it.get("printSt") or "")
    for name in sorted(by_name.keys(), key=len, reverse=True):
        if name in text:
            return by_name[name]
    return None


def in_gu_address(gu, it):
    """사용본거지(시군구)·주소 문자열이 이 구와 전혀 무관한 타 구 물건이면 False."""
    sigu = (it.get("hjguSigu") or "").strip()
    if sigu and gu["name"] not in sigu and gu["name"] not in (it.get("printSt") or ""):
        return False
    return True


def is_vehicle(it):
    """자동차·중기 등 동산 물건 — 기존 지도(양천·강서·부천 빌드)에서도 제외했던 기준."""
    usg = it.get("dspslUsgNm") or ""
    return str(it.get("mokGbncd") or "") == "04" or "자동차" in usg


def kakao_geocode(addr, rest_key):
    """(선택) 카카오 주소검색 — 환경변수 KAKAO_REST_API_KEY 가 있을 때만. (lat, lon) 또는 None."""
    if not rest_key or not addr:
        return None
    url = "https://dapi.kakao.com/v2/local/search/address.json?" + urllib.parse.urlencode({"query": addr})
    req = urllib.request.Request(url, headers={"Authorization": "KakaoAK " + rest_key, "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            j = json.loads(r.read().decode("utf-8", "ignore"))
        docs = j.get("documents") or []
        if docs:
            return round(float(docs[0]["y"]), 6), round(float(docs[0]["x"]), 6)
    except Exception:  # noqa: BLE001 - 보강 실패는 치명적이지 않음
        return None
    return None


def build_items(gu, raw_sched, raw_detail, old_items, rest_key=None):
    """원시 응답 → items 스키마(기존 build_*.py 와 동일 필드) + 좌표 캐시 재사용."""
    by_name = dong_lookup_maps(gu)
    old_by_key = {}
    for o in old_items:
        old_by_key[(o.get("saNo"), int(o.get("mokmulSer") or 0))] = o

    items = []
    skipped = []
    needs = []
    stat = dict(kept=0, epsg=0, kakao=0, centroid=0, cache=0)
    seen = set()

    for src, arr in (("sched", raw_sched), ("detail", raw_detail)):
        for it in arr:
            try:
                mok = int(it.get("mokmulSer") or 0)
            except Exception:
                mok = 0
            key = (it.get("saNo"), mok)
            if key in seen:
                continue
            seen.add(key)

            if is_vehicle(it):
                skipped.append(dict(src=src, srnSaNo=it.get("srnSaNo"), mokmulSer=mok,
                                    usg=it.get("dspslUsgNm"), hjguDong=it.get("hjguDong"),
                                    addr=(it.get("printSt") or "")[:90], reason="차량(자동차) 물건 — 기존 지도 제외 기준"))
                continue
            if not in_gu_address(gu, it):
                skipped.append(dict(src=src, srnSaNo=it.get("srnSaNo"), mokmulSer=mok,
                                    hjguSido=it.get("hjguSido"), hjguSigu=it.get("hjguSigu"),
                                    hjguDong=it.get("hjguDong"), addr=(it.get("printSt") or "")[:90],
                                    reason="다른 시군구 물건"))
                continue
            dk = resolve_dong(gu, it, by_name)
            if dk is None:
                skipped.append(dict(src=src, srnSaNo=it.get("srnSaNo"), mokmulSer=mok,
                                    hjguDong=it.get("hjguDong"), addr=(it.get("printSt") or "")[:90],
                                    reason="법정동 매칭 실패"))
                continue
            dong_name = next(d[1] for d in gu["dongs"] if d[0] == dk)

            old = old_by_key.get(key)
            lat = lon = None
            if old is not None and old.get("lat") is not None and old.get("lon") is not None:
                lat, lon = old["lat"], old["lon"]
                stat["cache"] += 1
                stat["kept"] += 1
            else:
                ll = court_xy_to_latlon(it.get("xCordi"), it.get("yCordi"))
                if ll is not None:
                    lat, lon = ll
                    stat["epsg"] += 1
                else:
                    kg = kakao_geocode((it.get("printSt") or "").strip(), rest_key)
                    if kg is not None:
                        lat, lon = kg
                        stat["kakao"] += 1

            print_cs = (it.get("printCsNo") or "")
            cs = print_cs.replace("<br/>", " ").strip()
            rec = dict(
                id=0,
                saNo=it.get("saNo") or "",
                srnSaNo=it.get("srnSaNo") or "",
                caseDisp=(it.get("srnSaNo") or "") + (" 등" if print_cs.count("<br/>") >= 2 else ""),
                printCsNo=cs,
                mokmulSer=mok,
                court=gu["court"],
                courtCode=it.get("boCd") or gu["courtCode"],
                usg=it.get("dspslUsgNm") or "",
                addr=(it.get("printSt") or "").strip(),
                lotno=it.get("daepyoLotno") or "",
                bldNm=(it.get("buldNm") or "").strip(),
                bldList=(it.get("buldList") or "").strip(),
                pjb=(it.get("pjbBuldList") or "").replace("\n", " ").replace("\r", " ").strip(),
                gameval=it.get("gamevalAmt") or "",
                minPrice=it.get("notifyMinmaePrice1") or "",
                rate=it.get("notifyMinmaePriceRate1") or "",
                yuchal=it.get("yuchalCnt") or "",
                maeGiil=it.get("maeGiil") or "",
                maeHh=it.get("maeHh1") or "",
                maePlace=(it.get("maePlace") or "").strip(),
                mulStatcd=it.get("mulStatcd") or "",
                mulBigo=(it.get("mulBigo") or "").strip(),
                lat=lat, lon=lon,
            )
            if old is not None:
                if "geoLat" in old and "geoLon" in old:
                    rec["geoLat"] = old["geoLat"]
                    rec["geoLon"] = old["geoLon"]
                if old.get("dongKey") == dk and "src14" in old and old.get("src14"):
                    rec["src14"] = True
            rec["gu"] = gu["name"]
            rec["dong"] = dong_name
            rec["dongKey"] = dk
            if src == "detail":
                rec["src14"] = True
            # 실전 낙찰용 키워드 태그 (매칭된 물건에만 선택 필드로 기록)
            tags, snippet = tag_special(rec["mulBigo"])
            if tags:
                rec["specialTags"] = tags
                rec["bigoSnippet"] = snippet
            if lat is None or lon is None:
                rec["needsGeocode"] = True
                needs.append(rec)
            items.append(rec)

    # 좌표가 비어 있는 물건(법원 좌표 0·주소검색 실패): 같은 동의 정상 좌표 평균에 임시 배치
    if needs:
        centers = {}
        for it in items:
            if it.get("needsGeocode"):
                continue
            centers.setdefault(it["dongKey"], []).append((it["lat"], it["lon"]))
        allpts = [(it["lat"], it["lon"]) for it in items if not it.get("needsGeocode")]
        for it in needs:
            pts = centers.get(it["dongKey"]) or allpts
            if pts:
                it["lat"] = round(sum(p[0] for p in pts) / len(pts), 6)
                it["lon"] = round(sum(p[1] for p in pts) / len(pts), 6)
                stat["centroid"] += 1
            else:
                it["lat"] = 0.0
                it["lon"] = 0.0

    items.sort(key=lambda r: (r["maeGiil"], r["saNo"], r["mokmulSer"]))
    for i, it in enumerate(items, start=1):
        it["id"] = i
    stat["old_kept"] = len(items) - stat["epsg"] - stat["kakao"] - stat["centroid"]
    return items, skipped, needs, stat


# ------------------------------------------------------------------ 판정 (기존 빌드 로직 그대로)
def _zone_hits(lon, lat, zones):
    """zones 각각에 대해 (안에 있으면 True, 최소 경계 거리) — 목록 순서 유지."""
    out = []
    for z in zones:
        inside = False
        dmin = 1e9
        for p in z.get("polys") or []:
            if pip_ring(lon, lat, p):
                inside = True
            dd = ring_dist_m(lon, lat, p)
            if dd < dmin:
                dmin = dd
        out.append((inside, dmin))
    return out


def _ref_judge(lon, lat, ref_zones):
    rin, rnr = [], []
    for z in ref_zones:
        cx, cy, r = z["refCircle"]
        dd = dist_point_m(lon, lat, cx, cy)
        if dd <= r:
            rin.append(z["id"])
        elif dd - r <= REF_NEAR_METERS:
            rnr.append(z["id"])
    return rin, rnr


def judge_yangcheon(items, yc_pub, yc_ref, prev_zone=None):
    """양천구 기존 로직: 자기 구 공개 경계 구역으로만 판정, 참고 원은 자기 구 것만."""
    prev_zone = prev_zone or {}
    for it in items:
        lon, lat = it["lon"], it["lat"]
        ev = _zone_hits(lon, lat, yc_pub)
        hits = [(z, d) for z, (ins, d) in zip(yc_pub, ev) if ins]
        nearest_z, nearest_d = None, None
        for z, (ins, d) in zip(yc_pub, ev):
            if nearest_d is None or d < nearest_d:
                nearest_z, nearest_d = z, d
        if hits:
            hit_ids = [h[0]["id"] for h in hits]
            pz = prev_zone.get((it["saNo"], it["mokmulSer"]))
            if pz in hit_ids:
                zid = pz
                zd = dict((h[0]["id"], h[1]) for h in hits)[zid]
            else:
                zid, zd = hits[0][0]["id"], hits[0][1]
            it["status"] = "inside"
            it["zoneId"] = zid
            it["zoneDepth"] = round(zd, 1)
        else:
            it["status"] = "near" if nearest_d <= NEAR_METERS else "outside"
            it["zoneId"] = None
            it["zoneDepth"] = None
        it["nearId"] = nearest_z["id"]
        it["nearDist"] = round(nearest_d, 1)
        it["refIn"], it["refNear"] = _ref_judge(lon, lat, yc_ref)


def judge_gangseo(items, gs_pub, yc_pub, gs_ref):
    """강서구 기존 로직(build_gangseo_full13): 강서 공개 경계 + 양천 공개 경계(교차 표시)."""
    for it in items:
        lon, lat = it["lon"], it["lat"]
        hits = []
        nearest = None          # (src, zone, dist)
        yc_hit = False
        yc_min = 1e9
        for z, (ins, d) in zip(gs_pub, _zone_hits(lon, lat, gs_pub)):
            if ins:
                hits.append(("gs", z, d))
            if nearest is None or d < nearest[2]:
                nearest = ("gs", z, d)
        for z, (ins, d) in zip(yc_pub, _zone_hits(lon, lat, yc_pub)):
            if ins:
                hits.append(("yc", z, d))
                yc_hit = True
            if d < yc_min:
                yc_min = d
            if nearest is None or d < nearest[2]:
                nearest = ("yc", z, d)
        nsrc, nz, nd = nearest
        it["nearDist"] = round(nd, 1)
        if nsrc == "gs":
            it["nearId"] = nz["id"]        # 기존 빌드와 동일: 상태와 무관하게 최근접 구역 id 기록
            it.pop("nearCross", None)
        else:
            it["nearId"] = None
            it["nearCross"] = dict(guKey="yangcheon", zoneId=nz["id"])
        if hits:
            src0, z0, d0 = hits[0]
            it["status"] = "inside"
            it["zoneDepth"] = round(d0, 1)
            if src0 == "gs":
                it["zoneId"] = z0["id"]
                it.pop("zoneCross", None)
            else:
                it["zoneId"] = None
                it["zoneCross"] = dict(guKey="yangcheon", zoneId=z0["id"])
        else:
            it["status"] = "near" if nd <= NEAR_METERS else "outside"
            it["zoneId"] = None
            it["zoneDepth"] = None
            it.pop("zoneCross", None)
        it["refIn"], it["refNear"] = _ref_judge(lon, lat, gs_ref)
        it["_ycHit"] = yc_hit
        it["_ycMin"] = yc_min


def judge_bucheon(items, pub, bc_ref):
    """부천 기존 로직(apply_vworld_polys): 강서·양천·부천 공개 경계 전체로 판정(교차 표시), 참고 원은 부천 것만."""
    for it in items:
        lon, lat = it["lon"], it["lat"]
        it.pop("zoneCross", None)
        it.pop("nearCross", None)
        ev = _zone_hits(lon, lat, pub)
        hits = [(z, d) for z, (ins, d) in zip(pub, ev) if ins]
        nearest_z, nearest_d = None, None
        for z, (ins, d) in zip(pub, ev):
            if nearest_d is None or d < nearest_d:
                nearest_z, nearest_d = z, d
        if hits:
            hz, hd = hits[0]
            it["status"] = "inside"
            it["zoneDepth"] = round(hd, 1)
            if hz["guKey"] == "bucheon":
                it["zoneId"] = hz["id"]
            else:
                it["zoneId"] = None
                it["zoneCross"] = dict(guKey=hz["guKey"], zoneId=hz["id"])
        else:
            it["status"] = "near" if nearest_d <= NEAR_METERS else "outside"
            it["zoneId"] = None
            it["zoneDepth"] = None
        if nearest_z["guKey"] == "bucheon":
            it["nearId"] = nearest_z["id"]
        else:
            it["nearId"] = None
            if nearest_d <= NEAR_METERS or it["status"] != "inside":
                it["nearCross"] = dict(guKey=nearest_z["guKey"], zoneId=nearest_z["id"])
        it["nearDist"] = round(nearest_d, 1)
        it["refIn"], it["refNear"] = _ref_judge(lon, lat, bc_ref)
        if it["status"] != "near":
            it.pop("nearCross", None)


def judge_seoul_new(items, gu_key, pub, ref_zones):
    """은평·서대문·마포·영등포·구로·금천·동작·관악·서초: 서울 11개 구(양천·강서·은평·서대문·마포·영등포·구로·금천·동작·관악·서초) 공개 경계 전체로 판정(타 구 구역은 교차 표시), 참고 원은 자기 구 것만."""
    for it in items:
        lon, lat = it["lon"], it["lat"]
        it.pop("zoneCross", None)
        it.pop("nearCross", None)
        ev = _zone_hits(lon, lat, pub)
        hits = [(z, d) for z, (ins, d) in zip(pub, ev) if ins]
        nearest_z, nearest_d = None, None
        for z, (ins, d) in zip(pub, ev):
            if nearest_d is None or d < nearest_d:
                nearest_z, nearest_d = z, d
        if hits:
            hz, hd = hits[0]
            it["status"] = "inside"
            it["zoneDepth"] = round(hd, 1)
            if hz["guKey"] == gu_key:
                it["zoneId"] = hz["id"]
            else:
                it["zoneId"] = None
                it["zoneCross"] = dict(guKey=hz["guKey"], zoneId=hz["id"])
        else:
            it["status"] = "near" if nearest_d <= NEAR_METERS else "outside"
            it["zoneId"] = None
            it["zoneDepth"] = None
        if nearest_z is not None:
            it["nearDist"] = round(nearest_d, 1)
            if nearest_z["guKey"] == gu_key:
                it["nearId"] = nearest_z["id"]
            else:
                it["nearId"] = None
                if it["status"] == "near":
                    it["nearCross"] = dict(guKey=nearest_z["guKey"], zoneId=nearest_z["id"])
        it["refIn"], it["refNear"] = _ref_judge(lon, lat, ref_zones)


def build_groups(items):
    groups = []
    gmap = {}
    for it in items:
        k = (it["lat"], it["lon"])
        if k not in gmap:
            g = dict(id=len(groups) + 1, lat=it["lat"], lon=it["lon"], items=[])
            groups.append(g)
            gmap[k] = g
        gmap[k]["items"].append(it["id"])
    byid = {it["id"]: it for it in items}
    for g in groups:
        first = byid[g["items"][0]]
        g["status"] = first["status"]
        g["zoneId"] = first["zoneId"]
        g["nearId"] = first["nearId"]
        g["nearDist"] = first["nearDist"]
        if first.get("zoneCross"):
            g["zoneCross"] = first["zoneCross"]
        if first.get("nearCross"):
            g["nearCross"] = first["nearCross"]
    return groups


def stat_meta(lst):
    return dict(
        total=len(lst),
        inside=sum(1 for x in lst if x["status"] == "inside"),
        near=sum(1 for x in lst if x["status"] == "near"),
        outside=sum(1 for x in lst if x["status"] == "outside"),
        cases=len(set(x["saNo"] for x in lst)),
        insideCases=len(set(x["saNo"] for x in lst if x["status"] == "inside")),
    )


def view_of(dk, dname, items, zones, fallback, gu_key):
    """manifest 의 동별 view(남서/북동 경계) — 구별 기존 빌드와 같은 방식, 계산할 것이 없으면 기존 manifest 값 유지."""
    lons, lats = [], []
    for x in items:
        if x["dongKey"] == dk:
            lons.append(x["lon"])
            lats.append(x["lat"])
    if gu_key == "yangcheon":
        # build_data.py: 양천은 물건 좌표만으로(0.03 여유)
        margin = 0.03
    elif gu_key in ("gangseo", "eunpyeong", "seodaemun", "mapo", "yeongdeungpo", "guro", "geumcheon", "dongjak", "gwanak", "seocho", "gangnam", "songpa", "gangdong", "dobong", "gangbuk", "seongbuk"):
        # build_gangseo_full13.py: dongKeys 에 속한 구역(참고 원·폴리곤)까지(0.04 여유)
        margin = 0.04
        for z in zones:
            if dk not in (z.get("dongKeys") or []):
                continue
            rc = z.get("refCircle")
            if z.get("ref") and rc:
                dl = rc[2] / (111320.0 * math.cos(math.radians(rc[1])))
                dt = rc[2] / 111320.0
                lons += [rc[0] - dl, rc[0] + dl]
                lats += [rc[1] - dt, rc[1] + dt]
            for poly in z.get("polys") or []:
                for p in poly:
                    lons.append(p[0])
                    lats.append(p[1])
    else:
        # build_bucheon_items.py: 그 동의 참고 원(refCircle)까지(0.04 여유)
        margin = 0.04
        for z in zones:
            rc = z.get("refCircle")
            if z.get("dong") == dname and rc:
                dl = rc[2] / (111320.0 * math.cos(math.radians(rc[1])))
                dt = rc[2] / 111320.0
                lons += [rc[0] - dl, rc[0] + dl]
                lats += [rc[1] - dt, rc[1] + dt]
    if not lons or not lats:
        return fallback
    w, e = min(lons), max(lons)
    s, n = min(lats), max(lats)
    dx = (e - w) * margin
    dy = (n - s) * margin
    return dict(sw=[round(s - dy, 6), round(w - dx, 6)], ne=[round(n + dy, 6), round(e + dx, 6)])


# ------------------------------------------------------------------ 구별 데이터 조립
def build_gu_data(gu, old_data, zones_by_gu, man_gu, today, raw_sched, raw_detail, rest_key, d_from, d_to, d_to14):
    zones = copy.deepcopy(old_data["zones"])       # 정비구역은 100% 보존
    gu_key = gu["key"]

    # 판정 기준(공개 경계)은 기존 데이터의 zones 그대로
    def pub(zs):
        return [z for z in zs if z.get("isPublicBoundary") and z.get("polys")]

    yc_pub = [z for z in pub(zones_by_gu["yangcheon"]) if True]
    gs_pub = pub(zones_by_gu["gangseo"])
    bc_pub = pub(zones_by_gu["bucheon"])

    # pub 항목에 guKey 를 보장(부천 판정의 교차 표시에 필요)
    def with_gu(zs, gk):
        out = []
        for z in zs:
            zz = dict(z)
            zz["guKey"] = gk
            out.append(zz)
        return out

    items, skipped, needs, stat = build_items(gu, raw_sched["items"], raw_detail["items"],
                                               old_data["items"], rest_key)

    prev_zone = {}
    for o in old_data["items"]:
        if o.get("zoneId") is not None:
            prev_zone[(o.get("saNo"), int(o.get("mokmulSer") or 0))] = o["zoneId"]

    if gu["judge"] == "yangcheon":
        yc_ref = [z for z in zones_by_gu["yangcheon"] if z.get("ref")]
        judge_yangcheon(items, with_gu(yc_pub, "yangcheon"), yc_ref, prev_zone)
    elif gu["judge"] == "gangseo":
        gs_ref = [z for z in zones_by_gu["gangseo"] if z.get("ref")]
        judge_gangseo(items, with_gu(gs_pub, "gangseo"), with_gu(yc_pub, "yangcheon"), gs_ref)
    elif gu["judge"] == "seoul_new":
        pub_all = []
        for gk2 in ("yangcheon", "gangseo", "eunpyeong", "seodaemun", "mapo", "yeongdeungpo", "guro", "geumcheon", "dongjak", "gwanak", "seocho", "gangnam", "songpa", "gangdong", "dobong", "gangbuk", "seongbuk"):
            if gk2 in zones_by_gu:
                pub_all += with_gu(pub(zones_by_gu[gk2]), gk2)
        own_ref = [z for z in zones_by_gu[gu_key] if z.get("ref")]
        judge_seoul_new(items, gu_key, pub_all, own_ref)
    else:  # bucheon
        pub_all = with_gu(gs_pub, "gangseo") + with_gu(yc_pub, "yangcheon") + with_gu(bc_pub, "bucheon")
        bc_ref = [z for z in zones_by_gu["bucheon"] if z.get("ref")]
        judge_bucheon(items, pub_all, bc_ref)

    groups = build_groups(items)

    # ---- meta
    meta = stat_meta(items)
    zones_public = sum(1 for z in zones if z.get("isPublicBoundary"))
    zones_ref = sum(1 for z in zones if z.get("ref"))
    n14 = sum(1 for it in items if it.get("src14"))
    nsched = len(items) - n14
    w_from = d_from.strftime("%Y-%m-%d")
    w_to = d_to.strftime("%Y-%m-%d")
    w_today = today.strftime("%Y-%m-%d")
    w14 = d_to14.strftime("%Y-%m-%d")
    if gu_key in ("bucheon", "eunpyeong", "seodaemun", "mapo", "yeongdeungpo", "guro", "geumcheon", "dongjak", "gwanak", "seocho", "gangnam", "songpa", "gangdong", "dobong", "gangbuk", "seongbuk"):
        sched_dates = sorted(it["maeGiil"] for it in items if not it.get("src14") and len(it.get("maeGiil") or "") == 8)
        rng = ""
        if sched_dates:
            gmin, gmax = sched_dates[0], sched_dates[-1]
            rng = "; 실제 매각기일 %s-%s-%s~%s-%s" % (gmin[:4], gmin[4:6], gmin[6:8], gmax[4:6], gmax[6:8])
        window = ("%s ~ %s (매각예정물건 — 물건상세검색 오늘~+14일 %d건 + 매각예정물건목록 오늘+15일~+60일 %d건)"
                  % (w_today, w_to, n14, nsched))
        window2 = ("날짜 구간: %s ~ %s (물건상세검색, 오늘~+14일: %d건) · %s ~ %s (매각예정물건, 오늘+15일~+60일: %d건%s)"
                   % (w_today, w14, n14, w_from, w_to, nsched, rng))
    else:
        window = "%s ~ %s (매각예정물건, 예정매각기일 오늘+15일~+60일)" % (w_from, w_to)
        window2 = "%s ~ %s (물건상세검색, 오늘~+14일: %d건)" % (w_today, w14, n14)

    meta.update(dict(
        title=gu["title"],
        date=today.strftime("%Y-%m-%d"),
        source=SRC_NOTE,
        window=window,
        window2=window2,
        zones=len(zones),
        zonesPublic=zones_public,
        zonesRef=zones_ref,
        refIn=sum(1 for x in items if x["refIn"]),
        refNear=sum(1 for x in items if x["refNear"]),
        dongs={},
    ))

    if gu_key == "gangseo":
        cross_in = 0
        cross_near = 0
        for it in items:
            yc_hit = it.pop("_ycHit", False)
            yc_min = it.pop("_ycMin", 1e9)
            if yc_hit:
                cross_in += 1
            elif yc_min <= NEAR_METERS:
                cross_near += 1
        meta["crossIn"] = cross_in
        meta["crossNear"] = cross_near
        meta["dongsCount"] = len(gu["dongs"])
    elif gu_key == "bucheon":
        meta["crossIn"] = sum(1 for x in items if x["status"] == "inside" and x.get("zoneCross"))
        meta["crossNear"] = sum(1 for x in items if x["status"] == "near" and x.get("nearCross"))
        meta["dongsCount"] = len(gu["dongs"])
        meta["zoneSource"] = gu.get("zoneSource", "")
        if gu_key == "bucheon":
            meta["boundaryNote"] = (
            "부천시 정비구역 %d곳 중 공개 경계가 확인된 %d곳은 국토교통부 브이월드 연속주제 정비구역(LSMD_CONT_UD602, 2026.12 기준 · 라이선스 CC BY-NC-ND) "
            "실제 구역 경계(polys, isPublicBoundary=true)로 표시하고 경매물건 구역 안/인접 판정에 반영 · "
            "나머지 %d곳은 공개 경계 미확보로 부천시 정비사업 통합 홈페이지 표로보기·고시 기반 위치 참고 원(공식 경계 아님, 판정 제외)"
            % (len(zones), zones_public, zones_ref)
        )
    elif gu_key in ("eunpyeong", "seodaemun", "mapo", "yeongdeungpo", "guro", "geumcheon", "dongjak", "gwanak", "seocho", "gangnam", "songpa", "gangdong", "dobong", "gangbuk", "seongbuk"):
        meta["crossIn"] = sum(1 for x in items if x["status"] == "inside" and x.get("zoneCross"))
        meta["crossNear"] = sum(1 for x in items if x["status"] == "near" and x.get("nearCross"))
        meta["dongsCount"] = len(gu["dongs"])
        meta["zoneSource"] = gu.get("zoneSource", "")
        meta["boundaryNote"] = (
            "서울시 서울플랜+ 도시계획사업 공간정보(OA-22712, 2026.09 배포 SHP)에서 추출한 실제 정비구역 경계 %d곳(polys, isPublicBoundary=true)을 표시하고 "
            "경매물건 구역 안/경계 60m 인접 판정에 반영(서울 17개 구 공개 경계 전체 교차 판정) · "
            "공개 경계가 없는 최근 선정 구역(신통기획 후보지·모아타운·재건축·도심복합 등) %d곳은 서울시 선정 공고·정보몽땅·국토부 공고 기반 위치 참고 원(공식 경계 아님, 판정 제외)"
            % (zones_public, zones_ref)
        )

    for d in gu["dongs"]:
        dk, dname, short = d[0], d[1], d[2]
        lst = [x for x in items if x["dongKey"] == dk]
        st = stat_meta(lst)
        if gu_key == "yangcheon":
            # build_data.py 와 동일: dongKeys 에 속하면 그 동 구역으로 센다(신정1-3 교차 구역 포함)
            zs = [z for z in zones if dk in (z.get("dongKeys") or [])]
        else:
            zs = [z for z in zones if z["dong"] == dname]
        st["dong"] = dname
        st["short"] = short
        if gu_key == "bucheon":
            st["bcGu"] = d[3]
        st.update(dict(
            zones=len(zs),
            zonesPublic=sum(1 for z in zs if z.get("isPublicBoundary")),
            zonesRef=sum(1 for z in zs if z.get("ref")),
        ))
        if gu_key in ("gangseo", "bucheon"):
            st["zonesCross"] = len([z for z in zones if dk in (z.get("dongKeys") or []) and z["dong"] != dname])
        if gu_key == "bucheon":
            st["refIn"] = sum(1 for x in lst if x["refIn"])
            st["refNear"] = sum(1 for x in lst if x["refNear"])
        meta["dongs"][dk] = st

    D = dict(gu=gu["name"], guKey=gu_key, asOf=today.strftime("%Y-%m-%d"),
             meta=meta, zones=zones, items=items, groups=groups)

    # ---- manifest 구 항목
    old_views = {}
    if man_gu:
        old_views = {d["key"]: d.get("view") for d in man_gu.get("dongs", [])}
    man_dongs = []
    for d in gu["dongs"]:
        dk, dname, short = d[0], d[1], d[2]
        entry = dict(key=dk, name=dname, short=short)
        if gu_key == "bucheon":
            entry["bcGu"] = d[3]
        # 동 선택 시 기본 지도 범위(view): 기존 manifest 값을 그대로 유지(없을 때만 계산)
        entry["view"] = old_views.get(dk) or view_of(dk, dname, items, zones, None, gu_key)
        man_dongs.append(entry)

    by_dong = {}
    for d in gu["dongs"]:
        dk = d[0]
        st = meta["dongs"][dk]
        if gu_key == "yangcheon":
            by_dong[dk] = {k: st[k] for k in ("dong", "short", "total", "inside", "near", "outside", "cases",
                                               "zones", "zonesPublic", "zonesRef")}
        elif gu_key == "gangseo":
            by_dong[dk] = {k: st[k] for k in ("dong", "short", "total", "inside", "near", "outside", "cases",
                                               "zones", "zonesPublic", "zonesRef", "zonesCross")}
        elif gu_key == "bucheon":
            by_dong[dk] = {k: st[k] for k in ("dong", "short", "bcGu", "total", "inside", "near", "outside", "cases",
                                               "zones", "zonesPublic", "zonesRef", "zonesCross")}
        else:
            by_dong[dk] = {k: st[k] for k in ("dong", "short", "total", "inside", "near", "outside", "cases",
                                               "zones", "zonesPublic", "zonesRef")}

    man_gu_new = dict(key=gu_key, name=gu["name"], short=gu["short"])
    if gu.get("region"):
        man_gu_new["region"] = gu["region"]
    man_gu_new.update(dict(
        file="data/" + gu["file"],
        title=gu["manifest_title"],
        asOf=today.strftime("%Y-%m-%d"),
        source=SRC_NOTE,
        window=window,
        window2=window2,
        dongs=man_dongs,
        stats=dict(items=meta["total"], cases=meta["cases"], inside=meta["inside"], near=meta["near"],
                   outside=meta["outside"], insideCases=meta["insideCases"], zones=meta["zones"],
                   zonesPublic=meta["zonesPublic"], zonesRef=meta["zonesRef"], byDong=by_dong),
    ))

    # ---- 키워드 태그 집계 (HUG · 대항력포기 · 대위변제 등)
    tag_counts = {}
    tagged_n = 0
    tag_samples = []
    for it in items:
        ts = it.get("specialTags")
        if not ts:
            continue
        tagged_n += 1
        for t in ts:
            tag_counts[t] = tag_counts.get(t, 0) + 1
        if len(tag_samples) < 8:
            tag_samples.append(dict(saNo=it["saNo"], mokmulSer=it["mokmulSer"], srnSaNo=it["srnSaNo"], dongKey=it["dongKey"],
                                    maeGiil=it["maeGiil"], minPrice=it["minPrice"], status=it["status"],
                                    specialTags=ts, bigoSnippet=it.get("bigoSnippet")))

    return D, man_gu_new, dict(skipped=skipped, needs=[dict(saNo=n["saNo"], srnSaNo=n["srnSaNo"], mokmulSer=n["mokmulSer"],
                                                                dongKey=n["dongKey"], addr=n["addr"][:90]) for n in needs],
                                coord_stat=stat, n14=n14, nsched=nsched, tagged=tagged_n, tag_counts=tag_counts,
                                tag_samples=tag_samples)


# ------------------------------------------------------------------ 기존 데이터로 판정 로직만 검증 (--self-check)
def self_check(zones_by_gu):
    result = {}
    for gu in GUS:
        gk = gu["key"]
        D = json.load(open(os.path.join(DATA_DIR, gu["file"]), encoding="utf-8"))
        items = copy.deepcopy(D["items"])
        orig = D["items"]
        zones_by = zones_by_gu

        def pub(zs):
            out = []
            for z in zs:
                if z.get("isPublicBoundary") and z.get("polys"):
                    zz = dict(z)
                    zz["guKey"] = z.get("guKey")
                    out.append(zz)
            return out

        if gk == "yangcheon":
            judge_yangcheon(items, pub(zones_by["yangcheon"]),
                            [z for z in zones_by["yangcheon"] if z.get("ref")],
                            prev_zone={(o["saNo"], int(o["mokmulSer"])): o["zoneId"] for o in orig if o.get("zoneId") is not None})
        elif gk == "gangseo":
            judge_gangseo(items, pub(zones_by["gangseo"]), pub(zones_by["yangcheon"]),
                          [z for z in zones_by["gangseo"] if z.get("ref")])
        elif gk in ("eunpyeong", "seodaemun", "mapo", "yeongdeungpo", "guro", "geumcheon", "dongjak", "gwanak", "seocho", "gangnam", "songpa", "gangdong", "dobong", "gangbuk", "seongbuk"):
            pub_all = []
            for gk2 in ("yangcheon", "gangseo", "eunpyeong", "seodaemun", "mapo", "yeongdeungpo", "guro", "geumcheon", "dongjak", "gwanak", "seocho", "gangnam", "songpa", "gangdong", "dobong", "gangbuk", "seongbuk"):
                for z in zones_by.get(gk2, []):
                    if z.get("isPublicBoundary") and z.get("polys"):
                        zz = dict(z)
                        zz["guKey"] = gk2
                        pub_all.append(zz)
            judge_seoul_new(items, gk, pub_all, [z for z in zones_by[gk] if z.get("ref")])
        else:
            judge_bucheon(items, pub(zones_by["gangseo"]) + pub(zones_by["yangcheon"]) + pub(zones_by["bucheon"]),
                          [z for z in zones_by["bucheon"] if z.get("ref")])

        mism = 0
        samples = []
        for a, b in zip(orig, items):
            bad = {}
            for k in ("status", "zoneId", "zoneDepth", "nearId", "nearDist", "refIn", "refNear"):
                if a.get(k) != b.get(k):
                    bad[k] = (a.get(k), b.get(k))
            for k in ("zoneCross", "nearCross"):
                if (a.get(k) or None) != (b.get(k) or None):
                    bad[k] = (a.get(k), b.get(k))
            if bad:
                mism += 1
                if len(samples) < 5:
                    samples.append(dict(id=a.get("id"), srnSaNo=a.get("srnSaNo"), diff=bad))
        result[gk] = dict(items=len(orig), mismatches=mism, samples=samples)
    return result


# ------------------------------------------------------------------ 메인
def parse_args(argv):
    args = dict(dry_run=False, only=None, out_dir=None, report=None, self_check=False)
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--dry-run":
            args["dry_run"] = True
        elif a == "--self-check":
            args["self_check"] = True
        elif a == "--only" and i + 1 < len(argv):
            args["only"] = [x.strip() for x in argv[i + 1].split(",") if x.strip()]
            i += 1
        elif a == "--out-dir" and i + 1 < len(argv):
            args["out_dir"] = argv[i + 1]
            i += 1
        elif a == "--report" and i + 1 < len(argv):
            args["report"] = argv[i + 1]
            i += 1
        elif a in ("-h", "--help"):
            print(__doc__)
            raise SystemExit(0)
        else:
            print("알 수 없는 인자:", a)
            raise SystemExit(2)
        i += 1
    return args


def dump_json(path, obj, pretty=False):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        if pretty:
            json.dump(obj, f, ensure_ascii=False, indent=2)
        else:
            json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def emit_summary(lines, report):
    """표준출력 + GITHUB_STEP_SUMMARY + --report 파일."""
    text = "\n".join(lines)
    print(text, flush=True)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        try:
            with open(summary_path, "a", encoding="utf-8") as f:
                f.write("## 경매지도 자동 갱신 결과\n\n```\n" + text + "\n```\n")
        except Exception:  # noqa: BLE001
            pass
    if report.get("report_path"):
        with open(report["report_path"], "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=1)


def main(argv):
    args = parse_args(argv)
    today = datetime.now(KST).date()
    d_from = today + timedelta(days=15)
    d_to = today + timedelta(days=60)
    d_to14 = today + timedelta(days=14)

    # ---- 기존 데이터 로드
    old = {}
    for gu in GUS:
        old[gu["key"]] = json.load(open(os.path.join(DATA_DIR, gu["file"]), encoding="utf-8"))
    manifest = json.load(open(MANIFEST_PATH, encoding="utf-8"))
    man_by_key = {g["key"]: g for g in manifest.get("gus", [])}
    zones_by_gu = {gu["key"]: old[gu["key"]]["zones"] for gu in GUS}

    if args["self_check"]:
        res = self_check(zones_by_gu)
        lines = ["== self-check (기존 데이터 재판정 → 저장된 판정과 비교) =="]
        ok = True
        for gk, r in res.items():
            lines.append("  %-10s items=%d mismatches=%d" % (gk, r["items"], r["mismatches"]))
            if r["mismatches"]:
                ok = False
                for s in r["samples"]:
                    lines.append("     " + json.dumps(s, ensure_ascii=False))
        print("\n".join(lines))
        return 0 if ok else 1

    targets = [g for g in GUS if (not args["only"] or g["key"] in args["only"])]
    if not targets:
        print("--only 대상 없음:", args["only"])
        return 2

    rest_key = os.environ.get("KAKAO_REST_API_KEY") or None
    sched_session = CourtSession(WARM_SCHED_URL, "매각예정물건(PGJ157M01)")
    detail_session = CourtSession(WARM_DETAIL_URL, "물건상세검색(PGJ151F01)")
    log = []
    report = dict(started_kst=datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S"),
                  today=today.strftime("%Y-%m-%d"),
                  windows=dict(sched="%s~%s" % (d_from.strftime("%Y%m%d"), d_to.strftime("%Y%m%d")),
                               detail="%s~%s" % (today.strftime("%Y%m%d"), d_to14.strftime("%Y%m%d"))),
                  dry_run=args["dry_run"], gus={}, aborted=False, abort_reason=None,
                  report_path=args["report"])

    # ---- 1) 수집
    raw = {}
    try:
        for gu in targets:
            rs = fetch_window(sched_session, gu, "sched", d_from.strftime("%Y%m%d"), d_to.strftime("%Y%m%d"))
            log.append("[fetch/sched] %s: total=%d fetched=%d per_sgg=%s" % (gu["key"], rs["total"], rs["fetched"], rs["per_sgg"]))
            time.sleep(SLEEP_SECONDS)
            rd = fetch_window(detail_session, gu, "detail", today.strftime("%Y%m%d"), d_to14.strftime("%Y%m%d"))
            log.append("[fetch/detail] %s: total=%d fetched=%d per_sgg=%s" % (gu["key"], rd["total"], rd["fetched"], rd["per_sgg"]))
            time.sleep(SLEEP_SECONDS)
            raw[gu["key"]] = dict(sched=rs, detail=rd)
    except FetchError as e:
        report["aborted"] = True
        report["abort_reason"] = str(e)
        lines = ["❌ 안전 중단: " + str(e), "기존 데이터 파일은 그대로 두었습니다."] + log
        emit_summary(lines, report)
        return 1

    # ---- 2) 구 데이터 조립 + 안전 가드
    new_data = {}
    new_man = {}
    abort_reasons = []
    warnings = []
    for gu in targets:
        gk = gu["key"]
        try:
            D, man_gu_new, extra = build_gu_data(gu, old[gk], zones_by_gu, man_by_key.get(gk), today,
                                                 raw[gk]["sched"], raw[gk]["detail"], rest_key,
                                                 d_from, d_to, d_to14)
        except Exception as e:  # noqa: BLE001 - 조립 실패도 덮어쓰지 않고 중단
            abort_reasons.append("%s 데이터 조립 실패: %r" % (gk, e))
            continue
        new_data[gk] = D
        new_man[gk] = man_gu_new

        old_items = old[gk]["items"]
        new_items = D["items"]
        old_total, new_total = len(old_items), len(new_items)

        # (a) 구 전체 50% 이상 급감
        if old_total >= 1 and new_total <= old_total * SAFETY_DROP_RATIO:
            abort_reasons.append("%s 전체 건수 급감: %d → %d (기존의 %.0f%%) — 사이트 점검/오류 의심"
                                 % (gk, old_total, new_total, 100.0 * new_total / old_total))

        # (b) 동별 50% 이상 급감 (기존 8건 이상인 동만)
        old_by_dk = {}
        for o in old_items:
            old_by_dk[o.get("dongKey")] = old_by_dk.get(o.get("dongKey"), 0) + 1
        new_by_dk = {}
        for n in new_items:
            new_by_dk[n["dongKey"]] = new_by_dk.get(n["dongKey"], 0) + 1
        for dk, oc in old_by_dk.items():
            nc = new_by_dk.get(dk, 0)
            if oc >= SAFETY_DONG_MIN_OLD and nc <= oc * SAFETY_DROP_RATIO:
                abort_reasons.append("%s/%s 동 건수 급감: %d → %d" % (gk, dk, oc, nc))

        # (c) 물건상세검색(오늘~+14일) 건수 50% 이상 급감
        old14 = sum(1 for o in old_items if o.get("src14"))
        new14 = extra["n14"]
        if old14 >= 6 and new14 <= old14 * SAFETY_DROP_RATIO:
            abort_reasons.append("%s 물건상세검색 건수 급감: %d → %d" % (gk, old14, new14))

        # ---- 보고용 비교
        old_by_key = {(o["saNo"], int(o["mokmulSer"])): o for o in old_items}
        new_by_key = {(n["saNo"], n["mokmulSer"]): n for n in new_items}
        kept = [k for k in new_by_key if k in old_by_key]
        added = [k for k in new_by_key if k not in old_by_key]
        removed = [k for k in old_by_key if k not in new_by_key]
        jud_changes = []
        for k in kept:
            o, n = old_by_key[k], new_by_key[k]
            diff = {}
            for f in ("status", "zoneId", "nearId", "nearDist", "zoneDepth"):
                if o.get(f) != n.get(f):
                    diff[f] = (o.get(f), n.get(f))
            if diff:
                jud_changes.append(dict(saNo=k[0], mokmulSer=k[1], srnSaNo=n["srnSaNo"], dongKey=n["dongKey"], diff=diff))
        om, nm = old[gk]["meta"], D["meta"]
        report["gus"][gk] = dict(
            old_total=old_total, new_total=new_total, delta=new_total - old_total,
            added=len(added), removed=len(removed), kept=len(kept),
            added_list=[dict(saNo=k[0], mokmulSer=k[1], srnSaNo=new_by_key[k]["srnSaNo"], dongKey=new_by_key[k]["dongKey"],
                             maeGiil=new_by_key[k]["maeGiil"], minPrice=new_by_key[k]["minPrice"], addr=new_by_key[k]["addr"][:70],
                             src14=bool(new_by_key[k].get("src14")))
                        for k in sorted(added)][:60],
            removed_list=[dict(saNo=k[0], mokmulSer=k[1], srnSaNo=old_by_key[k]["srnSaNo"], dongKey=old_by_key[k]["dongKey"],
                               maeGiil=old_by_key[k]["maeGiil"], addr=old_by_key[k]["addr"][:70])
                          for k in sorted(removed)][:60],
            coord_stat=extra["coord_stat"],
            needsGeocode=extra["needs"],
            skipped=extra["skipped"],
            judging_changes=jud_changes[:40],
            judging_changes_count=len(jud_changes),
            old_stats=dict(inside=om["inside"], near=om["near"], outside=om["outside"], cases=om["cases"], insideCases=om["insideCases"]),
            new_stats=dict(inside=nm["inside"], near=nm["near"], outside=nm["outside"], cases=nm["cases"], insideCases=nm["insideCases"]),
            old_by_dong=old_by_dk, new_by_dong=new_by_dk,
            window=nm["window"], window2=nm["window2"],
            n14=extra["n14"], nsched=extra["nsched"],
            zones=nm["zones"], zonesPublic=nm["zonesPublic"], zonesRef=nm["zonesRef"],
            crossIn=nm.get("crossIn"), crossNear=nm.get("crossNear"),
            refIn=nm.get("refIn"), refNear=nm.get("refNear"),
            tagged=extra["tagged"], tag_counts=extra["tag_counts"], tag_samples=extra["tag_samples"],
        )
        if extra["needs"]:
            warnings.append("%s: 좌표 미확인(needsGeocode) %d건 — 동 중심점 임시 배치: %s"
                            % (gk, len(extra["needs"]), ", ".join(x["srnSaNo"] for x in extra["needs"][:10])))
        if extra["skipped"]:
            warnings.append("%s: 동 매칭 실패·타 구 물건으로 제외 %d건" % (gk, len(extra["skipped"])))

    if abort_reasons:
        report["aborted"] = True
        report["abort_reason"] = "; ".join(abort_reasons)
        lines = ["❌ 안전 중단 — 기존 데이터 파일은 그대로 두었습니다."] + ["  - " + r for r in abort_reasons] + [""] + log
        emit_summary(lines, report)
        return 1

    # ---- 3) manifest 갱신 (대상 구만 교체, 나머지 구는 유지)
    man = copy.deepcopy(manifest)
    gus_list = []
    for g in man.get("gus", []):
        gus_list.append(new_man.get(g["key"], g))
    for gk, v in new_man.items():
        if gk not in [x["key"] for x in gus_list]:
            gus_list.append(v)
    man["gus"] = gus_list
    man["updated"] = today.strftime("%Y-%m-%d")
    man["asOf"] = today.strftime("%Y-%m-%d")

    # ---- 4) 저장 or 드라이런 출력
    out_dir = args["out_dir"]
    if not args["dry_run"]:
        for gk, D in new_data.items():
            gu = next(g for g in GUS if g["key"] == gk)
            dump_json(os.path.join(DATA_DIR, gu["file"]), D, pretty=False)
        dump_json(MANIFEST_PATH, man, pretty=True)
        report["written"] = True
    else:
        report["written"] = False
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)
            for gk, D in new_data.items():
                gu = next(g for g in GUS if g["key"] == gk)
                dump_json(os.path.join(out_dir, gu["file"]), D, pretty=False)
            dump_json(os.path.join(out_dir, "manifest.json"), man, pretty=True)
            report["out_dir"] = out_dir

    # ---- 5) 보고
    lines = []
    lines.append("🗺️ 경매지도 자동 갱신 %s — 오늘(KST) %s%s" % (
        "드라이런(저장 안 함)" if args["dry_run"] else "저장 완료", today.strftime("%Y-%m-%d"),
        (" · 결과 폴더 " + out_dir) if (args["dry_run"] and out_dir) else ""))
    lines.append("  기간: 매각예정물건 %s~%s / 물건상세검색 %s~%s" % (
        d_from.strftime("%Y-%m-%d"), d_to.strftime("%Y-%m-%d"), today.strftime("%Y-%m-%d"), d_to14.strftime("%Y-%m-%d")))
    for gk in new_data:
        r = report["gus"][gk]
        lines.append("")
        lines.append("■ %s · 건수 %d → %d (%+d) · 사건 %d → %d" % (
            gk, r["old_total"], r["new_total"], r["delta"], r["old_stats"]["cases"], r["new_stats"]["cases"]))
        lines.append("   판정 안/인접/일반: %d/%d/%d → %d/%d/%d · 안 사건 %d → %d" % (
            r["old_stats"]["inside"], r["old_stats"]["near"], r["old_stats"]["outside"],
            r["new_stats"]["inside"], r["new_stats"]["near"], r["new_stats"]["outside"],
            r["old_stats"]["insideCases"], r["new_stats"]["insideCases"]))
        lines.append("   유지 %d · 신규 %d · 제외(사라짐) %d · 좌표: 캐시 %d / 법원좌표변환 %d / 카카오 %d / 동중심임시 %d" % (
            r["kept"], r["added"], r["removed"],
            r["coord_stat"]["cache"], r["coord_stat"]["epsg"], r["coord_stat"]["kakao"], r["coord_stat"]["centroid"]))
        lines.append("   유지 물건 판정 변경 %d건 · 물건상세검색 %d건 + 매각예정물건 %d건" % (
            r["judging_changes_count"], r["n14"], r["nsched"]))
        lines.append("   특별태그(HUG·대항력포기 등) %d건 %s" % (
            r["tagged"], json.dumps(r["tag_counts"], ensure_ascii=False)))
        for t in r["tag_samples"][:5]:
            lines.append("     🏷 %s m%d %s %s %s | %s" % (t["srnSaNo"], t["mokmulSer"], t["dongKey"], t["maeGiil"],
                                                           ",".join(t["specialTags"]), (t["bigoSnippet"] or "").replace("\n", " ")[:80]))
        lines.append("   window:  %s" % r["window"])
        lines.append("   window2: %s" % r["window2"])
        lines.append("   동별 건수: %s" % ", ".join("%s %d→%d" % (dk, r["old_by_dong"].get(dk, 0), r["new_by_dong"].get(dk, 0))
                                                for dk in r["new_by_dong"]))
        for ch in r["judging_changes"][:10]:
            lines.append("     판정변경 %s m%d %s: %s" % (ch["srnSaNo"], ch["mokmulSer"], ch["dongKey"],
                                                       json.dumps(ch["diff"], ensure_ascii=False)))
        for a in r["added_list"][:15]:
            lines.append("     +신규 %s m%d %s %s %s" % (a["saNo"], a["mokmulSer"], a["dongKey"], a["maeGiil"], a["addr"]))
        if len(r["added_list"]) == 0:
            pass
        for a in r["removed_list"][:10]:
            lines.append("     -제외 %s m%d %s %s %s" % (a["saNo"], a["mokmulSer"], a["dongKey"], a["maeGiil"], a["addr"]))
    if warnings:
        lines.append("")
        lines.append("⚠ 주의:")
        for w in warnings:
            lines.append("   - " + w)
    lines.append("")
    lines.append("로그:")
    for l in log:
        lines.append("   " + l)
    lines.append("요청 수: 매각예정물건 %d · 물건상세검색 %d (요청 간 %.1f초 대기)" % (
        sched_session.post_count, detail_session.post_count, SLEEP_SECONDS))
    report["warnings"] = warnings
    report["log"] = log
    report["requests"] = dict(sched=sched_session.post_count, detail=detail_session.post_count)

    emit_summary(lines, report)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
