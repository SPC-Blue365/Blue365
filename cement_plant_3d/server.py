#!/usr/bin/env python3
"""Blue365 시멘트 공정 3D — 사내망 팀 공유 서버

파이썬 표준 라이브러리만 사용합니다(추가 설치 없음, 인터넷 불필요).

  python server.py                         → 서버 창에 표시되는 http://<이 PC IP>:8365 로 팀원 접속
  python server.py --watch "\\\\서버\\품질\\업로드"   → 공유 폴더의 최신 .xlsx 자동 반영
  python server.py --key 암호                → (선택) 업로드에 서버 공통 암호를 하나 더 요구
  로그인 필수: 처음에는 이 PC에서 http://localhost:8365 로 관리자 계정을 만듭니다. 업로드는 편집 권한 + 본인 비밀번호 재확인

하는 일
  GET  /login            로그인 · ID 등록 (승인 후 로그인)
  GET  /account          내 계정 · (관리자) 사용자 승인·권한 관리
  GET  /                 화면(cement_plant_3d.html) — 로그인 필요
  GET  /업로드양식.xlsx    업로드 양식
  GET  /api/status       서버 상태와 최신 데이터 버전
  GET  /api/dataset      최신 데이터(JSON)
  GET/POST /api/settings 관리기준 (f-CaO·KS·사내 기준) — 바꾸기는 관리자만, data/settings.json 에 저장
  POST /api/dataset      화면에서 올린 데이터 저장 → 모든 접속자에게 20초 안에 반영
  저장 위치: data/latest.json, 이력은 data/history/ (최근 200개 · 최대 1GB 보관, --history-mb 로 변경)
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import hmac
import io
import ipaddress
import json
import os
import re
import secrets
import socket
import sys
import threading
import time
import zipfile
import xml.etree.ElementTree as ET
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

ROOT = Path(__file__).resolve().parent
PAGE = ROOT / "cement_plant_3d.html"
TEMPLATE = ROOT / "업로드양식.xlsx"
# 화면이 받는 데이터: 업로드는 집계된 QMS 데이터셋(qms), 공유 폴더 자동 읽기는 원본 시트(sheets) — 화면이 집계함
MAX_BODY = 30 * 1024 * 1024  # 화면에서 25MB 파일을 JSON으로 바꾸면 조금 커짐
KEEP_HISTORY = 200
HISTORY_MB = 1024            # data/history 최대 용량 (MB). --history-mb 로 변경

NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
RNS = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
PNS = "{http://schemas.openxmlformats.org/package/2006/relationships}"


# ---------------------------------------------------------------- 엑셀 읽기
def _col(ref: str) -> int:
    n = 0
    for ch in ref:
        if ch.isalpha():
            n = n * 26 + (ord(ch.upper()) - 64)
        else:
            break
    return n - 1


def _put(lst: list, i: int, v) -> None:
    while len(lst) <= i:
        lst.append(None)
    lst[i] = v


def read_xlsx(data: bytes) -> dict[str, list[list]]:
    """.xlsx → {시트명: 2차원 값 목록}. 화면(qms.js)의 읽기 결과와 같은 모양. 큰 시트도 스트리밍으로 읽음."""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        names = set(z.namelist())
        sst: list[str] = []
        if "xl/sharedStrings.xml" in names:
            for si in ET.fromstring(z.read("xl/sharedStrings.xml")).iter(NS + "si"):
                sst.append("".join(t.text or "" for t in si.iter(NS + "t") if t is not None))
        rels = {r.get("Id"): r.get("Target", "") for r in ET.fromstring(z.read("xl/_rels/workbook.xml.rels")).iter(PNS + "Relationship")}
        out: dict[str, list[list]] = {}
        for sh in ET.fromstring(z.read("xl/workbook.xml")).iter(NS + "sheet"):
            target = rels.get(sh.get(RNS + "id"), "").lstrip("/")
            if not target.startswith("xl/"):
                target = "xl/" + target
            if target not in names:
                continue
            rows: list[list] = []
            with z.open(target) as f:
                rn = 0
                for ev, el in ET.iterparse(f, events=("end",)):
                    if el.tag != NS + "row":
                        continue
                    ri = int(el.get("r", rn + 1)) - 1
                    rn = ri + 1
                    vals: list = []
                    for cn, c in enumerate(el.iter(NS + "c")):
                        ci = _col(c.get("r")) if c.get("r") else cn
                        t, v = c.get("t"), c.find(NS + "v")
                        if t == "s":
                            val = sst[int(v.text)] if v is not None and v.text else None
                        elif t == "inlineStr":
                            val = "".join(x.text or "" for x in c.iter(NS + "t"))
                        elif t == "b":
                            val = v is not None and v.text == "1"
                        elif t in ("str", "e"):
                            val = v.text if v is not None else None
                        elif v is None or not v.text:
                            val = None
                        else:
                            fv = float(v.text)
                            val = int(fv) if fv.is_integer() else fv
                        _put(vals, ci, val)
                    if vals:
                        _put(rows, ri, vals)
                    el.clear()
            out[sh.get("name")] = [r or [] for r in rows]
        return out


# ---------------------------------------------------------------- 저장소
class Store:
    def __init__(self, folder: Path):
        self.dir = folder
        self.hist = folder / "history"
        self.hist.mkdir(parents=True, exist_ok=True)
        self.latest = folder / "latest.json"
        self.lock = threading.Lock()
        self.meta = None
        if self.latest.exists():
            try:
                self.meta = json.loads(self.latest.read_text("utf-8"))["meta"]
            except Exception:  # 손상된 파일은 무시하고 새로 받음
                self.meta = None

    def save(self, payload, meta: dict, kind: str = "sheets") -> dict:
        """kind='qms': 화면이 집계한 QMS 데이터셋 / kind='sheets': 공유 폴더 원본 시트(화면이 집계)"""
        if kind == "qms":
            if not isinstance(payload, dict) or not isinstance(payload.get("streams"), dict):
                raise ValueError("QMS 데이터 형식이 올바르지 않습니다")
        else:
            if not isinstance(payload, dict) or not payload:
                raise ValueError("시트가 없습니다")
            for k, v in payload.items():
                if not isinstance(k, str) or not isinstance(v, list) or not all(isinstance(r, list) for r in v):
                    raise ValueError("시트 형식이 올바르지 않습니다")
        now = dt.datetime.now()
        meta = {
            "fileName": str(meta.get("fileName", ""))[:200],
            "uploadedBy": str(meta.get("uploadedBy", "")).strip()[:40] or "이름 없음",
            "uploadedAt": now.isoformat(timespec="seconds"),
            "source": str(meta.get("source", "upload"))[:20],
            "version": now.strftime("%Y%m%d%H%M%S%f"),
        }
        doc = json.dumps({"meta": meta, kind: payload}, ensure_ascii=False)
        with self.lock:
            tmp = self.latest.with_suffix(".tmp")
            tmp.write_text(doc, "utf-8")
            os.replace(tmp, self.latest)
            (self.hist / f"{meta['version']}.json").write_text(doc, "utf-8")
            files = sorted(self.hist.glob("*.json"))
            for f in files[:-KEEP_HISTORY]:                 # 개수 상한
                f.unlink(missing_ok=True)
            files = files[-KEEP_HISTORY:]
            total = sum(f.stat().st_size for f in files)
            while len(files) > 5 and total > HISTORY_MB * 1024 * 1024:   # 용량 상한 (최근 5개는 항상 보관)
                total -= files[0].stat().st_size
                files.pop(0).unlink(missing_ok=True)
            self.meta = meta
        return meta

    def read(self) -> bytes | None:
        with self.lock:
            return self.latest.read_bytes() if self.latest.exists() else None


STORE: Store
KEY = ""
_PB = {"m": None, "v": None}
SETTINGS_LOCK = threading.Lock()


def sokbo_path() -> Path:
    return STORE.dir / "sokbo.json"


def sokbo_read():
    """출하속보(화면이 PDF에서 읽은 표) — (내용, 버전). 없으면 (None, None)"""
    try:
        with SETTINGS_LOCK:
            d = json.loads(sokbo_path().read_text("utf-8"))
        return d, (d.get("meta") or {}).get("version")
    except (OSError, ValueError, AttributeError):
        return None, None


def sokbo_clean(v, depth=0):
    """출하속보 값 정리: 허용 형식(사전·목록·문자·숫자)만, 문자열은 꺾쇠 등 제거·길이 제한"""
    if depth > 6:
        raise ValueError("출하속보 구조가 너무 깊습니다")
    if v is None or isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        if v != v or v in (float("inf"), float("-inf")):
            return None
        return v
    if isinstance(v, str):
        return re.sub(r"[<>`]", "", v)[:160]
    if isinstance(v, list):
        if len(v) > 120:
            raise ValueError("출하속보 목록이 너무 깁니다")
        return [sokbo_clean(x, depth + 1) for x in v]
    if isinstance(v, dict):
        if len(v) > 80:
            raise ValueError("출하속보 항목이 너무 많습니다")
        return {re.sub(r"[^\w가-힣/.\-() &]", "", str(k))[:40]: sokbo_clean(x, depth + 1) for k, x in v.items()}
    raise ValueError("출하속보 형식이 올바르지 않습니다")


# ---- 킬른 운전일보 (UNIERP ‘운전일지Data조회’ 기간조회 → 화면이 집계한 결과만 저장, 원본·근무자 이름은 받지 않음) ----
def kop_path() -> Path:
    return STORE.dir / "kop.json"


def kop_read():
    """킬른 운전일보 집계 — (내용, 버전). 없으면 (None, None)"""
    try:
        with SETTINGS_LOCK:
            d = json.loads(kop_path().read_text("utf-8"))
        return d, (d.get("meta") or {}).get("version")
    except (OSError, ValueError, AttributeError):
        return None, None


def act_path() -> Path:
    return STORE.dir / "actions.json"


ACT_KIND = ("blend", "target", "oper", "raw", "equip", "etc")
ACT_ITEM = {"raw": ("LSF", "SM", "IM"), "feed": ("LSF", "SM", "IM"), "clk": ("fcao", "LSF", "C3S"),
            "cem": ("blaine", "r45", "SO3"), "etc": ("",)}
ACT_RES = ("", "good", "same", "bad")
ACT_MAX = 5000


def act_read():
    """조치 기록 — ({items: [...]}, 버전). 없으면 ({items: []}, None)"""
    try:
        with SETTINGS_LOCK:
            d = json.loads(act_path().read_text("utf-8"))
        if not isinstance(d, dict) or not isinstance(d.get("items"), list):
            return {"items": []}, None
        return d, d.get("ver")
    except (OSError, ValueError):
        return {"items": []}, None


def act_txt(v, n=200) -> str:
    return re.sub(r"[<>`\"\\]", "", re.sub(r"\s+", " ", str(v or ""))).strip()[:n]


def act_rec(b: dict) -> dict:
    """조치 한 건 검사: 조치 일시·지점(QMS 시료 위치)·항목·종류·무엇을·이유·목표값"""
    at = str(b.get("at") or "")
    if not re.fullmatch(r"20\d\d-[01]\d-[0-3]\dT[0-2]\d:[0-5]\d", at):
        raise ValueError("조치 일시를 확인해 주세요 (예: 2026-12-18T09:30)")
    try:
        t = dt.datetime.strptime(at, "%Y-%m-%dT%H:%M")
    except ValueError:
        raise ValueError("조치 일시를 확인해 주세요")
    if t > dt.datetime.now() + dt.timedelta(days=1):
        raise ValueError("조치 일시가 미래입니다")
    pt = str(b.get("pt") or "")
    m = re.fullmatch(r"(raw):RM(3|4|5|51|6|7)|(feed|clk):K[3-7]|(cem):CM[2-7]|(etc)", pt)
    if not m:
        raise ValueError("대상(지점)을 골라 주세요")
    grp = next(g for g in m.groups() if g and not g.isdigit())
    item = str(b.get("item") or "")
    if item not in ACT_ITEM[grp]:
        raise ValueError("관리 항목을 골라 주세요")
    kind = str(b.get("kind") or "")
    if kind not in ACT_KIND:
        raise ValueError("조치 종류를 골라 주세요")
    what = act_txt(b.get("what"))
    if not what:
        raise ValueError("무엇을 바꿨는지 적어 주세요")
    goal = b.get("goal")
    if goal in (None, ""):
        goal = None
    else:
        try:
            goal = round(float(str(goal).replace(",", "")), 3)
        except ValueError:
            raise ValueError("목표값은 숫자로 넣어 주세요")
        if not -100000 < goal < 100000:
            raise ValueError("목표값이 너무 큽니다")
    return {"at": at, "pt": pt, "item": item, "kind": kind, "what": what, "why": act_txt(b.get("why")), "goal": goal}


def act_put(b: dict, by: str) -> dict:
    """op: save(새로 쓰기·고치기) · res(효과 판정) · del(지우기)"""
    op = b.get("op")
    rid = str(b.get("id") or "")
    if rid and not re.fullmatch(r"[0-9a-f]{12}", rid):
        raise ValueError("기록 번호가 올바르지 않습니다")
    now = dt.datetime.now().isoformat(timespec="seconds")
    with SETTINGS_LOCK:
        try:
            d = json.loads(act_path().read_text("utf-8"))
            items = d.get("items") if isinstance(d, dict) and isinstance(d.get("items"), list) else []
        except (OSError, ValueError):
            items = []
        cur = next((x for x in items if x.get("id") == rid), None) if rid else None
        if rid and cur is None:
            raise ValueError("이미 지워졌거나 없는 기록입니다 (화면을 새로 고쳐 주세요)")
        if op == "save":
            rec = act_rec(b.get("rec") if isinstance(b.get("rec"), dict) else {})
            if cur:
                cur.update(rec, eby=by[:40], eat=now)
                summ = cur
            else:
                if len(items) >= ACT_MAX:
                    raise ValueError(f"조치 기록이 너무 많습니다 ({ACT_MAX}건까지)")
                summ = dict(rec, id=secrets.token_hex(6), res="", resNote="", by=by[:40], ts=now)
                items.append(summ)
        elif op == "res" and cur:
            res = str(b.get("res") or "")
            if res not in ACT_RES:
                raise ValueError("효과 판정 값이 올바르지 않습니다")
            cur.update(res=res, resNote=act_txt(b.get("resNote")), rby=by[:40] if res else "", rat=now if res else "")
            summ = cur
        elif op == "del" and cur:
            items = [x for x in items if x is not cur]
            summ = cur
        else:
            raise ValueError("요청을 알 수 없습니다")
        items.sort(key=lambda x: (x.get("at") or "", x.get("ts") or ""), reverse=True)
        d = {"items": items, "ver": dt.datetime.now().strftime("%Y%m%d%H%M%S%f")}
        tmp = act_path().with_suffix(".tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), "utf-8")
        os.replace(tmp, act_path())
    return d, summ


def kop_clean(v, depth=0):
    """운전일보 집계 정리: 사전·목록·문자·숫자만, 문자열은 꺾쇠 등 제거·길이 제한, 크기 제한"""
    if depth > 6:
        raise ValueError("운전일보 구조가 너무 깊습니다")
    if v is None or isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return None if v != v or v in (float("inf"), float("-inf")) else v
    if isinstance(v, str):
        return re.sub(r"[<>`&\"']", "", v)[:120]
    if isinstance(v, list):
        if len(v) > 4000:
            raise ValueError("운전일보 목록이 너무 깁니다")
        return [kop_clean(x, depth + 1) for x in v]
    if isinstance(v, dict):
        if len(v) > 60:
            raise ValueError("운전일보 항목이 너무 많습니다")
        return {re.sub(r"[^\w가-힣:.\-]", "", str(k))[:40]: kop_clean(x, depth + 1) for k, x in v.items()}
    raise ValueError("운전일보 형식이 올바르지 않습니다")


# ---- 출하속보 재고 기록 (날짜별, 해당일 24시 기준) — 전일 대비 변동·추이용 ----
SOKHIST_KEEP = 400


def sokhist_path() -> Path:
    return STORE.dir / "sokbo_hist.json"


def sokhist_read() -> dict:
    try:
        with SETTINGS_LOCK:
            d = json.loads(sokhist_path().read_text("utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def sokhist_clean(stock) -> dict:
    """재고 표만 (숫자만): sc·pier·dhCem·dhClk {호기: t, sum: t} · total"""
    out = {}
    if not isinstance(stock, dict):
        return out
    for k in ("sc", "pier", "dhCem", "dhClk"):
        v = stock.get(k)
        if isinstance(v, dict):
            out[k] = {str(n)[:6]: x for n, x in list(v.items())[:20] if isinstance(x, (int, float)) and not isinstance(x, bool) and x == x and abs(x) < 1e7}
    t = stock.get("total")
    if isinstance(t, (int, float)) and not isinstance(t, bool) and t == t:
        out["total"] = t
    return out


def sokhist_put(date: str, stock, src: str) -> bool:
    """한 날짜는 한 번만 기록 (같은 날짜를 다시 올리면 손으로 올린 것만 덮어씀)"""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(date or "")):
        return False
    st = sokhist_clean(stock)
    if not st:
        return False
    with SETTINGS_LOCK:
        try:
            h = json.loads(sokhist_path().read_text("utf-8"))
            h = h if isinstance(h, dict) else {}
        except (OSError, ValueError):
            h = {}
        if date in h and src != "upload":
            return False
        h[date] = dict(st, src=src, at=dt.datetime.now().isoformat(timespec="seconds"))
        for k in sorted(h)[:-SOKHIST_KEEP]:
            del h[k]
        tmp = sokhist_path().with_suffix(".tmp")
        tmp.write_text(json.dumps(h, ensure_ascii=False), "utf-8")
        os.replace(tmp, sokhist_path())
    return True


def sokbo_store_pdf(pdf: bytes, meta: dict) -> dict | None:
    """출하속보 PDF 원본 저장 → 화면이 PDF를 읽어 반영 (같은 파일이면 건너뜀)"""
    if pdf[:5] != b"%PDF-" or len(pdf) > 10 * 1024 * 1024:
        raise ValueError("PDF 파일이 아니거나 너무 큽니다")
    h = hashlib.sha256(pdf).hexdigest()
    cur, _ = sokbo_read()
    if cur and (cur.get("meta") or {}).get("sha256") == h:
        return None
    now = dt.datetime.now()
    m = {"version": now.strftime("%Y%m%d%H%M%S%f"), "uploadedAt": now.isoformat(timespec="seconds"), "sha256": h,
         "uploadedBy": str(meta.get("uploadedBy") or "자동"), "fileName": re.sub(r'[<>`\\/:*?"|]', "", str(meta.get("fileName") or ""))[:80],
         "source": str(meta.get("source") or "folder"), "srcDate": str(meta.get("srcDate") or "")}
    p = sokbo_path()
    with SETTINGS_LOCK:
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps({"sokbo": None, "pdf": base64.b64encode(pdf).decode(), "meta": m}, ensure_ascii=False), "utf-8")
        os.replace(tmp, p)
    return m


# ---- 출하속보 폴더 자동 읽기 (구글 드라이브 동기화 폴더 등) ----
# Gmail → (Google Apps Script) → 구글 드라이브 폴더 → (서버 PC의 구글 드라이브 앱이 동기화) → 이 폴더의 최신 PDF를 반영
SWATCH = {"on": False, "folder": "", "every": 0, "last": None, "ok": None, "err": "", "got": None}


SOKBO_DIR_NAME = "Blue365 출하속보"


def drive_candidates() -> list:
    """구글 드라이브(데스크톱) 앱이 보여 주는 ‘Blue365 출하속보’ 폴더 후보 (드라이브 문자·언어별)"""
    subs = ("내 드라이브", "My Drive")
    out = [Path(f"{c}:/") / s / SOKBO_DIR_NAME for c in "GHIJKLMNOPQRSTUVWXYZDEF" for s in subs]
    home = Path.home()
    out += [home / "Google Drive" / s / SOKBO_DIR_NAME for s in subs] + [home / "Google Drive" / SOKBO_DIR_NAME, home / "내 드라이브" / SOKBO_DIR_NAME, home / "My Drive" / SOKBO_DIR_NAME]
    return out


def find_sokbo_dir(spec: str):
    """--sokbo-watch 값 → 실제 폴더 (auto 면 구글 드라이브 폴더를 찾아봄). 없으면 None"""
    if spec.strip().lower() == "auto":
        for p in drive_candidates():
            try:
                if p.is_dir():
                    return p
            except OSError:
                pass
        return None
    p = Path(spec)
    return p if p.is_dir() else None


def sokbo_watch_loop(spec: str, every: int) -> None:
    SWATCH.update(on=True, folder=SOKBO_DIR_NAME if spec.strip().lower() == "auto" else Path(spec).name, every=every)
    last = None
    folder = None
    while True:
        try:
            if folder is None or not folder.is_dir():   # 구글 드라이브 앱이 서버보다 늦게 켜져도 계속 찾아봄
                folder = find_sokbo_dir(spec)
                if folder is None:
                    SWATCH.update(last=dt.datetime.now().isoformat(timespec="minutes"), ok=False,
                                  err="폴더를 찾지 못함 — 구글 드라이브 앱 로그인·‘Blue365 출하속보’ 폴더 동기화 확인")
                    time.sleep(every)
                    continue
                SWATCH["folder"] = str(folder)
                log(f"출하속보 폴더: {folder}")
            files = [p for p in folder.glob("*.pdf") if not p.name.startswith(("~$", "."))]
            if files:
                newest = max(files, key=lambda p: p.stat().st_mtime)
                st = newest.stat()
                sig = (newest.name, st.st_mtime, st.st_size)
                if sig != last:
                    time.sleep(3)   # 동기화·저장이 끝날 때까지 잠시 대기
                    st2 = newest.stat()
                    if (st2.st_mtime, st2.st_size) == sig[1:]:
                        last = sig
                        when = dt.datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds")
                        cur, _ = sokbo_read()
                        cm = (cur or {}).get("meta", {})
                        at = cm.get("srcDate") or cm.get("uploadedAt") or ""
                        if not at or when > at[:19]:   # 이미 더 최신 속보(손으로 올린 것 포함)가 있으면 덮어쓰지 않음
                            m = sokbo_store_pdf(newest.read_bytes(), {"fileName": newest.name, "uploadedBy": "자동 (드라이브 폴더)", "source": "folder", "srcDate": when})
                            if m:
                                SWATCH["got"] = when[:16]
                                log(f"출하속보 폴더 반영: {newest.name}")
                                USERS.log("(자동)", "출하속보 폴더 반영", newest.name, "-")
            SWATCH.update(last=dt.datetime.now().isoformat(timespec="minutes"), ok=True, err="")
        except PermissionError:
            SWATCH.update(last=dt.datetime.now().isoformat(timespec="minutes"), ok=False, err="파일이 열려 있거나 동기화 중 — 다음 주기에 다시")
        except Exception as e:
            SWATCH.update(last=dt.datetime.now().isoformat(timespec="minutes"), ok=False, err=f"{type(e).__name__}: {e}"[:120])
            log(f"출하속보 폴더 확인 오류: {SWATCH['err']}")
        time.sleep(every)


# ---------------------------------------------------------------------------
# MMS (Manufacturing Monitor) 읽기 전용 연결 — 현장 확인 2026-11-16
#   로그인: POST {주소}/user/login {hasLogined, loginName, loginPwd, defLanguage} → data.token (+ JSESSIONID 쿠키)
#   값    : POST {주소}/monitorTrend/getOpcTagValueInRedis (헤더 Token) — 보내는 형식은 시험(--mms-test)으로 찾아 저장
#   아이디·비밀번호는 서버 PC의 data/mms.json 에만 저장 (Windows: 그 PC·그 사용자만 풀 수 있게 암호화)
# 2026-12-15 MMS 리뉴얼 → IMOM (주소 경로 /imom/) — 현장 HAR 구조 보고서로 확인 (비밀번호·토큰 값은 보지 않음)
#   로그인 1: POST {서버}/leapower-user/w/accountMains/preLogin {loginName, passWord} → data.children[].accountName
#   로그인 2: POST {서버}/login {accountName, password} → data.token · data.currentOrgId (+ 세션 쿠키)
#   값     : POST {서버}/imom-business-datacenter/w/fetchData/realTimeByCode [{orgId, tagCode}, …] → data[{tagCode, value}]
#   태그 이름 꼴은 이전과 같음 (NO7_DCS.K7.… 형식) → 매칭표 그대로 사용 가능 (추정 — MMS시험.bat로 확인)
#   로그인 뒤 요청에 붙이는 인증(쿠키만 / token 머리글 / Bearer)은 HAR에서 확인되지 않아 시험으로 찾아 저장 (IMOM_AUTH)
# ---------------------------------------------------------------------------
IMOM_AUTH = ("cookie", "xauth", "token", "bearer")   # IMOM 화면 코드: 세션 쿠키 + (있으면) X-Auth-Token 머리글
IMOM_TERM = "WEB"          # IMOM 화면 코드(js/common/util.js AJAX_POST)가 보내는 terminal-type 값 (사실, 2026-12-15 확인)
IMOM_ALREADY = "sys_errormsg_common_20013"   # ‘이미 로그인된 계정’ → 화면은 확인 후 force:true 로 다시 /login
IMOM_OK = ("SUCCESS", "OK", "200", "TRUE")


def mms_is_imom(c: dict) -> bool:
    return c.get("kind") == "imom" or "/imom" in urlparse(str(c.get("url") or "")).path.lower()


def imom_ok(j) -> bool:
    return isinstance(j, dict) and str(j.get("status", "")).upper() in IMOM_OK


IMOM_MSG_KO = (("锁", "계정 잠김 — 전산 담당에 잠금 해제 요청"), ("冻结", "계정 정지"), ("用户名或密码", "아이디 또는 비밀번호 틀림"),
               ("密码错误", "비밀번호 틀림"), ("不存在", "없는 아이디"), ("验证码", "인증 문자 필요"),
               ("过期", "기간 만료"), ("禁用", "사용 중지된 계정"), ("已登录", "이미 다른 곳에서 로그인됨"), ("20013", "이미 다른 곳에서 로그인됨"))


def imom_code(j) -> str:
    e = j.get("errors") if isinstance(j, dict) else None
    return str(e[0].get("errcode") or "") if e and isinstance(e[0], dict) else ""


def imom_err(j) -> str:
    if not isinstance(j, dict):
        return "응답 형식이 다름"
    e = j.get("errors") or []
    e0 = e[0] if e and isinstance(e[0], dict) else {}
    m = e0.get("errmsg") or e0.get("message") or j.get("msg") or j.get("message") or j.get("status") or "알 수 없음"
    code = e0.get("errcode") or e0.get("code") or j.get("code")
    m = str(m)
    for k, v in IMOM_MSG_KO:
        if k in m:
            m += f" ({v})"
            break
    return (m + (f" · 코드 {code}" if code not in (None, "") else ""))[:200]


MMS_DEFAULT_URL = ""   # 주소는 저장소에 두지 않음 — MMS설정.bat 에서 입력 (예: http://서버주소/mms-web)
MMS_MAP_NAME = "MMS_매칭표.xlsx"
MMS = {"on": False, "ok": None, "err": "", "last": None, "every": 0, "fmt": "", "tags": 0, "got": 0, "items": 0, "skip": 0, "map": "",
       "downSince": None, "alarmMin": 10, "outs": []}   # downSince: 끊기기 시작한 시각 · alarmMin: 이만큼 끊기면 알람 · outs: 최근 끊김 기록
MMSV = {"t": None, "vals": {}}
MMS_FORMATS = {
    "list": lambda tags: tags,
    "tagNames": lambda tags: {"tagNames": tags},
    "tags": lambda tags: {"tags": tags},
    "tagList": lambda tags: {"tagList": tags},
    "tagNameList": lambda tags: {"tagNameList": tags},
    "objs": lambda tags: [{"tagName": t} for t in tags],
    "csv": lambda tags: {"tagNames": ",".join(tags)},
}


class MMSError(Exception):
    pass


class MMSAlready(MMSError):
    pass


class MMSKicked(MMSError):
    pass


def mms_already(j) -> bool:
    """MMS 응답이 ‘이미 로그인된 계정 — 계속할까요?’인지 (현장 화면: ‘The account has been logged in, confirm to continue?’)"""
    if not isinstance(j, dict) or str(j.get("errorCode", 0)) in ("0", "None"):
        return False
    m = str(j.get("msg") or "")
    return bool(re.search(r"has been logged in|already logged|confirm to continue|이미.*로그인", m, re.I))


def _dpapi(data: bytes, enc: bool):
    """Windows DPAPI: 이 PC·이 Windows 사용자만 풀 수 있게 암호화/복호화. Windows가 아니면 None"""
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes as w

    class BLOB(ctypes.Structure):
        _fields_ = [("cbData", w.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]
    buf = ctypes.create_string_buffer(data, len(data))
    src = BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    dst = BLOB()
    c32 = ctypes.windll.crypt32
    ok = (c32.CryptProtectData(ctypes.byref(src), "Blue365 MMS", None, None, None, 0, ctypes.byref(dst)) if enc
          else c32.CryptUnprotectData(ctypes.byref(src), None, None, None, None, 0, ctypes.byref(dst)))
    if not ok:
        return None
    out = ctypes.string_at(dst.pbData, dst.cbData)
    ctypes.windll.kernel32.LocalFree(dst.pbData)
    return out


def mms_cfg_path() -> Path:
    return STORE.dir / "mms.json"


def mms_cfg_read() -> dict:
    p = mms_cfg_path()
    if not p.exists():
        return {}
    try:
        c = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    raw = base64.b64decode(c.get("pw", "") or "")
    if c.get("pwProt") == "dpapi":
        dec = _dpapi(raw, False)
        if dec is None:
            raise MMSError("저장된 MMS 비밀번호를 풀 수 없습니다 (다른 PC·다른 Windows 사용자). --mms-setup 으로 다시 저장하세요")
        raw = dec
    c["password"] = raw.decode("utf-8")
    return c


def mms_cfg_write(c: dict) -> None:
    c = dict(c)
    pw = c.pop("password", "").encode("utf-8")
    enc = _dpapi(pw, True)
    c["pw"] = base64.b64encode(enc if enc is not None else pw).decode()
    c["pwProt"] = "dpapi" if enc is not None else "none"
    p = mms_cfg_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(c, ensure_ascii=False, indent=1), encoding="utf-8")
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass


class MMSClient:
    def __init__(self, c: dict):
        import http.cookiejar
        import urllib.request
        self.c, self.url = c, c.get("url", MMS_DEFAULT_URL).rstrip("/")
        self.op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.token = None
        self.imom = mms_is_imom(c)                       # 리뉴얼된 MMS (IMOM)
        u = urlparse(self.url)
        self.root = f"{u.scheme}://{u.netloc}"           # IMOM API는 서버 주소 바로 아래 (/imom 화면 경로와 다름)
        self.auth = c.get("auth") if c.get("auth") in IMOM_AUTH else "cookie"
        self.org, self.accounts = None, []

    def _post(self, path: str, body):
        import urllib.error
        import urllib.request
        h = {"Content-Type": "application/json;charset=UTF-8", "Accept": "*/*", "X-Requested-With": "XMLHttpRequest"}
        if self.imom:
            h["Accept"] = "application/json, text/plain, */*"
            h["i18n-lang"] = self.c.get("lang") or "en-US"
            h["terminal-type"] = self.c.get("term") or IMOM_TERM
            h["Accept-Language"] = self.c.get("lang") or "en-US"
            h["Origin"] = self.root                                  # 브라우저와 같게 (서버가 출처를 볼 수 있음)
            h["Referer"] = self.root + "/imom/index.html"
            if self.token and self.auth == "xauth":
                h["X-Auth-Token"] = self.token
            elif self.token and self.auth == "token":
                h["token"] = self.token
            elif self.token and self.auth == "bearer":
                h["Authorization"] = "Bearer " + self.token
        elif self.token:
            h["Token"] = self.token
        req = urllib.request.Request((self.root if self.imom else self.url) + path, data=json.dumps(body, ensure_ascii=False).encode("utf-8"), headers=h, method="POST")
        try:
            with self.op.open(req, timeout=15) as r:
                txt = r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if self.imom and e.code == 401:
                raise MMSError(f"MMS 로그인이 풀렸거나 인증 방식이 다릅니다 (HTTP 401 · {path})") from None
            raise MMSError(f"MMS 응답 오류 HTTP {e.code} ({path})") from None
        except (urllib.error.URLError, OSError) as e:
            raise MMSError(f"MMS에 접속하지 못했습니다: {getattr(e, 'reason', e)}") from None
        try:
            return json.loads(txt)
        except ValueError:
            raise MMSError(f"MMS 응답이 JSON이 아닙니다 ({path}) — 로그인이 풀렸거나 주소가 다를 수 있습니다") from None

    def login(self, force: bool = True) -> None:
        """force: ‘이미 로그인된 계정’이면 브라우저의 ‘계속’처럼 hasLogined=true 로 다시 로그인 (다른 곳의 같은 계정 로그인이 끊길 수 있음)"""
        pw = self.c.get("password", "")
        if self.c.get("pwHash") == "md5":
            pw = hashlib.md5(pw.encode("utf-8")).hexdigest()
        # pwHash "raw": 브라우저가 보내는 loginPwd 값을 그대로 저장해 둔 경우 — 변환 없이 보냄
        self.token = None
        if self.imom:
            return self._login_imom(pw, force)
        body = {"hasLogined": False, "loginName": self.c.get("user", ""), "loginPwd": pw, "defLanguage": 2}
        j = self._post("/user/login", body)
        if mms_already(j):
            if not force:
                raise MMSAlready("이 MMS 계정이 이미 다른 곳(브라우저 등)에서 로그인되어 있습니다")
            body["hasLogined"] = True
            j = self._post("/user/login", body)
        if not isinstance(j, dict) or str(j.get("errorCode", 0)) not in ("0", "None"):
            raise MMSError(f"MMS 로그인 실패: {(j or {}).get('msg') or (j or {}).get('errorCode')}")
        tok = (j.get("data") or {}).get("token") if isinstance(j.get("data"), dict) else None
        if not tok:
            raise MMSError("MMS 로그인 응답에 token이 없습니다")
        self.token = tok

    def _login_imom(self, pw: str, force: bool = True) -> None:
        """IMOM 2단계 로그인: preLogin(로그인 이름 → 계정 목록) → /login(계정 이름) → token · 조직 번호"""
        user = self.c.get("user", "")
        j = self._post("/leapower-user/w/accountMains/preLogin", {"loginName": user, "passWord": pw})
        if not imom_ok(j):
            raise MMSError(f"MMS 로그인 실패 (1단계 · 아이디·비밀번호 확인 단계) — MMS 서버 답: “{imom_err(j)}”")
        d = j.get("data") if isinstance(j.get("data"), dict) else {}
        self.accounts = [str(x.get("accountName")) for x in d.get("children") or [] if isinstance(x, dict) and x.get("accountName")]
        acc = self.c.get("account") if self.c.get("account") in self.accounts else (self.accounts[0] if self.accounts else str(d.get("accountName") or user))
        j = self._post("/login", {"accountName": acc, "password": pw})
        if not imom_ok(j) and imom_code(j) == IMOM_ALREADY:
            if not force:
                raise MMSAlready("이 MMS 계정이 이미 다른 곳(브라우저 등)에서 로그인되어 있습니다")
            j = self._post("/login", {"force": True, "accountName": acc, "password": pw})   # 화면의 ‘확인’과 같음
        if not imom_ok(j):
            raise MMSError(f"MMS 로그인 실패 (2단계 · 1단계 아이디·비밀번호는 통과 · 계정 {len(self.accounts)}개) — MMS 서버 답: “{imom_err(j)}”")
        d = j.get("data") if isinstance(j.get("data"), dict) else {}
        self.token = d.get("token")
        self.org = d.get("currentOrgId") or self.c.get("orgId")
        if not self.org:
            raise MMSError("MMS 로그인 응답에 조직 번호(currentOrgId)가 없습니다")

    def values(self, tags: list, fmt: str) -> dict:
        out = {}
        if self.imom:
            if fmt in IMOM_AUTH:
                self.auth = fmt
            for i in range(0, len(tags), 300):
                part = tags[i:i + 300]
                j = self._post("/imom-business-datacenter/w/fetchData/realTimeByCode", [{"orgId": str(self.org), "tagCode": t} for t in part])
                if not imom_ok(j):
                    raise MMSError(f"MMS 값 요청 실패: {imom_err(j)}")
                out.update(mms_extract(j, part))
            return out
        for i in range(0, len(tags), 200):
            part = tags[i:i + 200]
            out.update(mms_extract(self._post("/monitorTrend/getOpcTagValueInRedis", MMS_FORMATS[fmt](part)), part))
        return out


def _mnum(v):
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if isinstance(v, (int, float)):
        return float(v) if v == v else None
    if isinstance(v, str):
        try:
            return float(v.replace(",", "").strip())
        except ValueError:
            return None
    return None


def mms_extract(j, tags: list) -> dict:
    """응답 JSON 어디에 있든 ‘요청한 태그 → 숫자’를 찾아냄 ({태그: 값} 또는 [{tagName: 태그, value: 값}] 등)"""
    want = {t: t for t in tags}
    low = {t.lower(): t for t in tags}
    out = {}

    def key_of(s):
        return want.get(s) or low.get(s.lower()) if isinstance(s, str) else None

    def walk(x, depth=0):
        if depth > 8:
            return
        if isinstance(x, dict):
            for k, v in x.items():
                t = key_of(k)
                if t and _mnum(v) is not None:
                    out[t] = _mnum(v)
                elif t and isinstance(v, dict):
                    for vk in ("value", "val", "v", "tagValue", "currentValue", "Value", "pv"):
                        if _mnum(v.get(vk)) is not None:
                            out[t] = _mnum(v.get(vk))
                            break
            name = next((key_of(v) for v in x.values() if key_of(v)), None)
            if name:
                for vk in ("value", "val", "v", "tagValue", "currentValue", "Value", "pv", "tagVal"):
                    if vk in x and _mnum(x[vk]) is not None:
                        out[name] = _mnum(x[vk])
                        break
            for v in x.values():
                if isinstance(v, (dict, list)):
                    walk(v, depth + 1)
        elif isinstance(x, list):
            for v in x:
                walk(v, depth + 1)
    walk(j)
    return out


def mms_calc_fn(txt: str):
    """매칭표 ‘계산’ 칸 → 여러 태그 값을 하나로.
    합계·평균·높은 값·낮은 값·×숫자·mbar→mmAq, ‘원단위’ = 첫 태그 ÷ 나머지 합 (예: 전력 kW ÷ 투입 t/h),
    ‘범위 a~b’ = 계산 결과가 범위 밖이면 버림 (단위·태그가 예상과 다를 때 엉뚱한 값을 보이지 않게)"""
    t = str(txt or "")
    rg = re.search(r"범위\s*(-?[\d.]+)\s*~\s*(-?[\d.]+)", t)
    lo, hi = (float(rg.group(1)), float(rg.group(2))) if rg else (None, None)
    f0 = _mms_calc_core(re.sub(r"범위\s*-?[\d.]+\s*~\s*-?[\d.]+", "", t))
    if lo is None:
        return f0

    def fr(v):
        x = f0(v)
        return x if x is not None and lo <= x <= hi else None
    return fr


def _mms_calc_core(t: str):
    m = re.search(r"[×x\*]\s*([\d.]+)", t)
    k = float(m.group(1)) if m else (10.197 if re.search(r"mbar\s*→\s*mmAq", t, re.I) else 1.0)
    if "원단위" in t:
        def f(v): return v[0] / sum(v[1:]) if len(v) > 1 and sum(v[1:]) > 0 else None
    elif "합계" in t or "sum" in t.lower():
        f = sum
    elif "평균" in t or "avg" in t.lower():
        def f(v): return sum(v) / len(v)
    elif "높은" in t or "최대" in t or "max" in t.lower():
        f = max
    elif "낮은" in t or "최소" in t or "min" in t.lower():
        f = min
    else:
        def f(v): return v[0]
    def g(v):
        x = f(v)
        return None if x is None else x * k
    return g


def mms_map_load(path: Path) -> list:
    """매칭표 엑셀 → [(설비 ID, 항목 키, [태그...], 계산 함수, 계산 글)]. 상태가 ‘매칭’ 또는 ‘사용’인 줄만"""
    sheets = read_xlsx(path.read_bytes())
    rows = sheets.get("매칭표") or next(iter(sheets.values()), [])
    hi = next((i for i, r in enumerate(rows[:20]) if r and "설비 ID" in [str(x or "").strip() for x in r]), None)
    if hi is None:
        raise MMSError(f"{path.name}: ‘설비 ID’ 머리글을 찾지 못했습니다")
    H = {str(x or "").strip(): j for j, x in enumerate(rows[hi])}
    need = ["설비 ID", "항목 키", "MMS 태그", "상태"]
    if any(k not in H for k in need):
        raise MMSError(f"{path.name}: 머리글 {', '.join(k for k in need if k not in H)} 이(가) 없습니다")
    out = []
    for r in rows[hi + 1:]:
        g = lambda k: str(r[H[k]]).strip() if k in H and H[k] < len(r) and r[H[k]] is not None else ""
        if g("상태") not in ("매칭", "사용"):
            continue
        tags = [t.strip() for t in re.split(r"[\n;]+", g("MMS 태그")) if t.strip()]
        if g("설비 ID") and g("항목 키") and tags:
            out.append((g("설비 ID"), g("항목 키"), tags, mms_calc_fn(g("계산")), g("계산")))
    return out


def mms_probe(cl: MMSClient, tags: list):
    """보내는 형식을 하나씩 시험 → 값이 가장 많이 온 형식"""
    best, res = None, {}
    for f in (IMOM_AUTH if cl.imom else MMS_FORMATS):
        try:
            v = cl.values(tags[:30], f)
        except MMSError as e:
            v = {}
            res[f] = str(e)
            continue
        res[f] = len(v)
        if v and (best is None or len(v) > res[best]):
            best = f
    return best, res


def mms_once(cl: MMSClient, items: list, fmt: str) -> dict:
    tags = sorted({t for it in items for t in it[2]})
    vals = cl.values(tags, fmt)
    out, n = {}, 0
    for eid, key, ts, fn, _ in items:
        got = [vals[t] for t in ts if t in vals]
        x = fn(got) if len(got) == len(ts) else None
        if x is not None:
            out.setdefault(eid, {})[key] = round(x, 4)
            n += 1
    return {"vals": out, "tags": len(tags), "got": len(vals), "items": n}


# ── MMS 이력: 10분 평균을 날짜별 파일(data/mms_hist/YYYY-MM-DD.jsonl)에 한 줄씩 → 기간 그래프용 ──
MMSH_KEEP_DAYS = 400
MMSH = {"b": None, "sum": {}}      # 지금 모으는 10분 구간 {"b": "YYYY-MM-DDTHH:M0", "sum": {"K5|feed": [합, 개수]}}
MMSH_LOCK = threading.Lock()


def mmsh_dir() -> Path:
    return STORE.dir / "mms_hist"


def _mmsh_flush_locked() -> None:
    b, sm = MMSH["b"], MMSH["sum"]
    if not b or not sm:
        return
    row = {"t": b[11:16], "v": {k: round(a / n, 4) for k, (a, n) in sm.items() if n}}
    d = mmsh_dir()
    d.mkdir(parents=True, exist_ok=True)
    with open(d / f"{b[:10]}.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
    old = (dt.date.fromisoformat(b[:10]) - dt.timedelta(days=MMSH_KEEP_DAYS)).isoformat()
    for x in d.glob("*.jsonl"):
        if x.stem < old:
            x.unlink(missing_ok=True)


def mmsh_add(vals: dict, now: dt.datetime) -> None:
    """MMS 한 번 받은 값을 10분 구간 평균에 더함. 구간이 바뀌면 앞 구간을 파일에 씀"""
    b = now.strftime("%Y-%m-%dT%H:") + f"{now.minute // 10 * 10:02d}"
    with MMSH_LOCK:
        if MMSH["b"] != b:
            try:
                _mmsh_flush_locked()
            except OSError as e:
                log(f"MMS 이력 저장 실패: {e}")
            MMSH.update(b=b, sum={})
        for eid, kv in vals.items():
            for k, v in kv.items():
                if isinstance(v, (int, float)) and v == v:
                    a = MMSH["sum"].setdefault(f"{eid}|{k}", [0.0, 0])
                    a[0] += v
                    a[1] += 1


def mmsh_read(eid: str, key: str, d0: str, d1: str) -> dict:
    """기간 그래프: 31일 이하는 10분 평균, 그보다 길면 1시간 평균"""
    try:
        a, b = dt.date.fromisoformat(d0), dt.date.fromisoformat(d1)
    except (TypeError, ValueError):
        raise ValueError("날짜 형식은 YYYY-MM-DD 입니다") from None
    if a > b:
        raise ValueError("시작일이 끝일보다 늦습니다")
    if (b - a).days > 365:
        raise ValueError("한 번에 최대 366일까지 볼 수 있습니다")
    if not re.fullmatch(r"[A-Za-z0-9_\-]{1,40}", eid or "") or not re.fullmatch(r"[A-Za-z0-9_\-]{1,40}", key or ""):
        raise ValueError("설비·항목 이름이 올바르지 않습니다")
    k, pts = f"{eid}|{key}", []
    day = a
    while day <= b:
        f = mmsh_dir() / f"{day.isoformat()}.jsonl"
        if f.exists():
            for ln in f.read_text("utf-8", errors="replace").splitlines():
                try:
                    o = json.loads(ln)
                except ValueError:
                    continue
                v = (o.get("v") or {}).get(k)
                if isinstance(v, (int, float)):
                    pts.append([f"{day.isoformat()}T{o.get('t', '00:00')}", v])
        day += dt.timedelta(days=1)
    with MMSH_LOCK:   # 아직 파일에 안 쓴 지금 구간도 붙임
        cb, c = MMSH["b"], MMSH["sum"].get(k)
        if cb and c and c[1] and d0 <= cb[:10] <= d1:
            pts.append([cb, round(c[0] / c[1], 4)])
    step = "10분 평균"
    if (b - a).days > 30:
        hh = {}
        for t, v in pts:
            h = hh.setdefault(t[:13], [0.0, 0])
            h[0] += v
            h[1] += 1
        pts = [[t + ":00", round(x / n, 4)] for t, (x, n) in sorted(hh.items())]
        step = "1시간 평균"
    return {"eq": eid, "key": key, "from": a.isoformat(), "to": b.isoformat(), "step": step, "pts": pts}


# ── MMS 연결 끊김 기록: data/mms_outages.jsonl (복구될 때 한 줄: 시작·끝·분·마지막 오류) ──
MMS_OUT_KEEP = 20   # 화면에 보낼 최근 기록 수


def mms_out_path() -> Path:
    return STORE.dir / "mms_outages.jsonl"


def mms_out_load() -> list:
    try:
        rows = [json.loads(x) for x in mms_out_path().read_text(encoding="utf-8").splitlines() if x.strip()]
    except (OSError, ValueError):
        return []
    return [r for r in rows if isinstance(r, dict) and r.get("from")][-MMS_OUT_KEEP:]


def mms_down(err: str) -> None:
    """실패 1번: 끊김 시작 시각을 남기고, alarmMin 넘으면 서버 창에 한 번만 알림"""
    now = dt.datetime.now()
    if not MMS.get("downSince"):
        MMS["downSince"] = MMSV["t"] or now.isoformat(timespec="seconds")   # 마지막으로 값이 들어온 때부터 끊긴 것으로 봄
        MMS["alarmed"] = False
    mins = (now - dt.datetime.fromisoformat(MMS["downSince"])).total_seconds() / 60
    if mins >= MMS["alarmMin"] and not MMS.get("alarmed"):
        MMS["alarmed"] = True
        log(f"⚠ MMS 연결 끊김 {mins:.0f}분째 (마지막 수신 {MMSV['t'] or '없음'}) — {err}")


def mms_up(now: str) -> None:
    """값이 다시 들어옴: 알람 기준을 넘겼던 끊김이면 기록 파일에 한 줄 + 서버 창에 복구 알림"""
    a = MMS.get("downSince")
    MMS["downSince"] = None
    if not a:
        return
    mins = (dt.datetime.fromisoformat(now) - dt.datetime.fromisoformat(a)).total_seconds() / 60
    if mins < MMS["alarmMin"]:
        return
    row = {"from": a, "to": now, "min": round(mins), "err": str(MMS.get("err") or "")[:200]}
    try:
        with mms_out_path().open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError as e:
        log(f"MMS 끊김 기록 저장 실패: {e}")
    MMS["outs"] = (MMS["outs"] + [row])[-MMS_OUT_KEEP:]
    log(f"✔ MMS 연결 복구 — {row['min']}분 끊김 ({a[5:16].replace('T', ' ')} ~ {now[5:16].replace('T', ' ')})")


def mms_loop(map_path: Path, every: int) -> None:
    MMS.update(on=True, every=every, map=map_path.name, outs=mms_out_load())
    cl, items, mt = None, [], None
    logins = []

    def relogin(x: MMSClient) -> None:
        """30분에 4번 넘게 다시 로그인해야 하면(같은 계정이 다른 곳에서도 로그인 중) 멈춤 → 15분 쉼"""
        now = time.time()
        logins[:] = [t for t in logins if now - t < 1800]
        if len(logins) >= 4:
            raise MMSKicked("같은 MMS 계정이 다른 곳(브라우저 등)에서도 로그인 중이라 서로 로그인을 끊고 있습니다 — 15분 쉬고 다시 시도. Blue365 전용 MMS 계정 권장")
        x.login()
        logins.append(now)
    while True:
        try:
            c = mms_cfg_read()
            if not c:
                raise MMSError("MMS 설정이 없습니다 — 서버 폴더에서 MMS설정.bat (python server.py --mms-setup) 실행")
            if not map_path.exists():
                raise MMSError(f"매칭표가 없습니다: {map_path}")
            m = map_path.stat().st_mtime
            if m != mt:
                items, mt = mms_map_load(map_path), m
                log(f"MMS 매칭표 읽음: {len(items)}개 항목 ({map_path.name})")
            if not items:
                raise MMSError("매칭표에 상태가 ‘매칭’인 줄이 없습니다")
            if cl is None:
                cl = MMSClient(c)
                relogin(cl)
            fmt = c.get("fmt")
            if fmt not in (IMOM_AUTH if cl.imom else MMS_FORMATS):
                fmt, res = mms_probe(cl, sorted({t for it in items for t in it[2]}))
                if not fmt:
                    raise MMSError(f"값 요청 형식을 찾지 못했습니다 ({res}) — " + ("MMS시험.bat 결과를 확인하세요 (IMOM)" if cl.imom else "화면 F12의 getOpcTagValueInRedis Payload 형식이 필요합니다"))
                c["fmt"] = fmt
                mms_cfg_write(c)
            try:
                r = mms_once(cl, items, fmt)
            except MMSKicked:
                raise
            except MMSError:
                relogin(cl)
                r = mms_once(cl, items, fmt)
            if r["got"] == 0:
                cl = None
                raise MMSError("값이 하나도 오지 않았습니다 — 다음 주기에 다시 로그인합니다")
            now = dt.datetime.now().isoformat(timespec="seconds")
            MMSV.update(t=now, vals=r["vals"])
            mmsh_add(r["vals"], dt.datetime.fromisoformat(now))
            mms_up(now)
            MMS.update(ok=True, err="", last=now, fmt=fmt, tags=r["tags"], got=r["got"], items=r["items"], skip=len(items) - r["items"])
        except MMSKicked as e:
            log(f"MMS: {e}")
            MMS.update(ok=False, err=str(e), last=dt.datetime.now().isoformat(timespec="seconds"))
            mms_down(str(e))
            cl = None
            time.sleep(max(0, 900 - every))
            logins.clear()
        except MMSError as e:
            if str(e) != MMS.get("err"):
                log(f"MMS: {e}")
            MMS.update(ok=False, err=str(e), last=dt.datetime.now().isoformat(timespec="seconds"))
            mms_down(str(e))
        except Exception as e:  # noqa: BLE001 — 예상 못 한 오류도 서버는 계속
            log(f"MMS 오류: {e!r}")
            MMS.update(ok=False, err=f"예상 못 한 오류: {e!r}", last=dt.datetime.now().isoformat(timespec="seconds"))
            mms_down(MMS["err"])
            cl = None
        time.sleep(every)


def mms_pw_check(pw: str) -> list:
    """입력한 비밀번호의 ‘모양’만 점검 (값은 화면·파일 어디에도 출력하지 않음)"""
    w = []
    if re.search(r"[\u3131-\u318e\uac00-\ud7a3]", pw):
        w.append("한글이 섞여 있습니다 → 한/영 키가 ‘한글’ 상태에서 입력된 것으로 보입니다 (영문으로 바꾸고 다시 입력)")
    elif re.search(r"[^\x20-\x7e]", pw):
        w.append("영문·숫자·기호가 아닌 글자가 섞여 있습니다 → Ctrl+V 붙여넣기가 글자로 들어갔을 수 있습니다 (직접 타이핑 권장)")
    if pw != pw.strip():
        w.append("앞이나 뒤에 빈칸이 있습니다 → 복사할 때 빈칸이 같이 들어갔을 수 있습니다")
    letters = [ch for ch in pw if ch.isalpha() and ch.isascii()]
    if len(letters) >= 2 and all(ch.isupper() for ch in letters):
        w.append("영문이 모두 대문자입니다 → Caps Lock이 켜져 있지 않은지 확인")
    return w


def mms_pw_input(prompt: str) -> str:
    """비밀번호 입력: 보이지 않게(기본) / 보이게(한/영·오타 확인용, 확인 후 화면 지움)"""
    import getpass
    pw = getpass.getpass(prompt)
    if pw == "v":   # 비밀번호 칸에 v 만 넣으면 보이게 입력
        pw = input("  (보이게 입력 — 주변에 사람이 없는지 확인) 비밀번호: ")
        input("  입력한 글자가 맞는지 확인한 뒤 Enter (화면을 지웁니다)…")
        os.system("cls" if os.name == "nt" else "clear")
    print(f"  입력한 비밀번호: {len(pw)}자 (브라우저에서 쓰는 비밀번호 글자 수와 같은지 확인)")
    for x in mms_pw_check(pw):
        print("  ⚠ " + x)
    return pw


def mms_setup() -> None:
    import getpass
    print("=" * 56)
    print(" Blue365 · MMS 연결 설정 (읽기 전용)")
    print("  아이디·비밀번호는 이 PC의 data/mms.json 에만 저장됩니다.")
    print("  (Windows: 이 PC·이 Windows 사용자만 풀 수 있게 암호화)")
    print("=" * 56)
    old = {}
    try:
        old = mms_cfg_read()
    except MMSError:
        pass
    url = input(f"MMS 주소 (예: http://서버주소/mms-web){' [' + old['url'] + ']' if old.get('url') else ''}: ").strip() or old.get("url", "")
    url = re.sub(r"(#.*|\?.*)$", "", url.strip())          # 브라우저 주소창을 그대로 붙여 넣어도 됨 (#/… · ?… 떼기)
    url = re.sub(r"/(index\.html?|login\.html?)$", "", url, flags=re.I).rstrip("/")
    if not re.match(r"https?://", url):
        sys.exit("MMS 주소는 http:// 로 시작해야 합니다 (브라우저 주소창의 #/ 앞부분, 예: http://서버주소/mms-web).")
    user = input(f"MMS 아이디{' [' + old['user'] + ']' if old.get('user') else ''}: ").strip() or old.get("user", "")
    print("  ※ 비밀번호는 입력해도 화면에 보이지 않습니다. 한/영 키가 ‘영문’, Caps Lock 꺼짐인지 먼저 확인하세요.")
    print("    (붙여넣기보다 직접 타이핑 권장 · 글자를 보면서 넣으려면 비밀번호 칸에 v 만 넣고 Enter)")
    pw = mms_pw_input("MMS 비밀번호: ")
    if not user or not pw:
        sys.exit("아이디와 비밀번호가 필요합니다.")
    c = {"url": url.rstrip("/"), "user": user, "password": pw, "pwHash": "plain"}
    if mms_is_imom(c):
        c["kind"] = "imom"
        print("  ※ 리뉴얼된 MMS(IMOM)로 보고 IMOM 방식으로 로그인합니다. 비밀번호를 여러 번 틀리면 계정이 잠길 수 있습니다.")
        print(f"  ※ 로그인 아이디: {user}  ← 새 MMS(IMOM) 로그인 화면에 넣는 아이디와 대소문자·점(.)까지 같은지 확인")
        if old.get("user") and user == old.get("user") and old.get("kind") != "imom":
            print("    (예전 MMS 아이디를 그대로 쓰고 있습니다 — 새 MMS 아이디가 다르면 끝내고 다시 실행)")
    tries, last = 0, ""
    while True:
        tries += 1
        print("로그인 시험 중…")
        try:
            cl0 = MMSClient(c)
            cl0.login(force=False)
            if cl0.imom and cl0.accounts:
                if len(cl0.accounts) > 1:
                    print("  이 아이디의 MMS 계정이 여러 개입니다:")
                    for i, x in enumerate(cl0.accounts, 1):
                        print(f"   {i}) {x}")
                    k = input("  쓸 계정 번호 [1]: ").strip() or "1"
                    c["account"] = cl0.accounts[int(k) - 1] if k.isdigit() and 1 <= int(k) <= len(cl0.accounts) else cl0.accounts[0]
                else:
                    c["account"] = cl0.accounts[0]
            break
        except MMSAlready:
            print("  ✓ 아이디·비밀번호는 맞습니다. 다만 이 계정이 이미 다른 곳(브라우저 등)에서 로그인되어 있습니다.")
            print("    계속하면 그쪽 MMS 로그인이 끊길 수 있습니다 (MMS는 한 계정 한 곳 로그인으로 보임).")
            print("    ※ 서버가 30초마다 값을 읽으므로, 같은 계정을 브라우저에서도 쓰면 서로 로그인을 끊게 됩니다.")
            print("      Blue365 전용(읽기 전용) MMS 계정을 전산팀에 요청하는 것을 권합니다.")
            if input("    지금은 이 계정으로 계속할까요? (y/N): ").strip().lower() != "y":
                sys.exit("저장하지 않았습니다.")
            try:
                MMSClient(c).login(force=True)
                break
            except MMSError as e:
                print(f"  ✗ {e}")
                last = str(e)
        except MMSError as e:
            print(f"  ✗ {e}")
            last = str(e)
        if c.get("kind") == "imom":
            if tries >= 2:
                sys.exit("2번 실패해 멈춥니다 (계정 잠김 방지). 저장하지 않았습니다.\n  브라우저에서 같은 아이디·비밀번호로 IMOM 로그인이 되는지 먼저 확인하세요.")
            step2 = "2단계" in last
            if step2:
                print("  ※ 1단계(아이디·비밀번호)는 통과했습니다 → 비밀번호 문제가 아니라 로그인 요청 모양 차이로 보입니다.")
                print("    ① 같은 계정이 브라우저에서 로그인 중이면 MMS가 막을 수 있음 → 브라우저 IMOM 로그아웃 후 다시 시험")
                print("    ② 브라우저 F12 → Network → 목록에서 ‘login’ 클릭 → Headers → Request Headers 의")
                print("       terminal-type · i18n-lang 값 확인 (비밀값 아님 — 지금 값: "
                      f"terminal-type={c.get('term') or IMOM_TERM} · i18n-lang={c.get('lang') or 'en-US'})")
                print("   1) 브라우저 로그아웃 후 같은 값으로 다시 시험   2) terminal-type·i18n-lang 값 입력 후 다시 시험   0) 끝내기")
                ch = input("  선택: ").strip()
                if ch == "2":
                    c["term"] = input(f"  terminal-type 값 [{c.get('term') or IMOM_TERM}]: ").strip() or c.get("term") or IMOM_TERM
                    c["lang"] = input(f"  i18n-lang 값 [{c.get('lang') or 'en-US'}]: ").strip() or c.get("lang") or "en-US"
                elif ch != "1":
                    sys.exit("저장하지 않았습니다.")
                continue
            print("  확인할 것: ① 한/영 ‘영문’ · Caps Lock 꺼짐 ② 브라우저 ‘저장된 비밀번호’ 자동 입력이 아니라 직접 타이핑해서 로그인되는지")
            print("            (로그인 칸을 지우고 직접 입력) ③ 아이디 대소문자·점(.)")
            print("   1) 아이디·비밀번호 다시 입력 (비밀번호 칸에 v → 보이게 입력)   0) 끝내기")
            if input("  선택: ").strip() != "1":
                sys.exit("저장하지 않았습니다.")
            c["user"] = input(f"  MMS 아이디 [{c['user']}]: ").strip() or c["user"]
            c.update(password=mms_pw_input("  MMS 비밀번호: "), pwHash="plain")
            continue
        if tries >= 3:
            sys.exit("3번 실패해 멈춥니다 (계정 잠김 방지). 저장하지 않았습니다. 아래 확인 후 다시 실행하세요.\n"
                     "  브라우저에서 MMS 로그인 → F12 Network → login → Payload의 loginPwd 값이\n"
                     "  ① 입력한 비밀번호와 같은지 ② 32자리 영문·숫자인지(MD5) ③ 그 밖의 긴 문자열인지 확인")
        print("  브라우저에서 F12 → Network → login 요청 → Payload 탭의 loginPwd 값을 보고 고르세요 (그 값은 채팅·메일로 보내지 마세요).")
        print("   1) 비밀번호를 다시 입력 (오타·한/영)")
        print("   2) loginPwd가 32자리 영문·숫자 → MD5 방식으로 시험")
        print("   3) loginPwd가 그 밖의 긴 문자열 → 그 값을 그대로 붙여넣기 (서버가 같은 값을 보냄)")
        print("   0) 끝내기")
        ch = input(f"  선택 (남은 시도 {3 - tries}번): ").strip()
        if ch == "1":
            c.update(password=getpass.getpass("  MMS 비밀번호: "), pwHash="plain")
        elif ch == "2":
            c["pwHash"] = "md5"
        elif ch == "3":
            c.update(password=getpass.getpass("  loginPwd 값 붙여넣기 (보이지 않음, 마우스 오른쪽 클릭으로 붙여넣기): ").strip(), pwHash="raw")
        else:
            sys.exit("저장하지 않았습니다.")
    mms_cfg_write(c)
    prot = json.loads(mms_cfg_path().read_text(encoding="utf-8")).get("pwProt")
    print(f"  ✓ 로그인 성공 · 저장: {mms_cfg_path()}")
    print("    비밀번호 보호: " + ("Windows 암호화 (이 PC·이 Windows 사용자만 풀 수 있음)" if prot == "dpapi" else "암호화 안 됨 — 이 폴더 접근 권한을 제한하세요"))
    print("다음: MMS시험.bat (python server.py --mms-test) 로 값이 오는지 확인하세요.")


# ── MMS 태그 추출 (MMS를 건드리지 않음): 크롬이 스스로 기록한 HAR, 또는 F12에서 복사한 요청·응답 글자를 이 PC에서 읽음 ──
#   화면 이름 = 파일 이름. 요청 머리글(Token)·쿠키는 읽지 않고, login/user/auth/token 주소는 건너뜀. 결과 CSV에는 화면·태그·값·설명만.
MMS_SKIP_URL = re.compile(r"login|logout|passw|pwd|auth|token|captcha|/user/", re.I)
MMS_SKIP_KEY = re.compile(r"pwd|pass|token|secret|cookie|session", re.I)
MMS_LABEL_KEY = re.compile(r"^(name|label|desc|description|title|unit|units|unitname|remark|comment|tagdesc|cname|alias|displayname)$", re.I)
MMS_TAG_RX = re.compile(r"[A-Za-z][A-Za-z0-9_#]*(?:\.(?:\[[^\]\n\"]{1,60}\]|[^.\s\"'\\,;:/<>{}\[\]()=?&@]+)){2,}")


def mms_is_tag(x, loose: bool = False) -> bool:
    """MMS(OPC) 태그처럼 보이는 글자: NO6_DCS.L1.L1GROC_25.L1T01_IO_FilteredSignal_Value 같은 꼴"""
    if not isinstance(x, str) or not 6 <= len(x) <= 300 or x.count(".") < 2 or "_" not in x:
        return False
    if not re.match(r"[A-Za-z][A-Za-z0-9_#]*\.", x) or re.search(r"[/\\:@?=,;\"'<>{}]", x):
        return False
    rest = re.sub(r"\[[^\]]*\]", "", x)
    return not re.search(r"\s", rest) or (loose and "[" in x and x == x.strip())


def mms_tags_in(x, depth: int = 0) -> list:
    """요청 내용(JSON·폼·글자)에서 태그 이름 모으기"""
    out = []
    if depth > 8 or x is None:
        return out
    if isinstance(x, str):
        s = x.strip()
        if mms_is_tag(s, True):
            return [s]
        if s[:1] in "[{":
            try:
                return mms_tags_in(json.loads(s), depth + 1)
            except ValueError:
                pass
        if "=" in s and "&" in s or s.count("=") == 1:
            for k, vs in parse_qs(s).items():
                if not MMS_SKIP_KEY.search(k):
                    for v in vs:
                        out += mms_tags_in(v, depth + 1)
            if out:
                return out
        return [m.group(0) for m in MMS_TAG_RX.finditer(s) if mms_is_tag(m.group(0))]
    if isinstance(x, list):
        for v in x:
            out += mms_tags_in(v, depth + 1)
    elif isinstance(x, dict):
        for k, v in x.items():
            if not MMS_SKIP_KEY.search(str(k)):
                out += mms_tags_in(v, depth + 1)
    return out


def mms_desc_in(j) -> dict:
    """응답 JSON에서 태그 옆의 설명·단위 글자 ({tagName: 태그, desc: …} 꼴)"""
    out = {}

    def walk(x, d=0):
        if d > 9:
            return
        if isinstance(x, list):
            for v in x:
                walk(v, d + 1)
        elif isinstance(x, dict):
            ent = [(k, v) for k, v in x.items() if not MMS_SKIP_KEY.search(str(k))]
            tk = next((v for _, v in ent if mms_is_tag(v, True)), None)
            if tk:
                ds = [f"{k}={v.strip()}" for k, v in ent if v != tk and MMS_LABEL_KEY.match(str(k)) and isinstance(v, str) and v.strip() and len(v) <= 80 and not mms_is_tag(v)]
                if ds and tk not in out:
                    out[tk] = " · ".join(ds)
            for k, v in ent:
                if mms_is_tag(k, True) and isinstance(v, dict):
                    ds = [f"{q}={s.strip()}" for q, s in v.items() if MMS_LABEL_KEY.match(str(q)) and isinstance(s, str) and s.strip() and len(s) <= 80]
                    if ds and k not in out:
                        out[k] = " · ".join(ds)
                if isinstance(v, (dict, list)):
                    walk(v, d + 1)
    walk(j)
    return out


def mms_har_read(path: Path) -> list:
    """HAR 또는 글자 파일 → [(요청 주소, 요청 태그, 응답 JSON 또는 None)]"""
    raw = path.read_bytes()
    txt = raw.decode("utf-8-sig", errors="replace")
    pairs = []
    try:
        j = json.loads(txt)
    except ValueError:
        j = None
    ents = (j.get("log") or {}).get("entries") if isinstance(j, dict) and isinstance(j.get("log"), dict) else None
    if isinstance(ents, list):                       # HAR: 머리글·쿠키는 보지 않음
        for e in ents:
            rq, rs = e.get("request") or {}, e.get("response") or {}
            url = str(rq.get("url") or "")
            if MMS_SKIP_URL.search(url):
                continue
            pd = rq.get("postData") or {}
            body = pd.get("text")
            if body is None and pd.get("params"):
                body = {str(x.get("name")): x.get("value") for x in pd["params"] if isinstance(x, dict)}
            ct = rs.get("content") or {}
            rtxt = ct.get("text") or ""
            if ct.get("encoding") == "base64":
                try:
                    rtxt = base64.b64decode(rtxt).decode("utf-8", errors="replace")
                except ValueError:
                    rtxt = ""
            try:
                rj = json.loads(rtxt) if rtxt.strip()[:1] in "[{" else None
            except ValueError:
                rj = None
            tags = mms_tags_in(body)
            if tags or (rj is not None and mms_tags_in(rj)):
                pairs.append((urlparse(url).path, tags, rj))
    else:                                            # 복사한 글자: Payload(요청)·Response(응답)를 이어 붙인 것 — JSON 덩어리마다 읽음
        blobs, dec, i = [], json.JSONDecoder(), 0
        while i < len(txt):
            k = min([x for x in (txt.find("{", i), txt.find("[", i)) if x >= 0] or [-1])
            if k < 0:
                break
            try:
                o, e = dec.raw_decode(txt, k)
                blobs.append(o)
                i = e
            except ValueError:
                i = k + 1
        tags = list(dict.fromkeys(t for o in blobs for t in mms_tags_in(o))) or sorted(set(mms_tags_in(txt)))
        if not blobs:
            pairs.append(("(복사한 글자)", tags, None))
        for o in blobs or []:
            pairs.append(("(복사한 글자)", tags, o))
    return pairs


MMS_TAG_EXT = (".har", ".txt", ".json")


def mms_har_scan(folder: Path, say=print) -> tuple:
    """폴더의 *.har · *.txt · *.json (파일 이름 = 화면 이름) → ({태그: 정보}, [(파일, 태그 수 또는 오류)])"""
    files = sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in MMS_TAG_EXT)
    if not files:
        raise MMSError(f"{folder} 에 .har · .txt · .json 파일이 없습니다")
    T, per = {}, []
    for f in files:
        scr = f.stem
        try:
            pairs = mms_har_read(f)
        except OSError as e:
            say(f"  ✗ {f.name}: 읽지 못함 ({e})")
            per.append((f.name, f"읽지 못함 ({e})"))
            continue
        nt = set()
        for api, tags, rj in pairs:
            asked = list(dict.fromkeys(tags + (mms_tags_in(rj) if rj is not None and not tags else [])))
            vals = mms_extract(rj, asked) if rj is not None and asked else {}
            if rj is not None and len(asked) > 1:       # 응답이 값만 차례로 오는 꼴 ([1.2, 3.4, …])
                arr = rj.get("data") if isinstance(rj, dict) else rj
                if isinstance(arr, list) and len(arr) == len(asked) and all(_mnum(v) is not None for v in arr):
                    for t, v in zip(asked, arr):
                        vals.setdefault(t, _mnum(v))
            desc = mms_desc_in(rj) if rj is not None else {}
            for t in asked:
                r = T.setdefault(t, {"scr": {}, "n": 0, "v": None, "lo": None, "hi": None, "desc": "", "api": api})
                r["scr"][scr] = 1
                nt.add(t)
                if t in vals:
                    v = vals[t]
                    r["n"] += 1
                    r["v"] = v
                    r["lo"] = v if r["lo"] is None else min(r["lo"], v)
                    r["hi"] = v if r["hi"] is None else max(r["hi"], v)
                if desc.get(t) and not r["desc"]:
                    r["desc"] = desc[t]
        say(f"  {f.name}: 태그 {len(nt)}개")
        per.append((f.name, len(nt)))
    return T, per


def mms_har_csv(T: dict, out_dir: Path) -> Path:
    import csv
    stamp = dt.datetime.now().strftime("%Y%m%d_%H%M")
    out = out_dir / f"MMS_screen_tags_{stamp}.csv"
    with open(out, "w", encoding="utf-8-sig", newline="") as fp:
        w = csv.writer(fp)
        w.writerow(["화면(메뉴)", "태그", "최근 값", "최소", "최대", "받은 횟수", "설명(MMS)", "화면 글자", "요청 주소", "처음 본 시각", "마지막 시각", "같은 태그가 나온 화면 수"])
        rows = [[s, t, r["v"], r["lo"], r["hi"], r["n"], r["desc"], "", r["api"], "", "", len(r["scr"])] for t, r in T.items() for s in r["scr"]]
        for row in sorted(rows, key=lambda x: (x[0], x[1])):
            w.writerow(["" if v is None else v for v in row])
    return out


def mms_har(folder: Path, out_dir: Path = None) -> Path:
    """폴더 → MMS_screen_tags_날짜.csv"""
    T, _ = mms_har_scan(folder)
    out = mms_har_csv(T, out_dir or folder)
    print(f"  → 태그 {len(T)}개 (값 받은 태그 {sum(1 for r in T.values() if r['n'])}개) · {out}")
    return out


def mms_har_cli(folder: Path) -> None:
    print(f"MMS 태그 추출 (MMS에 접속하지 않음) · 폴더 {folder}")
    folder.mkdir(exist_ok=True)
    try:
        out = mms_har(folder)
    except MMSError as e:
        sys.exit(f"  ✗ {e}\n  사용법은 README ‘MMS 태그 추출’ — 화면마다 HAR 또는 복사한 글자를 화면 이름으로 저장해 이 폴더에 넣으세요.")
    hars = [p for p in folder.iterdir() if p.suffix.lower() == ".har"]
    if hars:
        print(f"\n  ※ HAR 파일 {len(hars)}개에는 MMS 로그인 정보(Token·쿠키)가 들어 있습니다. 결과 CSV에는 없습니다.")
        try:
            a = input("    HAR 파일을 지금 지울까요? (Y/n) ").strip().lower()
        except EOFError:
            a = "n"
        if a in ("", "y", "yes", "ㅛ"):
            for p in hars:
                p.unlink()
            print("    지웠습니다.")
        else:
            print("    직접 지워 주세요 (공유 폴더·메일로 보내지 마세요).")
    print(f"\n  결과 파일: {out.name} — 이 파일을 Blue365 담당(Claude 대화)에 보내 주세요.")


# ---- 앱 ‘MMS 태그 추출’ (관리자): 붙여넣은 글자·HAR을 폴더에 두고 → 읽기 → 매칭표 점검·7호 후보
MMS_PATHS = {"map": ROOT / MMS_MAP_NAME, "har": ROOT / "MMS태그추출"}
MMSTAG = {"last": None}
MMSTAG_LOCK = threading.Lock()
MMS_EQ_PAIR = re.compile(r"^(K|PH|RM|CML|RS)([67])(\d?)$")


# ---------------------------------------------------------------------------
# MMS 구조 분석 (2026-12-15, MMS 리뉴얼 대응) — HAR에서 ‘API 주소·보내는 모양·받는 모양’만 뽑은 보고서
#   MMS에 접속하지 않음. 비밀번호·토큰·쿠키·실제 태그 이름·값은 보고서에 넣지 않음 (글자 모양만: 영문→A, 숫자→9, 한글·한자→가)
#   보고서(MMS_API_구조_날짜.txt)는 개발 담당에게 보내도 되는 내용만 담음. HAR 파일은 확인 후 지우기
# ---------------------------------------------------------------------------
MMS_API_SECRET = re.compile(r"pass|pwd|token|auth|cookie|session|secret|sign|key|ticket|captcha|credential|jwt", re.I)
MMS_API_STATIC = re.compile(r"\.(js|css|png|jpe?g|gif|svg|ico|woff2?|ttf|eot|map|html?|mp4|flv|webp)(\?|$)", re.I)


def _api_shape(s: str, n: int = 24) -> str:
    """글자 모양만: 영문 A · 숫자 9 · 한글/한자 가 · 기호는 그대로 (실제 이름은 남기지 않음)"""
    out = []
    for ch in s[:n]:
        if ch.isascii() and ch.isalpha():
            out.append("A")
        elif ch.isdigit():
            out.append("9")
        elif ord(ch) > 0x2E80:
            out.append("가")
        else:
            out.append(ch)
    return "".join(out) + ("…" if len(s) > n else "")


def _api_leaf(k: str, v):
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "참/거짓"
    if isinstance(v, (int, float)):
        return "<숫자>"
    s = str(v)
    if MMS_API_SECRET.search(k or ""):
        kind = "32자리 16진수(MD5로 보임)" if re.fullmatch(r"[0-9a-fA-F]{32}", s) else "64자리 16진수(SHA-256으로 보임)" if re.fullmatch(r"[0-9a-fA-F]{64}", s) else f"{len(s)}자"
        return f"<숨김 · {kind}>"
    if _mnum(s) is not None:
        return "<숫자 글자>"
    if re.fullmatch(r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d(:\d\d)?(\.\d+)?Z?", s):
        return "<날짜시각>"
    return f"\"{_api_shape(s)}\""


def _api_tree(x, k: str = "", depth: int = 0, lines=None, pad: str = "  "):
    """JSON 구조를 들여쓴 줄로 (배열은 길이와 첫 항목만)"""
    lines = [] if lines is None else lines
    ind = pad * depth
    if depth > 6:
        lines.append(f"{ind}…")
        return lines
    if isinstance(x, dict):
        for kk, vv in list(x.items())[:40]:
            if isinstance(vv, (dict, list)):
                lines.append(f"{ind}{kk}: {'{…}' if isinstance(vv, dict) else f'[배열 {len(vv)}개]'}")
                _api_tree(vv, kk, depth + 1, lines, pad)
            else:
                lines.append(f"{ind}{kk}: {_api_leaf(kk, vv)}")
        if len(x) > 40:
            lines.append(f"{ind}… (키 {len(x) - 40}개 더)")
    elif isinstance(x, list):
        if x:
            nums = sum(1 for v in x if isinstance(v, (int, float)) and not isinstance(v, bool))
            if nums == len(x):
                lines.append(f"{ind}(숫자 {nums}개)")
            else:
                lines.append(f"{ind}[첫 항목]")
                _api_tree(x[0], k, depth + 1, lines, pad)
    else:
        lines.append(f"{ind}{_api_leaf(k, x)}")
    return lines


def _api_count_nums(x, depth: int = 0) -> int:
    if depth > 8:
        return 0
    if isinstance(x, dict):
        return sum(_api_count_nums(v, depth + 1) for v in x.values())
    if isinstance(x, list):
        return sum(_api_count_nums(v, depth + 1) for v in x)
    return 1 if (isinstance(x, (int, float)) and not isinstance(x, bool)) or (isinstance(x, str) and _mnum(x) is not None) else 0


def _api_json(txt):
    if not isinstance(txt, str) or txt.strip()[:1] not in "[{":
        return None
    try:
        return json.loads(txt)
    except ValueError:
        return None


def mms_api_scan(folder: Path) -> str:
    files = sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() == ".har")
    if not files:
        raise MMSError(f"{folder} 에 .har 파일이 없습니다")
    seen, ws, order = {}, {}, []
    for f in files:
        try:
            j = json.loads(f.read_bytes().decode("utf-8-sig", errors="replace"))
            ents = j["log"]["entries"]
        except (OSError, ValueError, KeyError, TypeError) as e:
            raise MMSError(f"{f.name}: HAR로 읽지 못함 ({type(e).__name__})") from None
        for e in ents:
            rq, rs = e.get("request") or {}, e.get("response") or {}
            u = urlparse(str(rq.get("url") or ""))
            if MMS_API_STATIC.search(u.path) or u.scheme not in ("http", "https", "ws", "wss"):
                continue
            msgs = e.get("_webSocketMessages")
            if msgs is not None or u.scheme in ("ws", "wss") or (rs.get("status") == 101):
                w = ws.setdefault(u.path, {"n": 0, "send": None, "recv": None, "files": set()})
                w["files"].add(f.stem)
                for m in msgs or []:
                    w["n"] += 1
                    d = str(m.get("data") or "")
                    body = d.split("\n\n", 1)[1].rstrip("\x00") if "\n\n" in d else d   # STOMP: 머리글 \n\n 본문
                    head = d.split("\n", 1)[0][:20] if "\n\n" in d else ""
                    jj = _api_json(body)
                    hdr = [ln.split(":", 1) for ln in d.split("\n\n", 1)[0].split("\n")[1:12] if ":" in ln] if "\n\n" in d else []
                    hdr = [f"{a}: " + ("<숨김>" if MMS_API_SECRET.search(a) else _api_shape(b, 60)) for a, b in hdr]   # STOMP 머리글 (destination 등) — 값은 모양만
                    key = "send" if m.get("type") == "send" else "recv"
                    if w[key] is None or (jj is not None and w[key][1] is None):
                        w[key] = (head, jj, len(d), hdr)
                continue
            ct = (rs.get("content") or {})
            rtxt = ct.get("text") or ""
            if ct.get("encoding") == "base64":
                try:
                    rtxt = base64.b64decode(rtxt).decode("utf-8", errors="replace")
                except ValueError:
                    rtxt = ""
            rj = _api_json(rtxt)
            mtype = str(ct.get("mimeType") or "")
            if rj is None and "json" not in mtype:
                continue
            k = (str(rq.get("method") or "GET"), u.path)
            pd = rq.get("postData") or {}
            body = _api_json(pd.get("text")) if pd.get("text") else ({str(x.get("name")): x.get("value") for x in pd.get("params") or [] if isinstance(x, dict)} or None)
            hd = sorted({str(h.get("name")) + (f"={str(h.get('value'))[:40]}" if str(h.get("name", "")).lower() in ("terminal-type", "i18n-lang", "x-requested-with") else "")
                         for h in rq.get("headers") or [] if isinstance(h, dict) and not str(h.get("name", "")).startswith(":")})
            r = seen.get(k)
            if r is None:
                r = seen[k] = {"n": 0, "files": set(), "q": sorted(parse_qs(u.query).keys()), "hd": hd, "ctype": next((str(h.get("value")) for h in rq.get("headers") or [] if str(h.get("name", "")).lower() == "content-type"), ""),
                               "body": body, "raw": (pd.get("text") or "")[:0], "resp": rj, "status": rs.get("status"), "nums": _api_count_nums(rj), "host": f"{u.scheme}://{{주소}}"}
                order.append(k)
            r["n"] += 1
            r["files"].add(f.stem)
            nn = _api_count_nums(rj)
            if nn > r["nums"]:       # 값이 가장 많이 든 응답을 예시로
                r["resp"], r["nums"], r["body"] = rj, nn, body if body is not None else r["body"]
    L = ["Blue365 · MMS API 구조 보고서 (비밀번호·토큰·쿠키·실제 태그 이름·값 없음 — 글자 모양만 표시)",
         f"만든 때 {dt.datetime.now():%Y-%m-%d %H:%M} · HAR {len(files)}개: {', '.join(p.stem for p in files)}",
         "표기: 영문→A · 숫자→9 · 한글/한자→가 · <숫자> = 숫자 값 · <숨김> = 비밀번호·토큰 등", ""]
    login = [k for k in order if re.search(r"login|signin|auth", k[1], re.I)]
    valq = sorted(order, key=lambda k: -seen[k]["nums"])[:5]
    L.append("■ 요약")
    L.append(f"  JSON 요청 {len(order)}종 · 웹소켓 {len(ws)}개")
    L.append("  로그인으로 보이는 요청: " + (", ".join(f"{m} {p}" for m, p in login) or "없음 (로그인 화면부터 HAR을 저장했는지 확인)"))
    L.append("  숫자 값이 많은 응답(값 요청 후보): " + ", ".join(f"{m} {p} ({seen[(m, p)]['nums']}개)" for m, p in valq if seen[(m, p)]["nums"]))
    L.append("")
    for k in sorted(order, key=lambda k: (k not in login, -seen[k]["nums"])):
        r = seen[k]
        L.append(f"■ {k[0]} {r['host']}{k[1]}   (HTTP {r['status']} · {r['n']}회 · 화면: {', '.join(sorted(r['files']))})")
        if r["q"]:
            L.append(f"  주소 뒤 ?항목: {', '.join(r['q'])} (값 숨김)")
        L.append(f"  요청 머리글 이름: {', '.join(r['hd'])}" + (f"  · Content-Type: {r['ctype']}" if r["ctype"] else ""))
        if r["body"] is not None:
            L.append("  보내는 모양:")
            L += ["    " + x for x in _api_tree(r["body"])[:60]]
        L.append(f"  받는 모양 (숫자 값 {r['nums']}개):")
        L += ["    " + x for x in _api_tree(r["resp"])[:80]]
        L.append("")
    for p, w in ws.items():
        L.append(f"■ 웹소켓 {{주소}}{'/'.join(_api_shape(x, 40) if re.search(r'\d', x) else x for x in p.split('/'))}   (메시지 {w['n']}개 · 화면: {', '.join(sorted(w['files']))})")
        for key, nm in (("send", "보낸 메시지"), ("recv", "받은 메시지")):
            if w[key]:
                head, jj, ln, hdr = w[key]
                L.append(f"  {nm} 예시 ({ln}자{' · STOMP ' + head if head and re.fullmatch(r'[A-Z]+', head) else ''}):")
                L += ["    " + x for x in hdr]
                L += ["    " + x for x in (_api_tree(jj)[:60] if jj is not None else ["(JSON 아님)"])]
        L.append("")
    return "\n".join(L)


def mms_api_cli(folder: Path) -> None:
    print(f"MMS API 구조 분석 (MMS에 접속하지 않음) · 폴더 {folder}")
    folder.mkdir(exist_ok=True)
    try:
        rep = mms_api_scan(folder)
    except MMSError as e:
        sys.exit(f"  ✗ {e}\n  사용법: 브라우저 F12 → Network → (Preserve log 켜기) → 로그인 → 값이 나오는 화면 열기 → 다운로드 아이콘(Export HAR) → 이 폴더에 저장")
    out = folder / f"MMS_API_구조_{dt.datetime.now():%Y%m%d_%H%M}.txt"
    out.write_text(rep, encoding="utf-8-sig")
    print(rep[:1500] + ("\n…" if len(rep) > 1500 else ""))
    print(f"\n  → 보고서: {out}")
    print("  이 보고서에는 비밀번호·토큰·쿠키·실제 태그 이름·값이 없습니다. 이 파일만 보내 주세요.")
    hars = [p for p in folder.iterdir() if p.suffix.lower() == ".har"]
    print(f"  ※ HAR 파일 {len(hars)}개에는 로그인 정보(토큰·쿠키, 비밀번호가 들어갈 수도 있음)가 있습니다. 절대 보내지 마세요.")
    try:
        a = input("    HAR 파일을 지금 지울까요? (Y/n) ").strip().lower()
    except EOFError:
        a = "n"
    if a in ("", "y", "yes", "ㅛ"):
        for p in hars:
            p.unlink()
        print("    지웠습니다.")


def mms_map_rows(path: Path) -> list:
    """매칭표의 모든 줄 (상태 무관) → [{eq, name, key, label, unit, status, tags, calc}]"""
    sheets = read_xlsx(path.read_bytes())
    rows = sheets.get("매칭표") or next(iter(sheets.values()), [])
    hi = next((i for i, r in enumerate(rows[:20]) if r and "설비 ID" in [str(x or "").strip() for x in r]), None)
    if hi is None:
        raise MMSError(f"{path.name}: ‘설비 ID’ 머리글을 찾지 못했습니다")
    H = {str(x or "").strip(): j for j, x in enumerate(rows[hi])}
    out = []
    for r in rows[hi + 1:]:
        g = lambda k: str(r[H[k]]).strip() if k in H and H[k] < len(r) and r[H[k]] is not None else ""
        if not (g("설비 ID") and g("항목 키")):
            continue
        out.append({"eq": g("설비 ID"), "name": g("Blue365 설비"), "key": g("항목 키"), "label": g("Blue365 항목"), "unit": g("단위"),
                    "status": g("상태"), "calc": g("계산"), "tags": [t.strip() for t in re.split(r"[\n;]+", g("MMS 태그")) if t.strip()]})
    return out


def mms_mirror_seg(seg: str, to7: bool) -> str:
    """6호 ↔ 7호 이름 규칙: L1·K1·E1·G1·H1·M1 ↔ L2·K2·…, 석탄밀 S2(#5) ↔ S1(#4), CM5 ↔ CM4"""
    seg = seg.replace("G1H1", "G2H2") if to7 else seg.replace("G2H2", "G1H1")
    if to7:
        seg = re.sub(r"(?<![A-Z0-9])([LKEGHM])1(?=[A-Z_.]|$)", r"\g<1>2", seg)
        seg = re.sub(r"(?<![A-Z0-9])S2(?=[A-Z_.]|$)", "S1", seg)
        return seg.replace("CM5", "CM4")
    seg = re.sub(r"(?<![A-Z0-9])([LKEGHM])2(?=[A-Z_.]|$)", r"\g<1>1", seg)
    seg = re.sub(r"(?<![A-Z0-9])S1(?=[A-Z_.]|$)", "S2", seg)
    return seg.replace("CM4", "CM5")


def mms_mirror_find(tag: str, to7: bool, T: dict) -> str | None:
    """다른 호기의 같은 계기 태그를 추출 결과에서 찾음 (그룹 번호 GROC_nn 은 달라도 됨)"""
    p = tag.split(".")
    if len(p) < 3 or not re.match(r"NO[67]_DCS$", p[0], re.I):
        return None
    plant = "NO7_DCS" if to7 else "NO6_DCS"
    area, last = mms_mirror_seg(p[1], to7), mms_mirror_seg(p[-1], to7)
    exact = ".".join([plant, area] + [mms_mirror_seg(x, to7) for x in p[2:]])
    if exact in T:
        return exact
    hit = [t for t in T if t.split(".")[0] == plant and len(t.split(".")) == len(p) and t.split(".")[1] == area and t.split(".")[-1] == last]
    return hit[0] if len(hit) == 1 else None


def _mms_val(T, t):
    r = T.get(t)
    return None if not r else r["v"]


def mms_tag_check(T: dict, rows: list) -> dict:
    """추출 결과 × 매칭표 → 값 확인(이미 넣은 태그) · 후보(다른 호기 같은 계기)"""
    found, cand = [], []
    by = {(r["eq"], r["key"]): r for r in rows}
    for r in rows:
        tv = [{"t": t, "v": _mms_val(T, t), "in": t in T} for t in r["tags"]]
        if any(x["in"] for x in tv):
            res = None
            if all(x["v"] is not None for x in tv):
                try:
                    res = mms_calc_fn(r["calc"])([x["v"] for x in tv])
                except Exception:
                    res = None
            found.append(dict({k: r[k] for k in ("eq", "name", "key", "label", "unit", "status", "calc")}, tags=tv, res=res))
            continue
        if r["status"] not in ("태그 수집 필요", "확인 필요"):
            continue
        m = MMS_EQ_PAIR.match(r["eq"])
        if not m:
            continue
        other = m.group(1) + ("7" if m.group(2) == "6" else "6") + m.group(3)
        src = by.get((other, r["key"]))
        if not src or not src["tags"] or src["status"] not in ("매칭", "사용", "확인 필요"):
            continue
        to7 = m.group(2) == "7"
        hits = [mms_mirror_find(t, to7, T) for t in src["tags"]]
        if all(hits):
            vals = [_mms_val(T, h) for h in hits]
            res = None
            if all(v is not None for v in vals):
                try:
                    res = mms_calc_fn(src["calc"])(vals)
                except Exception:
                    res = None
            cand.append(dict({k: r[k] for k in ("eq", "name", "key", "label", "unit", "status")}, src=other, srcStatus=src["status"], calc=src["calc"],
                             tags=[{"t": h, "v": v, "in": True} for h, v in zip(hits, vals)], res=res))
    return {"found": found, "cand": cand}


def mms_tag_files(folder: Path) -> list:
    if not folder.exists():
        return []
    out = []
    for p in sorted(folder.iterdir(), key=lambda x: x.name):
        if p.is_file() and (p.suffix.lower() in MMS_TAG_EXT or re.match(r"MMS_screen_tags_\d{8}_\d{4}\.csv$", p.name)):
            st = p.stat()
            out.append({"name": p.name, "size": st.st_size, "at": dt.datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
                        "kind": "csv" if p.suffix.lower() == ".csv" else "har" if p.suffix.lower() == ".har" else "txt"})
    return out


def mms_tag_name(name: str) -> str:
    """붙여넣기 화면 이름 → 안전한 파일 이름 (폴더 밖·숨김 파일 불가)"""
    n = re.sub(r"[^0-9A-Za-z가-힣 ._()+\-]", "_", str(name or "")).strip(" .")[:80]
    if not n:
        raise ValueError("화면 이름을 넣어 주세요 (예: NO6_COAL_MILL_overview)")
    return n


def mms_tag_run() -> dict:
    """폴더 읽기 → CSV 저장 + 매칭표 점검 (MMS에는 접속하지 않음)"""
    folder = MMS_PATHS["har"]
    folder.mkdir(exist_ok=True)
    T, per = mms_har_scan(folder, say=lambda *_: None)
    out = mms_har_csv(T, folder)
    res = {"at": dt.datetime.now().isoformat(timespec="seconds"), "csv": out.name, "tags": len(T), "withVal": sum(1 for r in T.values() if r["n"]),
           "files": [{"name": n, "tags": c if isinstance(c, int) else None, "err": None if isinstance(c, int) else c} for n, c in per],
           "map": MMS_PATHS["map"].name, "mapErr": None, "found": [], "cand": []}
    try:
        res.update(mms_tag_check(T, mms_map_rows(MMS_PATHS["map"])))
    except (OSError, MMSError, zipfile.BadZipFile, KeyError) as e:
        res["mapErr"] = f"매칭표를 읽지 못해 점검은 빠짐 ({str(e)[:120]})"
    MMSTAG["last"] = res
    return res


def mms_test(map_path: Path) -> None:
    print(f"MMS 시험 · 매칭표 {map_path}")
    try:
        c = mms_cfg_read()
        if not c:
            sys.exit("MMS 설정이 없습니다. 먼저 MMS설정.bat (python server.py --mms-setup)")
        items = mms_map_load(map_path)
        print(f"  매칭표: 상태 ‘매칭’ {len(items)}개 항목")
        if not items:
            sys.exit("  상태가 ‘매칭’인 줄이 없습니다.")
        cl = MMSClient(c)
        cl.login()
        print("  ✓ 로그인" + (f" (IMOM · 계정 {len(cl.accounts)}개 · 조직 번호 받음)" if cl.imom else " (※ 같은 계정으로 브라우저에서 MMS를 보고 있었다면 그쪽 로그인이 끊길 수 있습니다)"))
        tags = sorted({t for it in items for t in it[2]})
        fmt, res = mms_probe(cl, tags)
        for f, n in res.items():
            print(f"    형식 {f:12s}: {n if isinstance(n, int) else '오류 — ' + n}")
        if not fmt:
            sys.exit("  ✗ 값이 오는 형식을 찾지 못했습니다. " + ("IMOM: 위 오류 내용과 MMS구조분석 보고서(최신)를 보내 주세요." if cl.imom else "F12 → getOpcTagValueInRedis → Payload·Preview 형식을 알려 주세요."))
        c["fmt"] = fmt
        mms_cfg_write(c)
        r = mms_once(cl, items, fmt)
        print(f"  ✓ 형식 ‘{fmt}’ 저장 · 태그 {r['tags']}개 중 {r['got']}개 값 받음 · 화면 항목 {r['items']}/{len(items)}개")
        for eid, kv in r["vals"].items():
            print("    " + eid + ": " + ", ".join(f"{k}={v:g}" for k, v in kv.items()))
        got = cl.values(tags, fmt)
        bad = [it for it in items if it[1] not in r["vals"].get(it[0], {})]
        if bad:
            print(f"  화면에 안 나오는 항목 {len(bad)}개:")
            for eid, key, ts, fn, calc in bad:
                raw = [got.get(t) for t in ts]
                why = "태그 값 없음" if None in raw else f"계산 ‘{calc}’ 범위 밖"
                print(f"    - {eid} {key}: {why} · 받은 값 {', '.join('—' if v is None else f'{v:g}' for v in raw)}")
        miss = sorted(set(tags) - set(got))
        if miss:
            print(f"  값이 안 온 태그 {len(miss)}개 (태그 이름 확인):")
            for t in miss[:20]:
                print("    - " + t)
    except MMSError as e:
        sys.exit(f"  ✗ {e}")


# ---------------------------------------------------------------------------
# 원료 야드 재고 (석회석/부원료 재고현황 · 근무조 3차 00~08 / 1차 08~16 / 2차 16~24) — 현장 제공 2026-11-25
#   1-5K 1Yard·2Yard → 기존 프리블렌딩 Y1·Y2 (PBA1·PBA2), 6-7K → 신설 Y1·Y2 (PBB1·PBB2), S=적재 R=사용, 구치장 = 기존 서브 야적장
#   들어오는 길: 데이터 창 직접 입력(편집 권한 + 비밀번호) 또는 구글 드라이브 폴더의 JSON(Apps Script가 시트를 읽어 저장, --yard-watch)
# ---------------------------------------------------------------------------
YARD_IDS = ("PBA1", "PBA2", "PBB1", "PBB2")
YARD_DIR_NAME = "Blue365 원료재고"
YWATCH = {"on": False, "folder": "", "every": 0, "last": None, "ok": None, "err": "", "got": None}


def ships_path() -> Path:
    return STORE.dir / "ships.json"


def ships_read() -> dict:
    """선박 등록부 {선박명(대문자): {imo, mmsi, note, by, at}} — 선박 위치 탭의 ‘위치 보기’ 바로가기용"""
    try:
        with SETTINGS_LOCK:
            d = json.loads(ships_path().read_text("utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def ship_key(name) -> str:
    return re.sub(r"\s+", " ", str(name or "")).strip().upper()[:60]


SHIP_NUM = {"loa": (1, 500), "beam": (1, 100), "depth": (1, 60), "draft": (0.5, 30), "dwt": (100, 500000),
            "gt": (100, 300000), "cap": (100, 500000), "built": (1950, 2100), "speed": (1, 30)}
SHIP_TXT = {"type": 20, "flag": 20, "owner": 30}


def ships_put(name, b: dict, by: str) -> dict:
    """한 척 등록·수정 — IMO 7자리·MMSI 9자리·영문명(검색어)·규격(길이·폭·깊이·흘수 m, DWT·GT·적재 용량 t, 건조 연도, 속력 kn)·선종·선적·선사.
    폼이 모든 칸을 보내므로 통째로 바꿈. 모두 비우면 지움"""
    k = ship_key(name)
    if not k or not re.fullmatch(r"[0-9A-Z가-힣 .\-()/&']+", k):
        raise ValueError("선박명을 확인해 주세요")
    b = b if isinstance(b, dict) else {}
    imo = re.sub(r"\D", "", str(b.get("imo") or ""))
    mmsi = re.sub(r"\D", "", str(b.get("mmsi") or ""))
    if imo and len(imo) != 7:
        raise ValueError("IMO 번호는 숫자 7자리입니다")
    if mmsi and len(mmsi) != 9:
        raise ValueError("MMSI는 숫자 9자리입니다")
    rec = {"imo": imo, "mmsi": mmsi, "en": re.sub(r"[^A-Z0-9 .\-]", "", str(b.get("en") or "").upper()).strip()[:40]}
    for f, n in SHIP_TXT.items():
        rec[f] = re.sub(r"[<>`\"\\]", "", str(b.get(f) or "")).strip()[:n]
    names = {"loa": "길이", "beam": "폭", "depth": "깊이", "draft": "흘수", "dwt": "DWT", "gt": "총톤수", "cap": "적재 용량", "built": "건조 연도", "speed": "속력"}
    for f, (lo, hi) in SHIP_NUM.items():
        v = str(b.get(f) if b.get(f) is not None else "").replace(",", "").strip()
        if not v:
            rec[f] = None
            continue
        try:
            x = float(v)
        except ValueError:
            raise ValueError(f"{names[f]} 값을 숫자로 넣어 주세요")
        if not lo <= x <= hi:
            raise ValueError(f"{names[f]} 값이 범위({lo}~{hi}) 밖입니다")
        rec[f] = int(x) if f in ("built", "dwt", "gt", "cap") else round(x, 2)
    empty = not any(v for v in rec.values())
    with SETTINGS_LOCK:
        try:
            d = json.loads(ships_path().read_text("utf-8"))
            d = d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            d = {}
        if empty:
            d.pop(k, None)
        else:
            d[k] = dict(rec, by=by[:40], at=dt.datetime.now().isoformat(timespec="seconds"))
        if len(d) > 500:
            raise ValueError("등록 선박이 너무 많습니다 (500척까지)")
        tmp = ships_path().with_suffix(".tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), "utf-8")
        os.replace(tmp, ships_path())
    return d


def voyages_path() -> Path:
    return STORE.dir / "ship_voyages.json"


def voyages_read() -> dict:
    """선박 항차 기록 {키: {...}} — 출하속보가 올 때마다 선박 줄을 모아 둠 (직전 화물량·평균 선적량·평균 선적 시간용)"""
    try:
        with SETTINGS_LOCK:
            d = json.loads(voyages_path().read_text("utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


ISO_MIN = re.compile(r"\d{4}-\d{2}-\d{2}(T\d{2}:\d{2})?")


def voyages_put(date: str, vessels) -> int:
    """속보 한 장의 선박 줄 → 항차 기록. 키 = 항구|선박명|접안일(없으면 입항 예정일·속보일). 같은 항차는 빈 칸 아닌 값으로 덮어씀"""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(date or "")) or not isinstance(vessels, list):
        return 0
    iso = lambda x: str(x)[:16] if x and ISO_MIN.fullmatch(str(x)[:16] if "T" in str(x) else str(x)[:10]) else None
    txt = lambda x, n: re.sub(r"[<>`\"\\]", "", str(x or "")).strip()[:n]
    n = 0
    with SETTINGS_LOCK:
        try:
            h = json.loads(voyages_path().read_text("utf-8"))
            h = h if isinstance(h, dict) else {}
        except (OSError, ValueError):
            h = {}
        for v in vessels[:80]:
            if not isinstance(v, dict) or v.get("port") not in ("sc", "dh"):
                continue
            name = ship_key(v.get("name"))
            if not name or not re.fullmatch(r"[0-9A-Z가-힣 .\-()/&']+", name):
                continue
            t = v.get("t") if isinstance(v.get("t"), dict) else {}
            tt = {k: iso(t.get(k)) for k in ("접안", "착수", "완료", "출항") if iso(t.get(k))}
            day = (tt.get("접안") or iso(v.get("eta")) or date)[:10]
            key = f"{v['port']}|{name}|{day}"
            try:
                qty = float(v.get("qty")) if v.get("qty") not in (None, "") else None
                qty = qty if qty is None or 0 < qty < 500000 else None
            except (TypeError, ValueError):
                qty = None
            rec = {"port": v["port"], "name": txt(v.get("name"), 60), "cargo": txt(v.get("cargo"), 20), "qty": qty,
                   "berth": txt(v.get("berth"), 6), "dest": txt(v.get("dest"), 40), "note": txt(v.get("note"), 60),
                   "t": tt, "eta": iso(v.get("eta")), "etd": iso(v.get("etd")), "date": date}
            old = h.get(key) or {}
            for f, x in rec.items():
                if f == "t":
                    old["t"] = dict(old.get("t") or {}, **x)
                elif x not in (None, "") or f not in old:
                    old[f] = x
            h[key] = old
            n += 1
        if len(h) > 3000:
            for k in sorted(h, key=lambda k: k.rsplit("|", 1)[-1])[:len(h) - 3000]:
                del h[k]
        tmp = voyages_path().with_suffix(".tmp")
        tmp.write_text(json.dumps(h, ensure_ascii=False), "utf-8")
        os.replace(tmp, voyages_path())
    return n


def yard_path() -> Path:
    return STORE.dir / "yard.json"


def yard_hist_path() -> Path:
    return STORE.dir / "yard_hist.json"


def _ynum(v, hi=500000, nd=1):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v < 0 or v > hi:
        return None
    return round(float(v), nd)


def _yhm(v):
    v = str(v or "").strip()
    return v if re.fullmatch(r"\d{1,3}:\d{2}", v) else None


def _yat(v):
    v = str(v or "").strip()[:19]
    return v if re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?", v) else None


def yard_clean(b, zero_blank=False) -> dict:
    """원료 야드 입력값 검사 (석회석/부원료 재고현황 ‘재고 및 생산실적’ 시트 구성)
    yards  : 석회석 야드 PBA1·PBA2(1-5K 1·2Yard) PBB1·PBB2(6-7K) {t, m=S/R, at}
    sub    : 구치장 {A}             run  : 실가동(인출) 시간 A·B·RE(R/E)·SB(부원료 6-7K) "H:MM"
    subm   : 부원료 야드 B1·B2 {t, m}  draw : 근무조 인출량·시간 A·B(OSP→야드) LS(L-slag) DR(직송) SA·SB(쉘) {t, h}
    grade  : 야드 품위 {pcao, cao, mgo, k2o} %   chg : 야드 변경 {at, full=만실량}   extra : OSP1·OSP2 재고 등
    zero_blank: 시트 자동 읽기 — 실시간 작성 중인 시트는 아직 안 쓴 칸이 0·0:00이라 값 없음으로 봄 (현장 설명 2026-11-25)"""
    if not isinstance(b, dict):
        raise ValueError("형식이 올바르지 않습니다")
    date = str(b.get("date", ""))
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        raise ValueError("날짜(YYYY-MM-DD)가 필요합니다")
    shift = str(b.get("shift", ""))
    if shift not in ("1", "2", "3"):
        raise ValueError("근무조는 1·2·3차 중 하나입니다")

    def t_(v):
        n = _ynum(v)
        return None if zero_blank and n == 0 else n

    def hm_(v):
        h = _yhm(v)
        return None if not h or (zero_blank and re.fullmatch(r"0{1,3}:00", h)) else h

    def d_(k):
        v = b.get(k)
        return v if isinstance(v, dict) else {}

    def tm_(v, keep_at=False):
        v = v if isinstance(v, dict) else {}
        t, m = t_(v.get("t")), str(v.get("m") or "").upper()[:1]
        o = {}
        if t is not None:
            o["t"] = t
            if keep_at and _yat(v.get("at")):
                o["at"] = _yat(v.get("at"))
        if m in ("S", "R"):
            o["m"] = m
        return o

    yards = {k: o for k in YARD_IDS if (o := tm_(d_("yards").get(k), True))}
    subm = {k: o for k in ("B1", "B2") if (o := tm_(d_("subm").get(k)))}
    draw = {}
    for k in ("A", "B", "LS", "DR", "SA", "SB"):
        v = d_("draw").get(k)
        if isinstance(v, dict):
            o = {x: y for x, y in (("t", t_(v.get("t"))), ("h", hm_(v.get("h")))) if y is not None}
            if o:
                draw[k] = o
    grade = {}
    for k in YARD_IDS:
        v = d_("grade").get(k)
        if isinstance(v, dict):
            o = {x: _ynum(v.get(x), 100, 2) for x in ("pcao", "cao", "mgo", "k2o") if _ynum(v.get(x), 100)}
            if o:
                grade[k] = o
    chg = {}
    for k in YARD_IDS + ("SB1", "SB2"):
        v = d_("chg").get(k)
        if isinstance(v, dict) and _yat(v.get("at")):
            chg[k] = {"at": _yat(v.get("at"))[:16], "full": _ynum(v.get("full"))}
    out = {"date": date, "shift": shift, "yards": yards, "subm": subm, "draw": draw, "grade": grade, "chg": chg,
           "sub": {k: n for k, v in d_("sub").items() if k in ("A", "B") and (n := t_(v)) is not None},
           "run": {k: h for k, v in d_("run").items() if k in ("A", "B", "RE", "SB") and (h := hm_(v))},
           "extra": {k: n for k, v in d_("extra").items() if k in ("lslag", "direct", "osp1", "osp2") and (n := t_(v)) is not None},
           "at": _yat(b.get("at")) or dt.datetime.now().isoformat(timespec="seconds")}
    if not (yards or out["sub"] or subm or draw):
        raise ValueError("야드 재고가 하나도 없습니다")
    return out


def yard_read():
    try:
        with SETTINGS_LOCK:
            d = json.loads(yard_path().read_text("utf-8"))
        return d, (d.get("meta") or {}).get("version")
    except (OSError, ValueError, AttributeError):
        return None, None


def yard_hist_read() -> dict:
    try:
        with SETTINGS_LOCK:
            h = json.loads(yard_hist_path().read_text("utf-8"))
        return h if isinstance(h, dict) else {}
    except (OSError, ValueError):
        return {}


def yard_store(y: dict, by: str, src: str) -> dict:
    """최신값 저장 + 날짜#근무조 기록(같은 근무조는 나중 값으로 덮음, 빈 칸은 앞 값 유지 — 교대근무자가 나눠 입력해도 모임)"""
    now = dt.datetime.now()
    meta = {"version": now.strftime("%Y%m%d%H%M%S%f"), "savedAt": now.isoformat(timespec="seconds"), "by": by[:40], "source": src[:20]}
    key = f"{y['date']}#{y['shift']}"
    with SETTINGS_LOCK:
        try:
            h = json.loads(yard_hist_path().read_text("utf-8"))
            h = h if isinstance(h, dict) else {}
        except (OSError, ValueError):
            h = {}
        old = h.get(key) or {}
        merged = dict(y)
        merged["yards"] = dict(old.get("yards") or {})
        for k, v in y["yards"].items():   # 새 재고(t)가 오면 그 시각(at)도 새것으로 — 예전 시각이 남지 않게
            o = {x: z for x, z in (merged["yards"].get(k) or {}).items() if not ("t" in v and x == "at")}
            merged["yards"][k] = dict(o, **v)
        for k in ("sub", "run", "extra", "subm", "draw", "grade", "chg"):
            merged[k] = dict(old.get(k) or {}, **y[k])
        h[key] = dict(merged, src=src)
        for k in sorted(h)[:-1200]:
            del h[k]
        for path, data in ((yard_hist_path(), h), (yard_path(), {"yard": merged, "meta": meta})):
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
            os.replace(tmp, path)
    return meta


def find_yard_dir(spec: str):
    if spec.strip().lower() == "auto":
        for p in drive_candidates():
            q = p.parent / YARD_DIR_NAME
            try:
                if q.is_dir():
                    return q
            except OSError:
                pass
        return None
    p = Path(spec)
    return p if p.is_dir() else None


def yard_watch_loop(spec: str, every: int) -> None:
    """구글 드라이브 ‘Blue365 원료재고’ 폴더의 최신 JSON(Apps Script가 시트를 읽어 저장)을 반영"""
    YWATCH.update(on=True, folder=YARD_DIR_NAME if spec.strip().lower() == "auto" else Path(spec).name, every=every)
    last, folder = None, None
    while True:
        try:
            if folder is None or not folder.is_dir():
                folder = find_yard_dir(spec)
                if folder is None:
                    YWATCH.update(last=dt.datetime.now().isoformat(timespec="minutes"), ok=False, err=f"폴더를 찾지 못함 — 구글 드라이브의 ‘{YARD_DIR_NAME}’ 동기화 확인")
                    time.sleep(every)
                    continue
                YWATCH["folder"] = str(folder)
            files = [p for p in folder.glob("*.json") if not p.name.startswith(("~$", "."))]
            if files:
                newest = max(files, key=lambda p: p.stat().st_mtime)
                sig = (newest.name, newest.stat().st_mtime, newest.stat().st_size)
                if sig != last:
                    data = json.loads(newest.read_text("utf-8"))
                    for y in (data if isinstance(data, list) else [data]):
                        try:
                            yard_store(yard_clean(y, zero_blank=True), "자동 (재고현황 시트)", "drive")
                        except ValueError:
                            pass   # 아직 아무 칸도 안 쓴 근무조
                    last = sig
                    YWATCH["got"] = dt.datetime.now().isoformat(timespec="minutes")
                    log(f"원료 야드 재고 반영: {newest.name}")
            YWATCH.update(last=dt.datetime.now().isoformat(timespec="minutes"), ok=True, err="")
        except (OSError, ValueError) as e:
            YWATCH.update(ok=False, err=str(e)[:160], last=dt.datetime.now().isoformat(timespec="minutes"))
        time.sleep(every)


# ---------------------------------------------------------------------------
# 날씨 (삼척공장 · 삼척항/동해항 앞바다) — 서버가 30분마다 받아 두고 화면들은 /api/weather 로 읽음
#   기상청 단기예보·초단기실황 (공공데이터포털, 인증키: 날씨설정.bat) 이 있으면 기상청, 없으면 Open-Meteo (시범용)
#   Open-Meteo 무료 API 는 비상업 용도 한정 (open-meteo.com/en/terms) — 정식 사용은 기상청 키 또는 Open-Meteo 상용 구독
#   좌표는 추정값 (현장 확인 필요): 공장 = 삼척시 사직동 일대, 해상 = 각 항만 동쪽 앞바다
# ---------------------------------------------------------------------------
WX_LOCS = [   # (id, 이름, 종류, 육상 위도, 경도, [(해상 id, 이름, 위도, 경도)…]) — 좌표는 추정값 (현장 확인 필요)
    ("plant", "삼척공장", "plant", 37.432, 129.170, [("sc", "삼척항 앞바다", 37.440, 129.270), ("dh", "동해항 앞바다", 37.500, 129.200)]),
    ("busan", "부산항", "base", 35.100, 129.040, [("busan_s", "부산항 앞바다", 35.060, 129.100)]),
    ("pohang", "포항항", "base", 36.020, 129.380, [("pohang_s", "포항항 앞바다", 36.060, 129.450)]),
    ("gwangyang", "광양항", "base", 34.910, 127.700, [("gwangyang_s", "광양항 앞바다", 34.850, 127.780)]),
    ("jeju", "제주항", "base", 33.520, 126.530, [("jeju_s", "제주항 앞바다", 33.550, 126.530)]),
    ("changwon", "창원항", "base", 35.190, 128.580, [("changwon_s", "창원항 앞바다", 35.050, 128.650)]),
    ("ulsan", "울산항", "base", 35.500, 129.380, [("ulsan_s", "울산항 앞바다", 35.480, 129.450)]),
    ("mokpo", "목포항", "base", 34.780, 126.380, [("mokpo_s", "목포항 앞바다", 34.720, 126.250)]),
    ("gunsan", "군산항", "base", 35.980, 126.620, [("gunsan_s", "군산항 앞바다", 35.950, 126.450)]),
    ("dangjin", "당진항", "base", 36.980, 126.700, [("dangjin_s", "당진항 앞바다", 37.000, 126.550)]),
    ("pyeongtaek", "평택항", "base", 36.970, 126.830, [("pyeongtaek_s", "평택항 앞바다", 37.000, 126.650)]),
    ("incheon", "인천항", "base", 37.460, 126.600, [("incheon_s", "인천항 앞바다", 37.400, 126.450)]),
    ("geoje", "거제항", "base", 34.880, 128.620, [("geoje_s", "거제항 앞바다", 34.800, 128.700)]),
]
WX_POINTS = {"plant": {"name": "삼척공장", "lat": 37.432, "lon": 129.170}}   # 날씨설정.bat 시험 조회용
WX = {"data": None, "at": 0.0, "err": "", "lock": threading.Lock()}
WX_TTL = 30 * 60
kst_now = lambda: dt.datetime.now(dt.timezone(dt.timedelta(hours=9))).replace(tzinfo=None)   # 서버 PC 시간대와 무관하게 한국 시각


def wx_cfg_path() -> Path:
    return STORE.dir / "weather.json"


def wx_key():
    """기상청(공공데이터포털) 인증키 — data/weather.json (Windows: 이 PC·이 사용자만 풀리게 암호화)"""
    try:
        c = json.loads(wx_cfg_path().read_text("utf-8"))
        raw = base64.b64decode(c.get("k", "") or "")
        if c.get("kProt") == "dpapi":
            raw = _dpapi(raw, False) or b""
        return raw.decode("utf-8").strip() or None
    except (OSError, ValueError):
        return None


def _wx_get(url: str, timeout=20):
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "Blue365-weather/1.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


WMO_KO = {0: ("clear", "맑음"), 1: ("clear", "대체로 맑음"), 2: ("cloud", "구름 조금"), 3: ("overcast", "흐림"),
          45: ("fog", "안개"), 48: ("fog", "안개"), 51: ("rain", "약한 이슬비"), 53: ("rain", "이슬비"), 55: ("rain", "강한 이슬비"),
          56: ("rain", "어는 이슬비"), 57: ("rain", "어는 이슬비"), 61: ("rain", "약한 비"), 63: ("rain", "비"), 65: ("rain", "강한 비"),
          66: ("rain", "어는 비"), 67: ("rain", "어는 비"), 71: ("snow", "약한 눈"), 73: ("snow", "눈"), 75: ("snow", "강한 눈"),
          77: ("snow", "싸락눈"), 80: ("rain", "소나기"), 81: ("rain", "소나기"), 82: ("rain", "강한 소나기"), 85: ("snow", "소낙눈"),
          86: ("snow", "강한 소낙눈"), 95: ("storm", "뇌우"), 96: ("storm", "우박 동반 뇌우"), 99: ("storm", "우박 동반 뇌우")}


def _wmo(c):
    try:
        return WMO_KO.get(int(c), ("cloud", "—"))
    except (TypeError, ValueError):
        return ("cloud", "—")


def _r(v, n=1):
    try:
        return None if v is None else round(float(v), n)
    except (TypeError, ValueError):
        return None


def wx_openmeteo() -> dict:
    from urllib.parse import urlencode
    now_h = kst_now().strftime("%Y-%m-%dT%H:00")
    base = {"timezone": "Asia/Seoul", "forecast_days": 7, "wind_speed_unit": "ms"}
    seas = [(sid, nm, la, lo) for L in WX_LOCS for (sid, nm, la, lo) in L[5]]
    ll = lambda pts, a, b: {"latitude": ",".join(str(p[a]) for p in pts), "longitude": ",".join(str(p[b]) for p in pts)}
    lst = lambda j: j if isinstance(j, list) else [j]
    F = lst(_wx_get("https://api.open-meteo.com/v1/forecast?" + urlencode(dict(base, **ll(WX_LOCS, 3, 4),
        current="temperature_2m,relative_humidity_2m,apparent_temperature,precipitation,weather_code,wind_speed_10m,wind_direction_10m,wind_gusts_10m",
        hourly="temperature_2m,relative_humidity_2m,precipitation,precipitation_probability,weather_code,wind_speed_10m",
        daily="weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum,precipitation_probability_max,wind_speed_10m_max")), timeout=40))
    M = lst(_wx_get("https://marine-api.open-meteo.com/v1/marine?" + urlencode(dict({"timezone": "Asia/Seoul", "forecast_days": 7}, **ll(seas, 2, 3),
        current="wave_height,wave_direction,wave_period,sea_surface_temperature", hourly="wave_height,wave_period,wave_direction", daily="wave_height_max")), timeout=40))
    W = lst(_wx_get("https://api.open-meteo.com/v1/forecast?" + urlencode(dict(base, **ll(seas, 2, 3),
        current="wind_speed_10m,wind_direction_10m", hourly="wind_speed_10m", daily="wind_speed_10m_max")), timeout=40))
    sea_out = {}
    for (sid, nm, la, lo), m, w in zip(seas, M, W):
        mc, mh, md_, wh = m.get("current") or {}, m.get("hourly") or {"time": []}, m.get("daily") or {"time": [], "wave_height_max": []}, w.get("hourly") or {"time": [], "wind_speed_10m": []}
        wi = dict(zip(wh["time"], wh["wind_speed_10m"]))
        wdd = dict(zip((w.get("daily") or {}).get("time", []), (w.get("daily") or {}).get("wind_speed_10m_max", [])))
        j0 = next((i for i, t in enumerate(mh["time"]) if t >= now_h), 0)
        sea_out[sid] = {"id": sid, "name": nm, "lat": la, "lon": lo,
            "now": {"t": mc.get("time"), "wave": _r(mc.get("wave_height"), 2), "wdir": _r(mc.get("wave_direction"), 0), "period": _r(mc.get("wave_period")),
                    "sst": _r(mc.get("sea_surface_temperature")), "wind": _r((w.get("current") or {}).get("wind_speed_10m")), "windDir": _r((w.get("current") or {}).get("wind_direction_10m"), 0)},
            "hourly": [{"t": mh["time"][i], "wave": _r(mh["wave_height"][i], 2), "period": _r(mh["wave_period"][i]), "wind": _r(wi.get(mh["time"][i]))} for i in range(j0, min(j0 + 48, len(mh["time"])))],
            "daily": [{"d": d, "wavemax": _r(v, 2), "wind": _r(wdd.get(d))} for d, v in zip(md_["time"], md_["wave_height_max"])]}
    locs = []
    for L, f in zip(WX_LOCS, F):
        c, H, D = f["current"], f["hourly"], f["daily"]
        k = _wmo(c.get("weather_code"))
        i0 = next((i for i, t in enumerate(H["time"]) if t >= now_h), 0)
        locs.append({"id": L[0], "name": L[1], "kind": L[2], "lat": L[3], "lon": L[4],
            "now": {"t": c["time"], "temp": _r(c.get("temperature_2m")), "feel": _r(c.get("apparent_temperature")), "rh": _r(c.get("relative_humidity_2m"), 0),
                    "precip": _r(c.get("precipitation")), "wind": _r(c.get("wind_speed_10m")), "wdir": _r(c.get("wind_direction_10m"), 0),
                    "gust": _r(c.get("wind_gusts_10m")), "sky": k[0], "text": k[1]},
            "hourly": [{"t": H["time"][i], "temp": _r(H["temperature_2m"][i]), "rh": _r(H["relative_humidity_2m"][i], 0), "precip": _r(H["precipitation"][i]),
                        "pop": _r(H["precipitation_probability"][i], 0), "wind": _r(H["wind_speed_10m"][i]), "sky": _wmo(H["weather_code"][i])[0], "text": _wmo(H["weather_code"][i])[1]}
                       for i in range(i0, min(i0 + 48, len(H["time"])))],
            "daily": [{"d": D["time"][i], "tmin": _r(D["temperature_2m_min"][i]), "tmax": _r(D["temperature_2m_max"][i]), "precip": _r(D["precipitation_sum"][i]),
                       "pop": _r(D["precipitation_probability_max"][i], 0), "wind": _r(D["wind_speed_10m_max"][i]), "sky": _wmo(D["weather_code"][i])[0], "text": _wmo(D["weather_code"][i])[1]}
                      for i in range(len(D["time"]))],
            "seas": [sea_out[sid] for (sid, *_x) in L[5]]})
    return {"source": "openmeteo", "src": "Open-Meteo (open-meteo.com · 데이터 CC BY 4.0)", "trial": True,
            "note": "Open-Meteo 무료 API는 비상업 용도 한정입니다 — 시범용. 정식 사용은 날씨설정.bat 으로 기상청 인증키를 넣으세요.", "locs": locs}


def kma_grid(lat: float, lon: float):
    """위경도 → 기상청 동네예보 격자 (LCC, 기상청 격자 변환 공식)"""
    import math
    RE, GRID, SLAT1, SLAT2, OLON, OLAT, XO, YO = 6371.00877, 5.0, 30.0, 60.0, 126.0, 38.0, 43, 136
    DEG = math.pi / 180.0
    re_, s1, s2, olon, olat = RE / GRID, SLAT1 * DEG, SLAT2 * DEG, OLON * DEG, OLAT * DEG
    sn = math.log(math.cos(s1) / math.cos(s2)) / math.log(math.tan(math.pi * .25 + s2 * .5) / math.tan(math.pi * .25 + s1 * .5))
    sf = math.pow(math.tan(math.pi * .25 + s1 * .5), sn) * math.cos(s1) / sn
    ro = re_ * sf / math.pow(math.tan(math.pi * .25 + olat * .5), sn)
    ra = re_ * sf / math.pow(math.tan(math.pi * .25 + lat * DEG * .5), sn)
    th = lon * DEG - olon
    th = th - 2 * math.pi if th > math.pi else th + 2 * math.pi if th < -math.pi else th
    th *= sn
    return int(math.floor(ra * math.sin(th) + XO + .5)), int(math.floor(ro - ra * math.cos(th) + YO + .5))


def _kma_num(v):
    """단기예보 값 문자열 → 숫자 ('강수없음'=0, '1mm 미만'=0.5, '30.0~50.0mm'=30, '50.0mm 이상'=50)"""
    s = str(v or "").strip()
    if not s or s in ("강수없음", "적설없음"):
        return 0.0
    if "미만" in s:
        return 0.5
    m = re.search(r"-?\d+(\.\d+)?", s)
    return float(m.group(0)) if m else None


def _kma_sky(sky, pty):
    p = str(pty or "0")
    if p in ("1", "4", "5"):
        return ("rain", {"1": "비", "4": "소나기", "5": "빗방울"}[p])
    if p in ("2", "6"):
        return ("snow", "비/눈")
    if p in ("3", "7"):
        return ("snow", "눈")
    return {"1": ("clear", "맑음"), "3": ("cloud", "구름 많음"), "4": ("overcast", "흐림")}.get(str(sky or ""), ("cloud", "—"))


def _kma_call(key: str, op: str, nx: int, ny: int, bd: str, bt: str, rows=1000):
    from urllib.parse import quote as q
    k = key if "%" in key else q(key, safe="")
    url = (f"https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/{op}?serviceKey={k}&pageNo=1&numOfRows={rows}"
           f"&dataType=JSON&base_date={bd}&base_time={bt}&nx={nx}&ny={ny}")
    j = _wx_get(url)
    h = (j.get("response") or {}).get("header") or {}
    if str(h.get("resultCode")) != "00":
        raise ValueError(f"기상청 응답 {h.get('resultCode')} {h.get('resultMsg')}")
    it = (((j["response"].get("body") or {}).get("items") or {}).get("item")) or []
    return it if isinstance(it, list) else [it]


def _kma_bases(now: dt.datetime):
    """단기예보 발표(02·05·…·23시, 10분 뒤 제공) · 초단기실황(매시 정시, 40분 뒤 제공) 기준 시각"""
    t = now - dt.timedelta(minutes=10)
    hs = [h for h in (2, 5, 8, 11, 14, 17, 20, 23) if h <= t.hour]
    vb = (t.date(), max(hs)) if hs else ((t - dt.timedelta(days=1)).date(), 23)
    u = now - dt.timedelta(minutes=40)
    return (vb[0].strftime("%Y%m%d"), f"{vb[1]:02d}00"), (u.strftime("%Y%m%d"), u.strftime("%H00"))


def wx_kma(key: str) -> dict:
    from concurrent.futures import ThreadPoolExecutor
    now = kst_now()
    (vd, vt), (ud, ut) = _kma_bases(now)
    nowk = now.strftime("%Y%m%d%H00")
    iso = lambda k: f"{k[:4]}-{k[4:6]}-{k[6:8]}T{k[8:10]}:{k[10:12]}"

    def fc(lat, lon):
        nx, ny = kma_grid(lat, lon)
        by = {}
        for it in _kma_call(key, "getVilageFcst", nx, ny, vd, vt):
            by.setdefault(f"{it['fcstDate']}{it['fcstTime']}", {})[it["category"]] = it["fcstValue"]
        return (nx, ny), by

    def land(L):
        (gx, gy), V = fc(L[3], L[4])
        try:
            N = {it["category"]: it["obsrValue"] for it in _kma_call(key, "getUltraSrtNcst", gx, gy, ud, ut, 60)}
        except Exception:
            N = {}
        keys = sorted(k for k in V if k >= nowk)
        cur = V.get(keys[0], {}) if keys else {}
        sk = _kma_sky(cur.get("SKY"), N.get("PTY") or cur.get("PTY"))
        hourly = []
        for k in keys[:48]:
            v = V[k]
            x = _kma_sky(v.get("SKY"), v.get("PTY"))
            hourly.append({"t": iso(k), "temp": _r(_kma_num(v.get("TMP"))), "rh": _r(_kma_num(v.get("REH")), 0), "precip": _r(_kma_num(v.get("PCP"))),
                           "pop": _r(_kma_num(v.get("POP")), 0), "wind": _r(_kma_num(v.get("WSD"))), "sky": x[0], "text": x[1]})
        days = {}
        for k in sorted(V):
            d = days.setdefault(k[:8], {"t": [], "p": 0.0, "pop": 0, "w": 0.0, "tmn": None, "tmx": None, "sk": []})
            v = V[k]
            if v.get("TMP") is not None:
                d["t"].append(_kma_num(v["TMP"]))
            d["p"] += _kma_num(v.get("PCP")) or 0
            d["pop"] = max(d["pop"], _kma_num(v.get("POP")) or 0)
            d["w"] = max(d["w"], _kma_num(v.get("WSD")) or 0)
            if v.get("TMN") is not None:
                d["tmn"] = _kma_num(v["TMN"])
            if v.get("TMX") is not None:
                d["tmx"] = _kma_num(v["TMX"])
            if k[8:10] == "12" or not d["sk"]:
                d["sk"] = list(_kma_sky(v.get("SKY"), v.get("PTY")))
        daily = [{"d": f"{d[:4]}-{d[4:6]}-{d[6:]}", "tmin": _r(x["tmn"] if x["tmn"] is not None else min(x["t"] or [0])),
                  "tmax": _r(x["tmx"] if x["tmx"] is not None else max(x["t"] or [0])), "precip": _r(x["p"]), "pop": _r(x["pop"], 0), "wind": _r(x["w"]),
                  "sky": x["sk"][0], "text": x["sk"][1]} for d, x in sorted(days.items()) if d >= now.strftime("%Y%m%d")]
        src = N if N else cur
        return {"id": L[0], "name": L[1], "kind": L[2], "lat": L[3], "lon": L[4], "grid": [gx, gy],
                "now": {"t": f"{ud[:4]}-{ud[4:6]}-{ud[6:]}T{ut[:2]}:00" if N else (iso(keys[0]) if keys else None),
                        "temp": _r(_kma_num(N.get("T1H") if N else cur.get("TMP"))), "feel": None, "rh": _r(_kma_num(src.get("REH")), 0),
                        "precip": _r(_kma_num(N.get("RN1") if N else cur.get("PCP"))), "wind": _r(_kma_num(src.get("WSD"))), "wdir": _r(_kma_num(src.get("VEC")), 0),
                        "gust": None, "sky": sk[0], "text": sk[1]},
                "hourly": hourly, "daily": daily}

    def sea(S):
        sid, nm, la, lo = S
        (sx, sy), V = fc(la, lo)
        ks = sorted(k for k in V if k >= nowk)
        c0 = V.get(ks[0], {}) if ks else {}
        dmax = {}
        for k in ks:
            d = f"{k[:4]}-{k[4:6]}-{k[6:8]}"
            w, ws = _kma_num(V[k].get("WAV")) if V[k].get("WAV") is not None else None, _kma_num(V[k].get("WSD"))
            o = dmax.setdefault(d, {"d": d, "wavemax": None, "wind": None})
            if w is not None:
                o["wavemax"] = max(o["wavemax"] or 0, w)
            if ws is not None:
                o["wind"] = max(o["wind"] or 0, ws)
        return {"id": sid, "name": nm, "lat": la, "lon": lo, "grid": [sx, sy],
                "now": {"t": iso(ks[0]) if ks else None, "wave": _r(_kma_num(c0.get("WAV")), 2) if c0.get("WAV") is not None else None, "wdir": None, "period": None, "sst": None,
                        "wind": _r(_kma_num(c0.get("WSD"))), "windDir": _r(_kma_num(c0.get("VEC")), 0)},
                "hourly": [{"t": iso(k), "wave": _r(_kma_num(V[k].get("WAV")), 2) if V[k].get("WAV") is not None else None, "period": None, "wind": _r(_kma_num(V[k].get("WSD")))} for k in ks[:48]],
                "daily": [dict(v, wavemax=_r(v["wavemax"], 2), wind=_r(v["wind"])) for v in dmax.values()]}

    seas = [x for L in WX_LOCS for x in L[5]]
    with ThreadPoolExecutor(max_workers=6) as ex:   # 13곳 × 2 + 해상 14곳 — 동시에 6개씩
        lands = list(ex.map(land, WX_LOCS))
        sea_res = {}
        for S, r in zip(seas, ex.map(lambda S: _safe_sea(sea, S), seas)):
            sea_res[S[0]] = r
    for L, o in zip(WX_LOCS, lands):
        o["seas"] = [sea_res[x[0]] for x in L[5] if sea_res.get(x[0])]
    return {"source": "kma", "src": f"기상청 단기예보·초단기실황 (공공데이터포털) · 발표 {vd[4:6]}/{vd[6:]} {vt[:2]}시", "trial": False,
            "note": "기상청 단기예보는 약 3일 치입니다. 파주기·수온은 단기예보에 없고, 파고는 바다 격자에서만 나옵니다.", "locs": lands}


def _safe_sea(fn, S):
    try:
        return fn(S)
    except Exception as e:   # 해상 격자 하나가 실패해도 나머지는 표시
        log(f"날씨 해상 {S[1]} 실패: {str(e)[:120]}")
        return None


def wx_get(force=False) -> dict:
    """캐시된 날씨 (30분, 실패 뒤 10분). 동시에 여러 화면이 불러도 한 번만 받음"""
    age = time.time() - WX["at"]
    if not force and WX["data"] and age < WX_TTL:
        return WX["data"]
    if not force and WX["err"] and age < 600:
        return WX["data"] or {"error": WX["err"]}
    with WX["lock"]:
        if not force and time.time() - WX["at"] < 5:
            return WX["data"] or {"error": WX["err"]}
        key = wx_key()
        try:
            d = wx_kma(key) if key else wx_openmeteo()
        except Exception as e:   # 기상청 실패 시 Open-Meteo 로 한 번 더
            err = f"{'기상청' if key else 'Open-Meteo'}: {str(e)[:160]}"
            try:
                d = wx_openmeteo() if key else None
                if d:
                    d["note"] = f"기상청 자료를 받지 못해 Open-Meteo 로 표시합니다 ({err})"
            except Exception as e2:
                d = None
                err += f" / Open-Meteo: {str(e2)[:120]}"
            if not d:
                WX.update(at=time.time(), err=err)
                log(f"날씨 받기 실패: {err}")
                return WX["data"] or {"error": err}
        d["fetched"] = kst_now().isoformat(timespec="seconds")   # 한국 시각
        WX.update(data=d, at=time.time(), err="")
        return d


WXH = {}   # 지난 날씨 캐시 {(from, to): (받은 시각, 자료)} — 6시간
WXH_LOCK = threading.Lock()


def wx_hist(d0: str, d1: str) -> dict:
    """지난 날씨 (일별): 육상 = Open-Meteo Historical(재분석, 최근 며칠은 예보 모델 과거값으로 채움), 해상 = Open-Meteo Marine 과거값.
    모든 지점(공장 + 유통기지 12곳)을 한 번에 받음. 범위는 최대 366일."""
    from urllib.parse import urlencode
    try:
        a, b = dt.date.fromisoformat(d0), dt.date.fromisoformat(d1)
    except ValueError:
        raise ValueError("날짜 형식은 YYYY-MM-DD 입니다")
    today = kst_now().date()
    if b > today:
        b = today
    if a > b:
        raise ValueError("시작일이 끝일보다 늦습니다")
    if (b - a).days > 365:
        raise ValueError("한 번에 최대 366일까지 볼 수 있습니다")
    if a < dt.date(2000, 1, 1):
        raise ValueError("2000년 이후만 볼 수 있습니다")
    key = (a.isoformat(), b.isoformat())
    with WXH_LOCK:
        hit = WXH.get(key)
        if hit and time.time() - hit[0] < 6 * 3600:
            return hit[1]
    lst = lambda j: j if isinstance(j, list) else [j]
    ll = lambda pts, i, k: {"latitude": ",".join(str(p[i]) for p in pts), "longitude": ",".join(str(p[k]) for p in pts)}
    seas = [x for L in WX_LOCS for x in L[5]]
    dv = "temperature_2m_max,temperature_2m_min,temperature_2m_mean,precipitation_sum,relative_humidity_2m_mean,wind_speed_10m_max,weather_code"
    q = {"timezone": "Asia/Seoul", "wind_speed_unit": "ms", "daily": dv, "start_date": a.isoformat(), "end_date": b.isoformat()}
    A = lst(_wx_get("https://archive-api.open-meteo.com/v1/archive?" + urlencode(dict(q, **ll(WX_LOCS, 3, 4))), timeout=60))
    # 재분석 자료는 며칠 늦게 나옴 → 최근 7일 안쪽은 예보 모델의 과거값으로 빈칸 채움
    R = None
    if (today - b).days < 7:
        try:
            r0 = max(a, today - dt.timedelta(days=7))
            R = lst(_wx_get("https://api.open-meteo.com/v1/forecast?" + urlencode(dict(q, start_date=r0.isoformat(), **ll(WX_LOCS, 3, 4))), timeout=60))
        except Exception as e:
            log(f"지난 날씨 최근분 채우기 실패: {str(e)[:120]}")
    M = lst(_wx_get("https://marine-api.open-meteo.com/v1/marine?" + urlencode({"timezone": "Asia/Seoul", "start_date": a.isoformat(), "end_date": b.isoformat(),
        "daily": "wave_height_max,wave_period_max", "hourly": "sea_surface_temperature", **ll(seas, 2, 3)}), timeout=60))
    sea_out = {}
    for (sid, nm, la, lo), m in zip(seas, M):
        dd, hh = m.get("daily") or {"time": []}, m.get("hourly") or {"time": [], "sea_surface_temperature": []}
        sst = {}
        for t, v in zip(hh["time"], hh["sea_surface_temperature"]):
            if v is not None:
                sst.setdefault(t[:10], []).append(v)
        sea_out[sid] = {"id": sid, "name": nm, "lat": la, "lon": lo,
                        "daily": [{"d": t, "wavemax": _r((dd.get("wave_height_max") or [None] * len(dd["time"]))[i], 2), "period": _r((dd.get("wave_period_max") or [None] * len(dd["time"]))[i]),
                                   "sst": _r(sum(sst[t]) / len(sst[t])) if sst.get(t) else None} for i, t in enumerate(dd["time"])]}
    locs = []
    for n, (L, x) in enumerate(zip(WX_LOCS, A)):
        D = x.get("daily") or {"time": []}
        rec = {}
        for src in ([R[n]] if R else []) + [x]:   # 재분석 값이 있으면 그것을 우선(나중에 덮음)
            d = src.get("daily") or {"time": []}
            for i, t in enumerate(d["time"]):
                o = rec.setdefault(t, {})
                for k in dv.split(","):
                    v = (d.get(k) or [None] * len(d["time"]))[i]
                    if v is not None:
                        o[k] = v
        days = []
        for t in sorted(rec):
            if not (a.isoformat() <= t <= b.isoformat()):
                continue
            o = rec[t]
            w = _wmo(o.get("weather_code"))
            days.append({"d": t, "tmax": _r(o.get("temperature_2m_max")), "tmin": _r(o.get("temperature_2m_min")), "tmean": _r(o.get("temperature_2m_mean")),
                         "precip": _r(o.get("precipitation_sum")), "rh": _r(o.get("relative_humidity_2m_mean"), 0), "wind": _r(o.get("wind_speed_10m_max")),
                         "sky": w[0] if "weather_code" in o else None, "text": w[1] if "weather_code" in o else None})
        locs.append({"id": L[0], "name": L[1], "kind": L[2], "lat": L[3], "lon": L[4], "daily": days, "seas": [sea_out[sid] for (sid, *_x) in L[5]]})
    out = {"source": "openmeteo-archive", "from": a.isoformat(), "to": b.isoformat(), "fetched": kst_now().isoformat(timespec="seconds"),
           "src": "Open-Meteo Historical Weather (재분석 자료) · Marine (해상 모델 과거값) · 데이터 CC BY 4.0",
           "note": "지난 날씨는 관측소 측정값이 아니라 재분석·모델 값(격자 평균)이라 실제 관측과 다를 수 있습니다. 무료 API는 비상업 용도 한정 — 시범용.", "locs": locs}
    with WXH_LOCK:
        WXH[key] = (time.time(), out)
        for k in sorted(WXH, key=lambda k: WXH[k][0])[:-20]:
            del WXH[k]
    return out


def wx_setup() -> None:
    import getpass
    print("=" * 56)
    print(" Blue365 · 날씨 설정 (기상청 단기예보 · 공공데이터포털)")
    print("  1) https://www.data.go.kr 로그인 → ‘기상청_단기예보 조회서비스’ 활용신청 (자동 승인, 무료)")
    print("  2) 마이페이지 → 개발계정 → ‘일반 인증키(Decoding)’ 복사")
    print("  키는 이 PC의 data/weather.json 에만 저장 (Windows: 이 PC·이 사용자만 풀리게 암호화). 비우고 Enter = 키 지우기(Open-Meteo 시범)")
    print("=" * 56)
    k = getpass.getpass("인증키 붙여넣기 (화면에 안 보임, 마우스 오른쪽 클릭 후 Enter): ").strip()
    p = wx_cfg_path()
    if not k:
        if p.exists():
            p.unlink()
        print("키를 지웠습니다. Open-Meteo(시범용)로 표시합니다.")
        return
    print("시험 조회 중 (삼척공장 격자 초단기실황)…")
    try:
        (ud, ut) = _kma_bases(kst_now())[1]
        gx, gy = kma_grid(WX_POINTS["plant"]["lat"], WX_POINTS["plant"]["lon"])
        it = _kma_call(k, "getUltraSrtNcst", gx, gy, ud, ut, 20)
        t = next((x["obsrValue"] for x in it if x["category"] == "T1H"), "?")
        print(f"  ✓ 기상청 응답 정상 · 격자 {gx},{gy} · 기온 {t}℃")
    except Exception as e:
        print(f"  ! 시험 조회 실패: {str(e)[:200]}")
        print("    (활용신청 직후에는 1~2시간 뒤부터 동작하기도 합니다. 저장은 합니다)")
    enc = _dpapi(k.encode("utf-8"), True)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"k": base64.b64encode(enc if enc is not None else k.encode()).decode(), "kProt": "dpapi" if enc is not None else "none",
                             "at": dt.datetime.now().isoformat(timespec="seconds")}), "utf-8")
    print("저장했습니다. 서버실행.bat 을 다시 실행하면 기상청 자료로 표시합니다.")


def settings_path() -> Path:
    return STORE.dir / "settings.json"


def settings_read():
    """(설정, 변경 표시). 없거나 손상되면 (None, None) → 화면이 기본값을 씀"""
    p = settings_path()
    try:
        with SETTINGS_LOCK:
            d = json.loads(p.read_text("utf-8"))
        return (d if isinstance(d, dict) else None), str(d.get("at", "")) if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None, None


CFG_ITEMS = ("blaine", "ist", "fst", "s1", "s3", "s7", "s28", "MgO", "SO3", "LOI", "Cl")
CFG_PRODS = ("1종", "3종")
LSF_PTS = ("raw:RM4", "raw:RM5", "raw:RM51", "raw:RM6", "raw:RM7", "feed:K4", "feed:K5", "feed:K6", "feed:K7")
LSF_SD_DEF = ("raw:RM6", "feed:K6")            # 6호: 목표값 대신 변동폭으로 평가 (화면 기본)
# 감도·여유 배수 (빈 칸 = 문헌값 사용) · 효과 기준 연도
COST_F = {"sFcaoH": ("f-CaO 감도", 0, 100), "sMix": ("혼합재 감도", 0, 20), "sBlaine": ("Blaine 감도", 0, 100),
          "k": ("여유 배수 k", 0, 5), "baseY": ("효과 기준 연도", 2000, 2100)}
# 월별 비용 기록 칸 (달마다 직접 넣음)
COST_M = {"clkMonth": ("클링커 생산량", 0, 1e8), "coalUnit": ("석탄 원단위", 0, 1000), "coalNcv": ("석탄 발열량", 2000, 9000),
          "coalPrice": ("석탄 단가", 0, 1e7), "cemMonth": ("1종 시멘트 출하량", 0, 1e8), "powerUnit": ("분쇄 전력 원단위", 0, 1000),
          "powerPrice": ("전력 단가", 0, 10000), "clkPrice": ("클링커 원가", 0, 1e7), "mixPrice": ("혼합재 단가", 0, 1e7)}


def settings_clean(c) -> dict:
    """화면에서 온 관리기준을 형식에 맞게 정리 (모르는 항목은 버림, 범위를 벗어난 값은 오류)"""
    if not isinstance(c, dict):
        raise ValueError("설정 형식이 올바르지 않습니다")

    def num(v, lo, hi, name, none_ok=False):
        if v is None and none_ok:
            return None
        if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or not (lo <= v <= hi):
            raise ValueError(f"{name} 값이 올바르지 않습니다")
        return v

    f = c.get("fcao") if isinstance(c.get("fcao"), dict) else {}
    out = {"v": 1, "fcao": {"target": num(f.get("target"), 0, 5, "f-CaO 목표"), "tol": num(f.get("tol"), 0.05, 3, "f-CaO 허용폭"),
                           "warnRate": num(f.get("warnRate"), 0, 100, "주의 이탈 비율")}, "ks": {}, "inh": {}}
    for pr in CFG_PRODS:
        k = (c.get("ks") or {}).get(pr) if isinstance(c.get("ks"), dict) else None
        h = (c.get("inh") or {}).get(pr) if isinstance(c.get("inh"), dict) else None
        out["ks"][pr], out["inh"][pr] = {}, {}
        for it in CFG_ITEMS:
            x = k.get(it) if isinstance(k, dict) else None
            if isinstance(x, dict) and x.get("v") is not None:
                out["ks"][pr][it] = {"v": num(x.get("v"), 0, 1e6, f"{pr} {it} KS 기준"), "ok": 1 if x.get("ok") else 0}
            y = h.get(it) if isinstance(h, dict) else None
            if isinstance(y, dict) and (y.get("lo") is not None or y.get("hi") is not None):
                lo, hi = num(y.get("lo"), 0, 1e6, f"{pr} {it} 사내 하한", True), num(y.get("hi"), 0, 1e6, f"{pr} {it} 사내 상한", True)
                if lo is not None and hi is not None and lo > hi:
                    raise ValueError(f"{pr} {it} 사내 기준의 하한이 상한보다 큽니다")
                out["inh"][pr][it] = {"lo": lo, "hi": hi}
    # 원료 LSF 사내 관리기준 (목표 ± 허용폭) — 지점별, 빈 칸은 기준 없음
    ls = c.get("lsf") if isinstance(c.get("lsf"), dict) else {}
    out["lsf"] = {}
    for k in LSF_PTS:
        x = ls.get(k)
        if not isinstance(x, dict) or (x.get("t") is None and x.get("tol") is None):
            continue
        m = x.get("m") if x.get("m") in ("band", "sd") else None
        mode = m or ("sd" if k in LSF_SD_DEF else "band")
        t = num(x.get("t"), 80, 120, f"{k} LSF 목표", mode == "sd")   # 변동폭 방식은 목표 없어도 됨
        out["lsf"][k] = {"t": t, "tol": num(x.get("tol"), 0.1, 10, f"{k} LSF 허용폭")}
        if m:
            out["lsf"][k]["m"] = m
    # 효과 금액 환산: 감도·k·기준 연도 (빈 칸은 None = 문헌값/기본값)
    co = c.get("cost") if isinstance(c.get("cost"), dict) else {}
    out["cost"] = {k: num(co.get(k), lo, hi, name, True) for k, (name, lo, hi) in COST_F.items()}
    # 월별 비용 기록 {"YYYY-MM": {칸: 값}} — 최근 120개월
    cm = c.get("costm") if isinstance(c.get("costm"), dict) else {}
    out["costm"] = {}
    for ym in sorted(cm)[-120:]:
        x = cm[ym]
        if not re.fullmatch(r"20\d\d-(0[1-9]|1[0-2])", str(ym)) or not isinstance(x, dict):
            raise ValueError("월별 비용 기록의 달 형식이 올바르지 않습니다 (YYYY-MM)")
        r = {k: num(x.get(k), lo, hi, f"{ym} {name}", True) for k, (name, lo, hi) in COST_M.items()}
        r = {k: v for k, v in r.items() if v is not None}
        if r:
            out["costm"][ym] = r
    # 킬른 정지·보수 기간
    dn = c.get("down")
    if dn is not None:
        if not isinstance(dn, list) or len(dn) > 40:
            raise ValueError("정지·보수 기간 형식이 올바르지 않습니다")
        out["down"] = []
        rev = c.get("downRev")
        if isinstance(rev, int) and not isinstance(rev, bool) and 0 <= rev <= 1000:
            out["downRev"] = rev
        for x in dn:
            if not isinstance(x, dict) or not re.fullmatch(r"K[3-7]|RM(?:3|4|5|51|6|7)", str(x.get("k", ""))):
                raise ValueError("정지·보수 기간의 설비(킬른·원료밀)가 올바르지 않습니다")
            f, t = str(x.get("from") or ""), str(x.get("to") or "")
            for d in (f, t):
                if d and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d):
                    raise ValueError("정지·보수 기간의 날짜 형식이 올바르지 않습니다 (YYYY-MM-DD)")
            if f and t and f > t:
                raise ValueError("정지·보수 기간의 시작일이 종료일보다 늦습니다")
            out["down"].append({"k": x["k"], "from": f, "to": t, "kind": "repair" if x.get("kind") == "repair" else "stop",
                                "note": re.sub(r"[<>&\"'`]", "", str(x.get("note") or ""))[:30]})
    return out


def page_build():
    """화면 파일의 버전(빌드 시각). 파일이 바뀌면 열려 있는 화면들이 스스로 다시 엽니다."""
    try:
        m = PAGE.stat().st_mtime
        if _PB["m"] != m:
            mm = re.search(rb'name="b365-build" content="([^"]+)"', PAGE.read_bytes()[:4000])
            _PB.update(m=m, v=mm.group(1).decode() if mm else None)
        return _PB["v"]
    except OSError:
        return None

# ---------------------------------------------------------------- 접속 허용 대역
# 기본: 사내망(사설 IP) 대역만 허용 → 인터넷(공인 IP)에서 온 접속은 거절
PRIVATE_NETS = ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8", "::1/128", "fc00::/7", "fe80::/10"]
LOCAL_NETS = ["127.0.0.0/8", "::1/128"]           # 서버 PC 자신은 항상 허용
ALLOW: list = []                                    # [] 이면 제한 없음(--allow-any)


def parse_allow(text: str) -> list:
    """'192.168.10.0/24,10.20.' → 네트워크 목록. '192.168.10.' 처럼 끝이 점이면 그 대역으로 봄."""
    nets = []
    for part in [x.strip() for x in text.split(",") if x.strip()]:
        if part.endswith("."):
            octs = part.rstrip(".").split(".")
            part = ".".join(octs + ["0"] * (4 - len(octs))) + f"/{8 * len(octs)}"
        nets.append(ipaddress.ip_network(part, strict=False))
    return nets


def allowed(ip: str) -> bool:
    if not ALLOW:
        return True
    try:
        a = ipaddress.ip_address(ip.split("%")[0])
    except ValueError:
        return False
    if a.version == 6 and a.ipv4_mapped:
        a = a.ipv4_mapped
    return any(a.version == n.version and a in n for n in ALLOW)
WATCH: str | None = None


def log(msg: str) -> None:
    print(f"[{dt.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


# ---------------------------------------------------------------- 자동 백업
BACKUP_DIR: Path | None = None
BACKUP_KEEP = 14


def backup_once() -> Path | None:
    """하루 한 번 data 폴더의 핵심 파일을 zip 으로 보관 (사용자·관리기준·최신 데이터·감사 기록).
    이력(history)과 로그인 유지 정보(sessions.json)는 넣지 않습니다."""
    if not BACKUP_DIR:
        return None
    out = BACKUP_DIR / f"blue365-backup-{dt.date.today():%Y%m%d}.zip"
    if out.exists():
        return None
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    src = STORE.dir
    names = [n for n in ("users.json", "settings.json", "latest.json", "sokbo.json", "sokbo_hist.json", "yard.json", "yard_hist.json", "ships.json", "ship_voyages.json", "kop.json", "actions.json") if (src / n).exists()] + sorted(f.name for f in src.glob("audit*.log"))
    if not names:
        return None
    tmp = out.with_suffix(".tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
        for n in names:
            try:
                z.writestr(n, (src / n).read_bytes())      # 파일은 통째로 바꿔 쓰므로(os.replace) 읽는 순간의 온전한 내용
            except OSError:
                pass
    os.replace(tmp, out)
    for f in sorted(BACKUP_DIR.glob("blue365-backup-*.zip"))[:-BACKUP_KEEP]:
        f.unlink(missing_ok=True)
    log(f"자동 백업: {out} ({out.stat().st_size / 1024:.0f} KB, {len(names)}개 파일)")
    return out


def backup_loop() -> None:
    while True:
        try:
            backup_once()
        except Exception as e:      # 백업 실패가 서버를 멈추지 않게
            log(f"자동 백업 실패: {e}")
        time.sleep(1800)


# ---------------------------------------------------------------- 공유 폴더 감시
def watch_loop(folder: Path, interval: int) -> None:
    last = None
    if STORE.meta:  # 이미 더 최신 업로드가 있으면 시작할 때 옛 파일로 덮어쓰지 않음
        try:
            up = dt.datetime.fromisoformat(STORE.meta["uploadedAt"]).timestamp()
            files = [p for p in folder.glob("*.xlsx") if not p.name.startswith("~$")]
            if files:
                newest = max(files, key=lambda p: p.stat().st_mtime)
                if newest.stat().st_mtime <= up:
                    last = (newest.name, newest.stat().st_mtime, newest.stat().st_size)
        except Exception:
            pass
    while True:
        try:
            files = [p for p in folder.glob("*.xlsx") if not p.name.startswith("~$")]
            if files:
                newest = max(files, key=lambda p: p.stat().st_mtime)
                st = newest.stat()
                sig = (newest.name, st.st_mtime, st.st_size)
                if sig != last:
                    time.sleep(3)  # 저장이 끝날 때까지 잠시 대기
                    st2 = newest.stat()
                    if (st2.st_mtime, st2.st_size) == sig[1:]:
                        sheets = read_xlsx(newest.read_bytes())
                        meta = STORE.save(sheets, {"fileName": newest.name, "uploadedBy": "공유 폴더", "source": "folder"})
                        last = sig
                        log(f"공유 폴더 반영: {newest.name} (버전 {meta['version']})")
        except PermissionError:
            log("파일이 열려 있어 다음 주기에 다시 읽습니다")
        except Exception as e:  # 잘못된 파일이 있어도 서버는 계속 동작
            log(f"공유 폴더 읽기 실패: {e}")
        time.sleep(interval)


# ---------------------------------------------------------------- HTTP
# ---------------------------------------------------------------- 사용자 · 로그인
ROLES = ("viewer", "editor", "admin")                    # 뷰어 < 편집 < 관리자
ROLE_KO = {"viewer": "뷰어", "editor": "편집", "admin": "관리자"}
SESSION_HOURS = 12            # 관리자: 로그인 뒤 12시간 고정 / 뷰어·편집: 12시간 동안 화면 활동이 없으면 로그아웃
AUDIT_MAX = 5 * 1024 * 1024      # audit.log 가 이 크기를 넘으면 audit-날짜.log 로 보관
ID_RE = re.compile(r"^[A-Za-z0-9_.-]{3,20}$")


def pw_ok(pw: str) -> bool:
    return isinstance(pw, str) and 8 <= len(pw) <= 64 and re.search(r"[A-Za-z]", pw) and re.search(r"\d", pw)


class Users:
    """data/users.json — 비밀번호는 PBKDF2-SHA256(20만 회)+솔트로만 저장. 기록은 data/audit.log"""

    def __init__(self, folder: Path):
        self.path = folder / "users.json"
        self.audit = folder / "audit.log"
        self.lock = threading.Lock()
        self.data = {"users": {}, "ips": {}}
        if self.path.exists():
            try:
                self.data = json.loads(self.path.read_text("utf-8"))
                self.data.setdefault("ips", {})
            except Exception:
                sys.exit(f"{self.path} 파일을 읽을 수 없습니다. 파일을 확인하세요.")

    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), "utf-8")
        os.replace(tmp, self.path)

    @staticmethod
    def _hash(pw: str, salt: str) -> str:
        return hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), bytes.fromhex(salt), 200_000).hex()

    def log(self, actor: str, action: str, detail: str = "", ip: str = ""):
        clean = lambda x: re.sub(r"[\x00-\x1f\x7f\u2028\u2029]", " ", str(x))[:200]   # 줄바꿈·탭으로 가짜 기록 줄을 만들지 못하게
        line = f"{dt.datetime.now():%Y-%m-%d %H:%M:%S}\t{clean(actor)}\t{clean(action)}\t{clean(detail)}\t{clean(ip)}\n"
        with self.lock:
            try:
                if self.audit.exists() and self.audit.stat().st_size > AUDIT_MAX:      # 너무 커지면 날짜를 붙여 보관하고 새로 시작
                    os.replace(self.audit, self.audit.with_name(f"audit-{dt.datetime.now():%Y%m%d-%H%M%S}.log"))
            except OSError:
                pass
            with open(self.audit, "a", encoding="utf-8") as f:
                f.write(line)
        log(f"[기록] {actor} · {action} · {detail}")

    def audit_tail(self, n=60):
        if not self.audit.exists():
            return []
        with open(self.audit, "rb") as f:                 # 끝부분 64KB만 읽음
            f.seek(0, 2)
            size = f.tell()
            f.seek(max(0, size - 65536))
            lines = f.read().decode("utf-8", "replace").splitlines()
        if size > 65536:
            lines = lines[1:]                             # 잘린 첫 줄 버림
        lines = lines[-n:]
        return [dict(zip(("t", "who", "act", "detail", "ip"), (l.split("\t") + [""] * 5)[:5])) for l in reversed(lines)]

    def all(self) -> list:
        """사용자 목록 사본 (다른 요청이 동시에 등록·삭제해도 안전)"""
        with self.lock:
            return list(self.data["users"].values())

    def has_admin(self) -> bool:
        return any(u.get("role") == "admin" and u.get("status") == "active" for u in self.all())

    def get(self, uid: str):
        return self.data["users"].get((uid or "").lower())

    def add(self, uid, pw, name, dept, ip, admin=False):
        salt = secrets.token_hex(16)
        u = {"id": uid, "name": name, "dept": dept, "salt": salt, "hash": self._hash(pw, salt),
             "role": "admin" if admin else None, "status": "active" if admin else "pending",
             "created": dt.datetime.now().isoformat(timespec="seconds"), "ip": ip, "lastLogin": None, "lastIp": None}
        with self.lock:
            if uid.lower() in self.data["users"]:      # 같은 아이디가 동시에 등록되는 경우
                return None
            self.data["users"][uid.lower()] = u
            self._save()
        return u

    def reapply(self, uid, pw, name, dept, ip):
        """거절된 아이디의 재신청: 새 비밀번호·부서·이름으로 바꾸고 다시 승인 대기로"""
        with self.lock:
            u = self.data["users"].get(uid.lower())
            if not u or u.get("status") != "rejected":
                return None
            u["salt"] = secrets.token_hex(16)
            u["hash"] = self._hash(pw, u["salt"])
            u.update(id=uid, name=name, dept=dept, role=None, status="pending", ip=ip, reapplied=(u.get("reapplied") or 0) + 1,
                     created=dt.datetime.now().isoformat(timespec="seconds"), approvedBy=None, approvedAt=None, mustChange=False)
            self._save()
            return u

    def verify(self, uid, pw):
        u = self.get(uid)
        if not u or not isinstance(pw, str):
            hashlib.pbkdf2_hmac("sha256", b"x", b"y" * 16, 200_000)      # 없는 아이디도 같은 시간 소요
            return None
        return u if hmac.compare_digest(self._hash(pw, u["salt"]), u["hash"]) else None

    def update(self, uid, **kw):
        with self.lock:
            u = self.data["users"].get(uid.lower())
            if not u:
                return None
            if "pw" in kw:
                pw = kw.pop("pw")
                u["salt"] = secrets.token_hex(16)
                u["hash"] = self._hash(pw, u["salt"])
            u.update(kw)
            self._save()
            return u

    def delete(self, uid):
        with self.lock:
            self.data["users"].pop(uid.lower(), None)
            self._save()

    def mark_ip(self, ip, uid):
        with self.lock:
            self.data["ips"][ip] = uid
            self._save()

    def known_ip(self, ip) -> bool:
        return ip in self.data["ips"]

    def public(self, u):
        return {k: u.get(k) for k in ("id", "name", "dept", "role", "status", "created", "ip", "lastLogin", "lastIp", "approvedBy", "approvedAt", "reapplied")}


USERS: Users
SESS: dict = {}            # 토큰의 SHA-256 → {uid, exp, born, ck} (토큰 원문은 서버에 두지 않음)
SESS_LOCK = threading.Lock()
SESS_FILE: Path | None = None      # data/sessions.json — 서버를 다시 켜도 로그인 유지
COOKIE_DAYS = 30                   # 뷰어·편집 쿠키 보관 기간 (서버가 SESSION_HOURS 무활동이면 먼저 끊음)


def tk(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def sess_save() -> None:
    """SESS_LOCK 을 잡은 상태에서 호출"""
    if not SESS_FILE:
        return
    try:
        tmp = SESS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(SESS), "utf-8")
        os.replace(tmp, SESS_FILE)
    except OSError as e:
        log(f"로그인 유지 정보 저장 실패: {e}")


def sess_load() -> None:
    if not SESS_FILE or not SESS_FILE.exists():
        return
    try:
        data = json.loads(SESS_FILE.read_text("utf-8"))
        now = time.time()
        with SESS_LOCK:
            for k, v in data.items():
                if isinstance(v, dict) and isinstance(v.get("uid"), str) and v.get("exp", 0) > now:
                    SESS[k] = v
    except Exception:      # 손상된 파일은 무시 (모두 다시 로그인)
        pass


def cookie(token: str, admin: bool) -> str:
    age = SESSION_HOURS * 3600 if admin else COOKIE_DAYS * 86400
    return f"b365s={token}; Path=/; Max-Age={age}; HttpOnly; SameSite=Strict"
FAILS: dict = {}           # IP → [실패 시각...] (로그인 10회/10분 초과 시 잠시 차단)


def is_local(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip.split("%")[0])
        if a.version == 6 and a.ipv4_mapped:
            a = a.ipv4_mapped
        return a.is_loopback
    except ValueError:
        return False


# 화면은 파일 하나(스크립트·스타일 내장)라 'unsafe-inline'은 허용하되, 외부 주소 연결·불러오기는 모두 막음
CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data: blob:; font-src 'self' data:; connect-src 'self'; object-src 'none'; "
       "base-uri 'none'; form-action 'self'; frame-ancestors 'none'")


class Handler(BaseHTTPRequestHandler):
    server_version = "Blue365/1.0"
    timeout = 30               # 30초 동안 아무것도 오지 않는 연결은 끊음

    def log_message(self, fmt, *args):  # 접속 기록은 요약해서
        quiet = self.path.startswith("/api/status") or self.path.startswith("/api/me")
        if not quiet or (len(args) > 1 and str(args[1]) not in ("200", "304")):   # 상태 확인은 실패했을 때만 기록
            log(f"{self.client_address[0]} {fmt % args}")

    def _send(self, code: int, body, ctype="application/json; charset=utf-8", extra: dict | None = None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")          # 다른 사이트 안에 끼워 넣기 금지
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CSP)      # 외부 주소로 데이터를 보내거나 불러오지 못하게
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        if getattr(self, "_cookie", None) and "Set-Cookie" not in (extra or {}):
            self.send_header("Set-Cookie", self._cookie)
            self._cookie = None
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _redirect(self, to: str):
        self.send_response(302)
        self.send_header("Location", to)
        self.send_header("Content-Length", "0")
        self.end_headers()

    @property
    def ip(self) -> str:
        return self.client_address[0]

    def _guard(self) -> bool:
        if allowed(self.ip):
            return True
        log(f"접속 거절: {self.ip} (허용 대역 밖)")
        self._send(403, "이 서버는 사내망에서만 접속할 수 있습니다.", "text/plain; charset=utf-8")
        return False

    # ---- 세션
    def _token(self):
        c = SimpleCookie()
        try:
            c.load(self.headers.get("Cookie", ""))
        except Exception:
            return None
        m = c.get("b365s")
        return m.value if m else None

    def _user(self):
        t = self._token()
        if not t:
            return None
        h, now = tk(t), time.time()
        with SESS_LOCK:
            s = SESS.get(h)
            if not s or s["exp"] < now:
                if SESS.pop(h, None):
                    sess_save()
                return None
        u = USERS.get(s["uid"])
        if not u or u.get("status") != "active" or u.get("role") not in ROLES:
            return None
        # 뷰어·편집: 화면이 열려 있으면(20초마다 확인 요청) 계속 연장 → 상황판이 로그아웃되지 않음. 관리자는 연장하지 않음
        if u["role"] != "admin" and s["exp"] - now < SESSION_HOURS * 3600 - 600:
            with SESS_LOCK:
                s["exp"] = now + SESSION_HOURS * 3600
                if now - s.get("ck", 0) > 86400:          # 쿠키도 하루에 한 번 새로 내려 줌
                    s["ck"] = now
                    self._cookie = cookie(t, False)
                sess_save()
        return u

    def _need(self, role: str, temp_ok: bool = False):
        """권한 확인: 부족하면 401/403 응답 후 None. 임시 비밀번호 사용자는 비밀번호를 바꾸기 전까지 막음"""
        u = self._user()
        if not u:
            self._send(401, {"error": "로그인이 필요합니다", "login": "/login"})
            return None
        if u.get("mustChange") and not temp_ok:
            self._send(403, {"error": "임시 비밀번호입니다. 먼저 비밀번호를 바꿔 주세요", "mustChange": True, "login": "/account"})
            return None
        if ROLES.index(u["role"]) < ROLES.index(role):
            self._send(403, {"error": f"{ROLE_KO[role]} 권한이 필요합니다"})
            return None
        return u

    def _body(self, limit=64 * 1024):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0:
            raise ValueError("보낸 내용이 없습니다")
        if n > limit:
            raise OverflowError
        return json.loads(self.rfile.read(n).decode("utf-8"))

    def _same_origin(self) -> bool:
        o = self.headers.get("Origin")
        if not o:
            return True
        return urlparse(o).netloc == self.headers.get("Host", "")

    def _file(self, p: Path, ctype="text/html; charset=utf-8"):
        if not p.exists():
            return self._send(500, f"{p.name} 파일이 없습니다.", "text/plain; charset=utf-8")
        self._send(200, p.read_bytes(), ctype)

    # ---- GET
    def do_GET(self):
        if not self._guard():
            return
        path = unquote(urlparse(self.path).path)
        if path in ("/", "/index.html", "/cement_plant_3d.html"):
            u = self._user()
            if not u:
                return self._redirect("/login")
            if u.get("mustChange"):
                return self._redirect("/account")
            return self._file(PAGE)
        if path == "/logo.png":
            return self._file(ROOT / "logo.png", "image/png")
        if path == "/login":
            return self._file(ROOT / "login.html")
        if path == "/account":
            if not self._user():
                return self._redirect("/login")
            return self._file(ROOT / "account.html")
        if path == "/api/me":
            u = self._user()
            out = {"user": None, "setup": not USERS.has_admin(), "local": is_local(self.ip), "knownIp": USERS.known_ip(self.ip)}
            if u:
                out["user"] = {k: u.get(k) for k in ("id", "name", "dept", "role")}
                out["user"]["mustChange"] = bool(u.get("mustChange"))
                if u["role"] == "admin" and not u.get("mustChange"):
                    out["pending"] = sum(1 for x in USERS.all() if x.get("status") == "pending")
            return self._send(200, out)
        if path in ("/업로드양식.xlsx", "/template.xlsx"):
            if not self._need("viewer"):
                return
            if not TEMPLATE.exists():
                return self._send(404, {"error": "업로드양식.xlsx가 없습니다"})
            return self._send(200, TEMPLATE.read_bytes(),
                              "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                              {"Content-Disposition": "attachment; filename*=UTF-8''" + quote("업로드양식.xlsx")})
        if path == "/api/status":
            su = self._need("viewer")
            if not su:
                return
            m = STORE.meta or {}
            return self._send(200, {"app": "blue365", "version": m.get("version"), "meta": STORE.meta,
                                    "needKey": bool(KEY), "watch": bool(WATCH), "urls": TEAM_URLS, "auth": True, "page": page_build(), "cfg": settings_read()[1], "sokbo": sokbo_read()[1], "yard": yard_read()[1], "kop": kop_read()[1], "act": act_read()[1], "yardWatch": dict(YWATCH) if YWATCH["on"] else None,
                                    "sokboWatch": {k: SWATCH[k] for k in ("on", "folder", "every", "last", "ok", "err", "got")},
                                    "mms": {**{k: v for k, v in MMS.items() if k != "alarmed"}, "t": MMSV["t"], "now": dt.datetime.now().isoformat(timespec="seconds")} if MMS["on"] else None})
        if path == "/api/settings":
            if not self._need("viewer"):
                return
            d, stamp = settings_read()
            return self._send(200, {"settings": d, "stamp": stamp})
        if path == "/api/weather":
            if not self._need("viewer"):
                return
            return self._send(200, wx_get())
        if path == "/api/weather/hist":
            if not self._need("viewer"):
                return
            qs = parse_qs(urlparse(self.path).query)
            try:
                return self._send(200, wx_hist(qs.get("from", [""])[0], qs.get("to", [""])[0]))
            except ValueError as e:
                return self._send(400, {"error": str(e) or "날짜 형식은 YYYY-MM-DD 입니다"})
            except Exception as e:
                log(f"지난 날씨 받기 실패: {str(e)[:160]}")
                return self._send(502, {"error": f"지난 날씨를 받지 못했습니다 ({str(e)[:120]}). 잠시 뒤 다시 시도하세요"})
        if path == "/api/yard":
            if not self._need("viewer"):
                return
            d, _ = yard_read()
            return self._send(200, dict(d or {"yard": None, "meta": None}, hist=yard_hist_read()))
        if path == "/api/actions":
            if not self._need("viewer"):
                return
            d, v = act_read()
            return self._send(200, {"items": d.get("items") or [], "ver": v})
        if path == "/api/ships":
            if not self._need("viewer"):
                return
            return self._send(200, {"ships": ships_read(), "voyages": voyages_read()})
        if path == "/api/kop":
            if not self._need("viewer"):
                return
            d, _ = kop_read()
            return self._send(200, d or {"kop": None, "meta": None})
        if path == "/api/sokbo":
            if not self._need("viewer"):
                return
            d, _ = sokbo_read()
            return self._send(200, dict(d, hist=sokhist_read())) if d else self._send(404, {"error": "아직 올라온 출하속보가 없습니다", "hist": sokhist_read()})
        if path == "/api/mms/hist":
            if not self._need("viewer"):
                return
            qs = parse_qs(urlparse(self.path).query)
            g = lambda n: qs.get(n, [""])[0]
            try:
                return self._send(200, mmsh_read(g("eq"), g("key"), g("from"), g("to")))
            except ValueError as e:
                return self._send(400, {"error": str(e) or "날짜 형식은 YYYY-MM-DD 입니다"})
        if path == "/api/mms/tags":
            if not self._need("admin"):
                return
            return self._send(200, {"folder": MMS_PATHS["har"].name, "files": mms_tag_files(MMS_PATHS["har"]), "last": MMSTAG["last"], "map": MMS_PATHS["map"].name})
        if path == "/api/mms/tags/csv":
            if not self._need("admin"):
                return
            n = parse_qs(urlparse(self.path).query).get("name", [""])[0]
            f = MMS_PATHS["har"] / n
            if not re.match(r"MMS_screen_tags_\d{8}_\d{4}\.csv$", n) or not f.is_file():
                return self._send(404, {"error": "결과 CSV가 없습니다"})
            return self._send(200, f.read_bytes(), "text/csv; charset=utf-8", {"Content-Disposition": "attachment; filename=" + n})
        if path == "/api/mms":
            if not self._need("viewer"):
                return
            return self._send(200, {"t": MMSV["t"], "vals": MMSV["vals"], "ok": MMS["ok"], "err": MMS["err"], "downSince": MMS["downSince"]})
        if path == "/api/dataset":
            if not self._need("viewer"):
                return
            b = STORE.read()
            return self._send(200, b) if b else self._send(404, {"error": "아직 올라온 데이터가 없습니다"})
        if path == "/api/admin/users":
            if not self._need("admin"):
                return
            users = sorted(USERS.all(), key=lambda x: (x.get("status") != "pending", x.get("created") or ""))
            return self._send(200, {"users": [USERS.public(u) for u in users], "audit": USERS.audit_tail()})
        self._send(404, {"error": "없는 주소입니다"})

    # ---- POST
    def do_POST(self):
        if not self._guard():
            return
        if not self._same_origin():
            return self._send(403, {"error": "다른 사이트에서 온 요청은 받지 않습니다"})
        if not (self.headers.get("Content-Type") or "").lower().startswith("application/json"):
            return self._send(415, {"error": "JSON 형식 요청만 받습니다"})
        path = unquote(urlparse(self.path).path)
        try:
            if path == "/api/dataset":
                return self._upload()
            body = self._body(8 * 1024 * 1024 if path in ("/api/mms/tags", "/api/kop") else 64 * 1024)
        except OverflowError:
            return self._send(413, {"error": "보낸 내용이 너무 큽니다"})
        except (ValueError, UnicodeDecodeError) as e:
            return self._send(400, {"error": f"형식 오류: {e}"})
        if not isinstance(body, dict):
            return self._send(400, {"error": "형식 오류"})
        if path == "/api/login":
            return self._login(body)
        if path == "/api/logout":
            t = self._token()
            with SESS_LOCK:
                if SESS.pop(tk(t), None) if t else None:
                    sess_save()
            return self._send(200, {"ok": True}, extra={"Set-Cookie": "b365s=; Path=/; Max-Age=0; HttpOnly; SameSite=Strict"})
        if path == "/api/register":
            return self._register(body)
        if path == "/api/password":
            return self._password(body)
        if path == "/api/admin/user":
            return self._admin(body)
        if path == "/api/settings":
            return self._settings(body)
        if path == "/api/sokbo":
            return self._sokbo(body)
        if path == "/api/sokbo-hist":
            return self._sokhist(body)
        if path == "/api/yard":
            return self._yard(body)
        if path == "/api/kop":
            return self._kop(body)
        if path == "/api/mms/tags":
            return self._mmstags(body)
        if path == "/api/ships":
            return self._ships(body)
        if path == "/api/actions":
            return self._actions(body)
        if path == "/api/ships/voyages":
            return self._voyages(body)
        self._send(404, {"error": "없는 주소입니다"})

    def _mmstags(self, b):
        """MMS 태그 추출 (관리자): paste = 복사한 글자를 화면 파일로 저장 · run = 폴더 읽기·점검 · delete = 파일 하나 지움 · delhar = HAR 모두 지움.
        MMS에는 접속하지 않음. HAR에는 로그인 정보가 있어 읽은 뒤 지우기를 권함"""
        u = self._need("admin")
        if not u:
            return
        act, folder = b.get("action"), MMS_PATHS["har"]
        with MMSTAG_LOCK:
            try:
                folder.mkdir(exist_ok=True)
                if act == "paste":
                    name, txt = mms_tag_name(b.get("name")), str(b.get("text") or "")
                    if not txt.strip():
                        return self._send(400, {"error": "붙여넣은 글자가 없습니다"})
                    if not mms_tags_in(txt) and not re.search(r"NO[67]_DCS\.", txt, re.I):
                        return self._send(400, {"error": "MMS 태그가 보이지 않습니다 — F12 › Network › getOpcTag… 요청의 Payload와 Response를 복사해 붙여넣으세요"})
                    ext = str(b.get("ext") or "txt").lower()
                    f = folder / (name + "." + (ext if ext in ("txt", "har", "json") else "txt"))
                    f.write_text(txt, "utf-8")
                    USERS.log(u["id"], "MMS 태그 파일 저장", f.name, self.ip)
                    return self._send(200, {"ok": True, "saved": f.name, "files": mms_tag_files(folder)})
                if act == "run":
                    res = mms_tag_run()
                    USERS.log(u["id"], "MMS 태그 추출", f"{len(res['files'])}개 파일 · 태그 {res['tags']}개", self.ip)
                    return self._send(200, {"ok": True, "last": res, "files": mms_tag_files(folder)})
                if act == "delete":
                    n = str(b.get("name") or "")
                    f = folder / n
                    if "/" in n or "\\" in n or n.startswith(".") or not f.is_file() or not (f.suffix.lower() in MMS_TAG_EXT or f.suffix.lower() == ".csv"):
                        return self._send(404, {"error": "없는 파일입니다"})
                    f.unlink()
                    USERS.log(u["id"], "MMS 태그 파일 지움", n, self.ip)
                    return self._send(200, {"ok": True, "files": mms_tag_files(folder)})
                if act == "delhar":
                    hs = [p for p in folder.iterdir() if p.is_file() and p.suffix.lower() == ".har"]
                    for p in hs:
                        p.unlink()
                    USERS.log(u["id"], "MMS HAR 지움", f"{len(hs)}개", self.ip)
                    return self._send(200, {"ok": True, "deleted": len(hs), "files": mms_tag_files(folder)})
            except ValueError as e:
                return self._send(400, {"error": str(e)})
            except MMSError as e:
                return self._send(400, {"error": str(e)})
            except OSError as e:
                return self._send(500, {"error": f"폴더 작업 실패 ({str(e)[:120]})"})
        return self._send(400, {"error": "알 수 없는 요청"})

    def _actions(self, b):
        """조치 기록 쓰기·고치기·효과 판정·지우기 (편집 이상) → data/actions.json"""
        u = self._need("editor")
        if not u:
            return
        try:
            d, r = act_put(b if isinstance(b, dict) else {}, f"{u['dept']} {u['name']}")
        except ValueError as e:
            return self._send(400, {"error": str(e)})
        what = {"save": "조치 기록", "res": "조치 효과 판정", "del": "조치 기록 지움"}.get(b.get("op"), "조치")
        USERS.log(u["id"], what, f"{r.get('at', '')} {r.get('pt', '')} {r.get('item', '')} {r.get('res', '') if b.get('op') == 'res' else r.get('what', '')[:60]}", self.ip)
        return self._send(200, {"ok": True, "items": d["items"], "ver": d["ver"], "id": r.get("id")})

    def _ships(self, b):
        """선박 IMO·MMSI 등록 (편집 이상) → data/ships.json"""
        u = self._need("editor")
        if not u:
            return
        try:
            d = ships_put(b.get("name"), b, f"{u['dept']} {u['name']}")
        except ValueError as e:
            return self._send(400, {"error": str(e)})
        USERS.log(u["id"], "선박 등록", f"{ship_key(b.get('name'))} IMO {b.get('imo') or '-'} MMSI {b.get('mmsi') or '-'}", self.ip)
        return self._send(200, {"ok": True, "ships": d})

    def _voyages(self, b):
        """화면이 읽은 출하속보의 선박 줄 → 항차 기록 (지금 서버의 속보 버전일 때만)"""
        u = self._need("viewer")
        if not u:
            return
        d, ver = sokbo_read()
        if not d or not ver or str(b.get("version")) != str(ver):
            return self._send(409, {"error": "지금 서버의 출하속보와 다릅니다"})
        n = voyages_put(str(b.get("date", "")), b.get("vessels"))
        return self._send(200, {"ok": True, "n": n, "voyages": voyages_read()})

    def _yard(self, b):
        """원료 야드 재고 직접 입력 (편집 이상, 본인 비밀번호 다시 확인)"""
        u = self._need("editor")
        if not u:
            return
        if not USERS.verify(u["id"], b.get("password")):
            USERS.log(u["id"], "업로드 비밀번호 틀림", "원료 야드", self.ip)
            return self._send(401, {"error": "비밀번호가 맞지 않습니다 (입력 확인)"})
        try:
            y = yard_clean(b.get("yard"))
        except ValueError as e:
            return self._send(400, {"error": str(e)})
        meta = yard_store(y, f"{u['dept']} {u['name']}", "input")
        USERS.log(u["id"], "원료 야드 재고 입력", f"{y['date']} {y['shift']}차", self.ip)
        d, _ = yard_read()
        return self._send(200, {"ok": True, "yard": d["yard"], "meta": meta, "hist": yard_hist_read()})

    def _sokhist(self, b):
        """드라이브 폴더로 받은 PDF는 화면이 읽으므로, 처음 읽은 화면이 그 날짜 재고를 기록 (지금 서버의 속보 버전·날짜일 때만, 날짜당 한 번)"""
        u = self._need("viewer")
        if not u:
            return
        d, ver = sokbo_read()
        if not d or not ver or str(b.get("version")) != str(ver) or d.get("sokbo") is not None:
            return self._send(409, {"error": "지금 서버의 출하속보와 다릅니다"})
        ok = sokhist_put(str(b.get("date", "")), b.get("stock"), "pdf")
        return self._send(200, {"ok": ok, "hist": sokhist_read()})

    def _kop(self, b):
        """킬른 운전일보 올리기 (편집 이상, 본인 비밀번호 다시 확인) → data/kop.json. kop 가 null 이면 지움"""
        u = self._need("editor")
        if not u:
            return
        if KEY and not hmac.compare_digest(self.headers.get("X-Upload-Key", "").encode(), KEY.encode()):
            return self._send(401, {"error": "업로드 비밀번호(서버 --key)가 맞지 않습니다"})
        if not USERS.verify(u["id"], b.get("password")):
            USERS.log(u["id"], "업로드 비밀번호 틀림", "킬른 운전일보", self.ip)
            return self._send(401, {"error": "비밀번호가 맞지 않습니다 (업로드 확인)"})
        try:
            k = kop_clean(b.get("kop"))
            if k is not None:
                if not isinstance(k, dict) or k.get("kind") != "kop" or not isinstance(k.get("kilns"), dict) or not isinstance(k.get("streams"), dict):
                    raise ValueError("운전일보 형식이 올바르지 않습니다")
                if any(not re.fullmatch(r"K[3-7]", str(x)) for x in k["kilns"]):
                    raise ValueError("호기 이름이 올바르지 않습니다")
        except ValueError as e:
            return self._send(400, {"error": str(e)})
        now = dt.datetime.now()
        fn = re.sub(r"[<>`\\/:*?\"|]", "", str((b.get("meta") or {}).get("fileName") or ""))[:200]
        meta = {"version": now.strftime("%Y%m%d%H%M%S%f"), "uploadedAt": now.isoformat(timespec="seconds"),
                "uploadedBy": f"{u['dept']} {u['name']}", "fileName": fn, "source": "upload"}
        p = kop_path()
        with SETTINGS_LOCK:
            if k is not None:   # 이번에 올린 호기만 바꾸고 나머지 호기는 그대로 둠
                try:
                    old = (json.loads(p.read_text("utf-8")) or {}).get("kop") or {}
                except (OSError, ValueError):
                    old = {}
                if isinstance(old, dict):
                    for f in ("kilns", "streams", "atm"):
                        if isinstance(old.get(f), dict) and isinstance(k.get(f), dict):
                            k[f] = {**old[f], **k[f]}
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps({"kop": k, "meta": meta}, ensure_ascii=False, separators=(",", ":")), "utf-8")
            os.replace(tmp, p)
        kl = ",".join(sorted((k or {}).get("kilns", {}))) or "지움"
        USERS.log(u["id"], "킬른 운전일보 업로드", f"보관 {kl} · {fn[:80]}", self.ip)
        self._send(200, {"ok": True, "kop": k, "meta": meta})

    def _sokbo(self, b):
        """출하속보 올리기 (편집 이상, 본인 비밀번호 다시 확인) → data/sokbo.json"""
        u = self._need("editor")
        if not u:
            return
        if KEY and not hmac.compare_digest(self.headers.get("X-Upload-Key", "").encode(), KEY.encode()):
            return self._send(401, {"error": "업로드 비밀번호(서버 --key)가 맞지 않습니다"})
        if not USERS.verify(u["id"], b.get("password")):
            USERS.log(u["id"], "업로드 비밀번호 틀림", "출하속보", self.ip)
            return self._send(401, {"error": "비밀번호가 맞지 않습니다 (업로드 확인)"})
        try:
            s = sokbo_clean(b.get("sokbo"))
            if not isinstance(s, dict) or s.get("kind") != "sokbo" or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(s.get("date", ""))):
                raise ValueError("출하속보 형식이 올바르지 않습니다")
        except ValueError as e:
            return self._send(400, {"error": str(e)})
        now = dt.datetime.now()
        fn = re.sub(r"[<>`\\/:*?\"|]", "", str((b.get("meta") or {}).get("fileName") or ""))[:80]
        meta = {"version": now.strftime("%Y%m%d%H%M%S%f"), "uploadedAt": now.isoformat(timespec="seconds"),
                "uploadedBy": f"{u['dept']} {u['name']}", "fileName": fn, "date": s["date"], "source": "upload"}
        p = sokbo_path()
        with SETTINGS_LOCK:
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps({"sokbo": s, "meta": meta}, ensure_ascii=False), "utf-8")
            os.replace(tmp, p)
        sokhist_put(s["date"], s.get("stock"), "upload")
        USERS.log(u["id"], "출하속보 업로드", f"{s['date']} {fn}", self.ip)
        self._send(200, {"ok": True, "sokbo": s, "meta": meta})

    def _login(self, b):
        now = time.time()
        fails = [t for t in FAILS.get(self.ip, []) if now - t < 600]
        FAILS[self.ip] = fails
        if len(fails) >= 10:
            return self._send(429, {"error": "로그인 실패가 많아 10분간 잠겼습니다. 잠시 후 다시 시도하세요."})
        u = USERS.verify(str(b.get("id", "")), b.get("pw"))
        if not u:
            fails.append(now)
            tried = str(b.get("id", ""))
            USERS.log(tried if ID_RE.match(tried) else "(형식 오류 아이디)", "로그인 실패", "", self.ip)
            return self._send(401, {"error": "아이디 또는 비밀번호가 맞지 않습니다"})
        st = u.get("status")
        if st == "pending":
            return self._send(403, {"error": "관리자 승인을 기다리는 중입니다. 승인되면 로그인할 수 있습니다."})
        if st == "rejected":
            return self._send(403, {"error": "등록 요청이 거절되었습니다. ‘ID 등록’ 탭에서 같은 아이디로 다시 신청할 수 있습니다."})
        if st != "active" or u.get("role") not in ROLES:
            return self._send(403, {"error": "사용이 중지된 계정입니다. 관리자에게 문의하세요."})
        FAILS.pop(self.ip, None)
        t = secrets.token_urlsafe(32)
        with SESS_LOCK:
            for k in [k for k, s in SESS.items() if s["exp"] < now]:
                SESS.pop(k, None)
            SESS[tk(t)] = {"uid": u["id"].lower(), "exp": now + SESSION_HOURS * 3600, "born": now, "ck": now}
            sess_save()
        USERS.update(u["id"], lastLogin=dt.datetime.now().isoformat(timespec="seconds"), lastIp=self.ip)
        USERS.mark_ip(self.ip, u["id"])
        USERS.log(u["id"], "로그인", ROLE_KO[u["role"]], self.ip)
        return self._send(200, {"ok": True, "user": {**{k: u.get(k) for k in ("id", "name", "dept", "role")}, "mustChange": bool(u.get("mustChange"))}},
                          extra={"Set-Cookie": cookie(t, u["role"] == "admin")})

    def _register(self, b):
        uid, pw = str(b.get("id", "")).strip(), b.get("pw")
        name, dept = str(b.get("name", "")).strip()[:20], str(b.get("dept", "")).strip()[:30]
        if not ID_RE.match(uid):
            return self._send(400, {"error": "아이디는 영문·숫자·_ . - 로 3~20자입니다"})
        if not pw_ok(pw):
            return self._send(400, {"error": "비밀번호는 영문과 숫자를 섞어 8자 이상으로 정해 주세요"})
        if not name or not dept or re.search(r"[<>&\"'`]", name + dept):
            return self._send(400, {"error": "부서와 이름을 바르게 적어 주세요"})
        old = USERS.get(uid)
        again = bool(old) and old.get("status") == "rejected" and not b.get("setup")     # 거절된 요청은 다시 신청할 수 있음
        if old and not again:
            return self._send(409, {"error": "이미 있는 아이디입니다"})
        setup = bool(b.get("setup"))
        if setup:
            if USERS.has_admin():
                return self._send(403, {"error": "관리자 계정이 이미 있습니다"})
            if not is_local(self.ip):
                return self._send(403, {"error": "관리자 계정은 서버 PC에서만 만들 수 있습니다"})
            if not USERS.add(uid, pw, name, dept, self.ip, admin=True):
                return self._send(409, {"error": "이미 있는 아이디입니다"})
            USERS.log(uid, "관리자 계정 생성", f"{dept} {name}", self.ip)
            return self._send(200, {"ok": True, "admin": True})
        pend = sum(1 for x in USERS.all() if x.get("status") == "pending" and x.get("ip") == self.ip)
        if pend >= 3:
            return self._send(429, {"error": "이 PC에서 승인 대기 중인 요청이 이미 3건 있습니다"})
        if again:
            if not USERS.reapply(uid, pw, name, dept, self.ip):
                return self._send(409, {"error": "이미 있는 아이디입니다"})
            USERS.log(uid, "ID 재등록 요청", f"{dept} {name} (이전 요청 거절됨)", self.ip)
            return self._send(200, {"ok": True, "again": True})
        if not USERS.add(uid, pw, name, dept, self.ip):
            return self._send(409, {"error": "이미 있는 아이디입니다"})
        USERS.log(uid, "ID 등록 요청", f"{dept} {name}", self.ip)
        return self._send(200, {"ok": True})

    def _password(self, b):
        u = self._need("viewer", temp_ok=True)
        if not u:
            return
        if not USERS.verify(u["id"], b.get("old")):
            return self._send(401, {"error": "현재 비밀번호가 맞지 않습니다"})
        if not pw_ok(b.get("new")):
            return self._send(400, {"error": "새 비밀번호는 영문과 숫자를 섞어 8자 이상으로 정해 주세요"})
        if b.get("new") == b.get("old"):
            return self._send(400, {"error": "새 비밀번호가 지금 비밀번호와 같습니다"})
        USERS.update(u["id"], pw=b["new"], mustChange=False)
        keep = tk(self._token() or "")             # 다른 PC에 남은 로그인은 끊음 (지금 화면은 유지)
        with SESS_LOCK:
            for k in [k for k, x in SESS.items() if x["uid"] == u["id"].lower() and k != keep]:
                SESS.pop(k, None)
            sess_save()
        USERS.log(u["id"], "비밀번호 변경", "", self.ip)
        return self._send(200, {"ok": True})

    def _settings(self, b):
        me = self._need("admin")                    # 관리기준은 관리자만 바꿈
        if not me:
            return
        try:
            d = settings_clean(b.get("settings"))
        except ValueError as e:
            return self._send(400, {"error": str(e)})
        d["at"] = dt.datetime.now().isoformat(timespec="seconds")
        d["by"] = f"{me['dept']} {me['name']}"
        p = settings_path()
        with SETTINGS_LOCK:
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), "utf-8")
            os.replace(tmp, p)
        USERS.log(me["id"], "관리기준 변경", f"f-CaO {d['fcao']['target']}±{d['fcao']['tol']}%, 주의 {d['fcao']['warnRate']}%, LSF {len(d['lsf'])}곳, 월별 비용 {len(d['costm'])}개월", self.ip)
        return self._send(200, {"ok": True, "settings": d, "stamp": d["at"]})

    def _admin(self, b):
        me = self._need("admin")
        if not me:
            return
        uid, act = str(b.get("id", "")), b.get("action")
        u = USERS.get(uid)
        if not u:
            return self._send(404, {"error": "없는 사용자입니다"})
        if u["id"].lower() == me["id"].lower() and act in ("role", "disable", "delete", "reject"):
            return self._send(400, {"error": "자기 계정의 권한·상태는 바꿀 수 없습니다 (관리자 잠김 방지)"})
        now = dt.datetime.now().isoformat(timespec="seconds")
        role = b.get("role")
        if act in ("approve", "role"):
            if role not in ROLES:
                return self._send(400, {"error": "권한을 골라 주세요"})
            USERS.update(uid, role=role, status="active", approvedBy=me["id"], approvedAt=now)
            USERS.log(me["id"], "승인" if act == "approve" else "권한 변경", f"{u['id']} ({u['dept']} {u['name']}) → {ROLE_KO[role]}", self.ip)
        elif act == "reject":
            USERS.update(uid, status="rejected", role=None)
            USERS.log(me["id"], "등록 거절", f"{u['id']} ({u['dept']} {u['name']})", self.ip)
        elif act == "disable":
            USERS.update(uid, status="disabled")
            self._kill(uid)
            USERS.log(me["id"], "사용 중지", u["id"], self.ip)
        elif act == "enable":
            if u.get("role") not in ROLES:
                return self._send(400, {"error": "먼저 권한을 정해 승인해 주세요"})
            USERS.update(uid, status="active")
            USERS.log(me["id"], "사용 재개", u["id"], self.ip)
        elif act == "reset":
            temp = "B" + secrets.token_hex(4) + "7"
            USERS.update(uid, pw=temp, mustChange=True)
            self._kill(uid)
            USERS.log(me["id"], "비밀번호 초기화", u["id"], self.ip)
            return self._send(200, {"ok": True, "temp": temp})
        elif act == "delete":
            USERS.delete(uid)
            self._kill(uid)
            USERS.log(me["id"], "삭제", u["id"], self.ip)
        else:
            return self._send(400, {"error": "알 수 없는 작업입니다"})
        if act in ("role",):
            self._kill(uid)       # 권한이 바뀌면 다시 로그인
        return self._send(200, {"ok": True})

    @staticmethod
    def _kill(uid):
        with SESS_LOCK:
            for k in [k for k, s in SESS.items() if s["uid"] == uid.lower()]:
                SESS.pop(k, None)
            sess_save()

    def _upload(self):
        u = self._need("editor")
        if not u:
            return
        if KEY and not hmac.compare_digest(self.headers.get("X-Upload-Key", "").encode(), KEY.encode()):
            return self._send(401, {"error": "업로드 비밀번호(서버 --key)가 맞지 않습니다"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0:
            return self._send(400, {"error": "보낸 내용이 없습니다"})
        if n > MAX_BODY:
            return self._send(413, {"error": "파일이 너무 큽니다 (최대 25MB)"})
        try:
            body = json.loads(self.rfile.read(n).decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as e:
            return self._send(400, {"error": f"데이터 형식 오류: {e}"})
        if not isinstance(body, dict):
            return self._send(400, {"error": "데이터 형식 오류"})
        if not USERS.verify(u["id"], body.get("password")):          # 업로드할 때마다 본인 비밀번호 다시 확인
            USERS.log(u["id"], "업로드 비밀번호 틀림", "", self.ip)
            return self._send(401, {"error": "비밀번호가 맞지 않습니다 (업로드 확인)"})
        meta_in = body.get("meta") if isinstance(body.get("meta"), dict) else {}
        meta_in["source"] = "upload"                                 # 올린 사람·출처는 서버가 정함
        meta_in["uploadedBy"] = f"{u['dept']} {u['name']}"
        try:
            if body.get("qms") is not None:
                meta = STORE.save(body.get("qms"), meta_in, "qms")
            else:
                meta = STORE.save(body.get("sheets"), meta_in, "sheets")
        except (ValueError, AttributeError) as e:
            return self._send(400, {"error": f"데이터 형식 오류: {e}"})
        USERS.log(u["id"], "데이터 업로드", f"{meta['fileName']} (버전 {meta['version']})", self.ip)
        self._send(200, {"ok": True, "meta": meta})


TEAM_URLS: list[str] = []


def lan_ips() -> list[str]:
    """이 PC의 사내망 IPv4 주소 (팀원 접속용). 실제로 외부에 패킷을 보내지 않습니다."""
    found: list[str] = []
    for probe in ("10.255.255.255", "192.168.255.255", "172.31.255.255"):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect((probe, 1))      # UDP connect 는 경로만 정하고 전송하지 않음
                ip = s.getsockname()[0]
                if ip and not ip.startswith("127.") and ip not in found:
                    found.append(ip)
        except OSError:
            pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127.") and not ip.startswith("169.254.") and ip not in found:
                found.append(ip)
    except OSError:
        pass
    return found


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    global STORE, KEY, WATCH, ALLOW, USERS, HISTORY_MB, SESS_FILE, BACKUP_DIR, BACKUP_KEEP
    ap = argparse.ArgumentParser(description="Blue365 시멘트 공정 3D 팀 공유 서버")
    ap.add_argument("--host", default="0.0.0.0", help="받을 주소 (기본: 모든 네트워크)")
    ap.add_argument("--port", type=int, default=8365, help="포트 (기본 8365)")
    ap.add_argument("--data", default=str(ROOT / "data"), help="데이터 저장 폴더")
    ap.add_argument("--watch", help="최신 .xlsx를 자동으로 읽을 공유 폴더")
    ap.add_argument("--interval", type=int, default=60, help="공유 폴더 확인 주기(초, 기본 60)")
    ap.add_argument("--allow", default="", help="접속 허용 대역, 쉼표로 구분 (예: 192.168.10.0/24,10.20.). 비우면 사내망 사설 IP 전체")
    ap.add_argument("--allow-any", action="store_true", help="접속 대역 제한 끄기 (권장하지 않음)")
    ap.add_argument("--history-mb", type=int, default=HISTORY_MB, help="이력(data/history) 최대 용량 MB (기본 1024)")
    ap.add_argument("--backup-dir", default="", help="자동 백업을 둘 폴더 (기본: 데이터 폴더 안 backup). 다른 디스크·공유 폴더를 권장")
    ap.add_argument("--backup-keep", type=int, default=14, help="보관할 백업 개수 (기본 14일치)")
    ap.add_argument("--no-backup", action="store_true", help="자동 백업 끄기")
    ap.add_argument("--key", default=os.environ.get("B365_UPLOAD_KEY", ""), help="(선택) 업로드에 추가로 요구할 서버 공통 암호")
    ap.add_argument("--sokbo-watch", default="", help="출하속보 PDF가 들어오는 폴더. auto = 구글 드라이브의 ‘Blue365 출하속보’ 폴더를 자동으로 찾음")
    ap.add_argument("--sokbo-interval", type=int, default=60, help="출하속보 폴더 확인 주기(초, 기본 60)")
    ap.add_argument("--yard-watch", default="", help="원료 야드 재고 JSON 폴더. auto = 구글 드라이브의 ‘Blue365 원료재고’ 폴더")
    ap.add_argument("--mms", action="store_true", help="MMS(Manufacturing Monitor)에서 매칭표의 설비 값을 읽기 전용으로 가져옴")
    ap.add_argument("--mms-every", type=int, default=30, help="MMS 값 읽는 주기(초, 기본 30, 최소 10)")
    ap.add_argument("--mms-alarm", type=int, default=10, help="MMS 값이 이 시간(분) 넘게 안 들어오면 끊김 알람 (기본 10, 최소 2)")
    ap.add_argument("--mms-map", default=str(ROOT / MMS_MAP_NAME), help=f"매칭표 엑셀 (기본: 서버 폴더의 {MMS_MAP_NAME})")
    ap.add_argument("--mms-setup", action="store_true", help="MMS 주소·아이디·비밀번호 저장 (로그인 시험 후 저장)")
    ap.add_argument("--mms-test", action="store_true", help="MMS 로그인·값 요청 형식 시험 (서버는 켜지 않음)")
    ap.add_argument("--mms-api", nargs="?", const=str(ROOT / "MMS구조분석"), default=None, help="HAR에서 MMS API 주소·요청·응답 모양만 뽑은 보고서 (MMS에 접속하지 않음, 비밀번호·토큰·태그 이름 없음, 기본 폴더: MMS구조분석)")
    ap.add_argument("--mms-har", nargs="?", const=str(ROOT / "MMS태그추출"), default=None, help="HAR·복사한 글자에서 MMS 태그 추출 → CSV (MMS에 접속하지 않음, 기본 폴더: MMS태그추출)")
    ap.add_argument("--weather-setup", action="store_true", help="날씨: 기상청(공공데이터포털) 인증키 저장 — 없으면 Open-Meteo(시범)")
    a = ap.parse_args()

    if not PAGE.exists():
        sys.exit("cement_plant_3d.html이 없습니다. 같은 폴더에서 python build.py를 먼저 실행하세요.")
    HISTORY_MB = max(50, a.history_mb)
    STORE = Store(Path(a.data))
    USERS = Users(STORE.dir)
    if a.mms_setup:
        return mms_setup()
    if a.mms_test:
        return mms_test(Path(a.mms_map))
    MMS_PATHS["map"] = Path(a.mms_map)
    if a.mms_api:
        return mms_api_cli(Path(a.mms_api))
    if a.mms_har:
        return mms_har_cli(Path(a.mms_har))
    if a.weather_setup:
        return wx_setup()
    SESS_FILE = STORE.dir / "sessions.json"
    sess_load()
    BACKUP_KEEP = max(1, a.backup_keep)
    BACKUP_DIR = None if a.no_backup else (Path(a.backup_dir) if a.backup_dir else STORE.dir / "backup")
    if BACKUP_DIR:
        threading.Thread(target=backup_loop, daemon=True).start()
    KEY = a.key
    try:
        ALLOW = [] if a.allow_any else (parse_allow(a.allow) if a.allow else parse_allow(",".join(PRIVATE_NETS))) + parse_allow(",".join(LOCAL_NETS))
    except ValueError as e:
        sys.exit(f"--allow 값이 올바르지 않습니다: {e}")
    if a.watch:
        folder = Path(a.watch)
        if not folder.is_dir():
            sys.exit(f"공유 폴더를 찾을 수 없습니다: {folder}")
        WATCH = str(folder)
        threading.Thread(target=watch_loop, args=(folder, max(10, a.interval)), daemon=True).start()

    sokbo_txt = "사용 안 함"
    if a.sokbo_watch:
        every = max(15, a.sokbo_interval)
        sf = find_sokbo_dir(a.sokbo_watch)
        threading.Thread(target=sokbo_watch_loop, args=(a.sokbo_watch, every), daemon=True).start()
        sokbo_txt = (f"{sf} · {every}초마다 최신 PDF" if sf else
                     f"아직 폴더를 찾지 못함 ({'구글 드라이브의 ‘' + SOKBO_DIR_NAME + '’' if a.sokbo_watch.lower() == 'auto' else a.sokbo_watch}) — {every}초마다 다시 찾습니다")

    yard_txt = "사용 안 함"
    if a.yard_watch:
        yf = find_yard_dir(a.yard_watch)
        threading.Thread(target=yard_watch_loop, args=(a.yard_watch, 60), daemon=True).start()
        yard_txt = f"{yf} · 60초마다" if yf else f"아직 폴더를 찾지 못함 (구글 드라이브의 ‘{YARD_DIR_NAME}’) — 60초마다 다시 찾습니다"
    mms_txt = "사용 안 함"
    if a.mms:
        every = max(10, a.mms_every)
        MMS["alarmMin"] = max(2, a.mms_alarm)
        threading.Thread(target=mms_loop, args=(Path(a.mms_map), every), daemon=True).start()
        mms_txt = (f"{every}초마다 · 끊김 알람 {MMS['alarmMin']}분 · 매칭표 {Path(a.mms_map).name}" + ("" if Path(a.mms_map).exists() else " (파일 없음!)")
                   + ("" if mms_cfg_path().exists() else "  ※ 아직 설정 안 됨: MMS설정.bat 먼저 실행"))

    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    global TEAM_URLS
    host = socket.gethostname()
    ips = lan_ips()
    TEAM_URLS = [f"http://{ip}:{a.port}" for ip in ips]
    print("=" * 56)
    print(" Blue365 시멘트 공정 3D · 팀 공유 서버")
    print(f"  이 PC에서   : http://localhost:{a.port}")
    if TEAM_URLS:
        print(f"  팀원 접속   : {TEAM_URLS[0]}   ← 이 주소를 팀원에게 알려 주세요")
        for u in TEAM_URLS[1:]:
            print(f"                {u}   (다른 네트워크 카드)")
    else:
        print("  팀원 접속   : IP 주소를 찾지 못했습니다. 명령 프롬프트에서 ipconfig 로 IPv4 주소를 확인해")
        print(f"                http://<IPv4 주소>:{a.port} 로 접속하세요.")
    if host.isascii() and host:
        print(f"  (이름 주소)  : http://{host}:{a.port}   ← 사내 DNS에 등록된 경우에만 동작")
    else:
        print(f"  ※ 컴퓨터 이름({host})에 한글이 있어 이름 주소는 쓸 수 없습니다. 위 IP 주소를 쓰세요.")
    pm = re.search(rb'name="b365-build" content="([^"]+)"', PAGE.read_bytes()[:4000]) if PAGE.exists() else None
    print(f"  화면 파일   : {PAGE.name} · 버전 {pm.group(1).decode() if pm else '알 수 없음 (예전 파일입니다. 최신 cement_plant_3d.html로 바꾸세요)'}")
    print(f"  데이터 저장 : {STORE.dir}")
    n_users = sum(1 for u in USERS.all() if u.get("status") == "active")
    n_pend = sum(1 for u in USERS.all() if u.get("status") == "pending")
    print(f"  로그인      : 사용 (승인된 사용자 {n_users}명, 승인 대기 {n_pend}건, 유지 중인 로그인 {len(SESS)}건)")
    print(f"  로그인 유지 : 뷰어·편집은 화면을 켜 둔 동안 계속 유지(무활동 {SESSION_HOURS}시간 뒤 종료), 관리자는 {SESSION_HOURS}시간")
    print("  업로드      : 편집 권한 + 업로드할 때 본인 비밀번호 확인" + (" + 서버 업로드 암호(--key)" if KEY else ""))
    if not USERS.has_admin():
        print(f"  ★ 관리자 계정이 없습니다. 이 PC의 브라우저에서 http://localhost:{a.port} 로 접속해 먼저 만드세요.")
    shown = [str(n) for n in ALLOW if str(n) not in LOCAL_NETS and n.version == 4]
    print(f"  접속 허용   : {'제한 없음 (주의: 외부 접속 가능)' if not ALLOW else ('사내망 사설 IP 전체' if not a.allow else ', '.join(shown))}")
    odd = [ip for ip in ips if ALLOW and not allowed(ip)]
    if odd:
        print(f"  ※ 이 PC 주소({', '.join(odd)})가 허용 대역 밖입니다. 회사가 공인 IP를 사내망에 쓰는 경우이니")
        print(f"     --allow {odd[0].rsplit('.', 1)[0]}.  처럼 사내 대역을 지정하세요.")
    print(f"  자동 백업   : {str(BACKUP_DIR) + f' (하루 1회, 최근 {BACKUP_KEEP}개 보관)' if BACKUP_DIR else '사용 안 함'}")
    if BACKUP_DIR and not a.backup_dir:
        print("                ※ 같은 디스크입니다. PC 고장에 대비하려면 --backup-dir 로 다른 디스크·공유 폴더를 지정하세요.")
    print(f"  공유 폴더   : {WATCH or '사용 안 함'}")
    print(f"  출하속보 폴더: {sokbo_txt}")
    print(f"  원료 야드 폴더: {yard_txt}")
    print(f"  날씨        : {'기상청 단기예보 (인증키 저장됨)' if wx_key() else 'Open-Meteo (시범용 · 날씨설정.bat 으로 기상청 키를 넣으면 기상청)'} · 30분마다 갱신")
    print(f"  MMS 연결    : {mms_txt}")
    print("  끝내려면 Ctrl+C")
    print("=" * 56, flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n서버를 종료합니다.")


if __name__ == "__main__":
    main()
