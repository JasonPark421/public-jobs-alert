"""
공공기관 채용공고 수집 · 정리 · 텔레그램 알림 스크립트

하는 일
 1. 공공데이터포털(잡알리오) API에서 '진행 중'인 채용공고 목록을 모두 가져온다.
 2. 조건(신입 또는 청년인턴)에 맞는 공고만 고른다.
 3. 새로 생긴 공고는 상세정보(지원자격, 전형절차, 첨부파일)를 추가로 가져온다.
 4. 결과를 docs/jobs.json 에 저장한다 → 웹 페이지가 이 파일을 읽어 보여준다.
 5. 새 공고가 있으면 텔레그램으로 알림을 보낸다.

필요한 값(환경변수 / GitHub Secrets)
 - DATA_GO_KR_KEY      : 공공데이터포털 일반 인증키 (필수)
 - TELEGRAM_BOT_TOKEN  : 텔레그램 봇 토큰 (없으면 알림만 건너뜀)
 - TELEGRAM_CHAT_ID    : 알림 받을 내 채팅 ID (없으면 알림만 건너뜀)
"""

import html
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

# ──────────────────────────────────────────────
# ★ 조건 설정 (원하면 여기만 고치면 됩니다)
# ──────────────────────────────────────────────
# 채용구분: R2010 신입, R2020 경력, R2030 신입+경력, R2040 외국인 전형
WANTED_RECRUIT_SE = {"R2010", "R2030"}          # 신입, 신입+경력(신입 지원 가능)
# 고용형태: R1050 청년인턴, R1060 청년인턴(체험형), R1070 청년인턴(채용형)
WANTED_HIRE_TYPES = {"R1050", "R1060", "R1070"}
# 근무지역 / 학력: 무관 → 거르지 않음
MAX_ALERTS_PER_RUN = 15   # 한 번에 보낼 개별 알림 최대 개수 (넘으면 요약 1건)
# ──────────────────────────────────────────────

API_BASE = "https://apis.data.go.kr/1051000/recruitment"
ALIO_VIEW = "https://job.alio.go.kr/recruitview.do?idx={sn}"
KST = timezone(timedelta(hours=9))

ROOT = Path(__file__).resolve().parent
JOBS_FILE = ROOT / "docs" / "jobs.json"
SEEN_FILE = ROOT / "data" / "seen.json"


def log(msg):
    print(f"[{datetime.now(KST):%H:%M:%S}] {msg}", flush=True)


def api_get(path, params, key, retries=3):
    """API 호출 (실패 시 몇 번 다시 시도)."""
    params = {**params, "serviceKey": key, "resultType": "json"}
    last_err = None
    for attempt in range(1, retries + 1):
        try:
            r = requests.get(f"{API_BASE}/{path}", params=params, timeout=30)
            r.raise_for_status()
            data = r.json()
            if str(data.get("resultCode")) != "200":
                raise RuntimeError(f"API 오류: {data.get('resultCode')} {data.get('resultMsg')}")
            return data
        except ValueError:
            # JSON이 아닌 응답 = 대부분 인증키 문제 (XML 오류 메시지)
            last_err = RuntimeError(f"API가 JSON이 아닌 응답을 돌려줌 (인증키 확인 필요): {r.text[:300]}")
        except Exception as e:  # noqa: BLE001
            last_err = e
        log(f"  호출 실패 {attempt}/{retries}: {last_err}")
        time.sleep(3 * attempt)
    raise last_err


def fetch_ongoing_list(key):
    """진행 중인 공고 전체 목록 (페이지를 넘기며 모두 수집)."""
    items, page, rows = [], 1, 100
    while True:
        data = api_get("list", {"ongoingYn": "Y", "numOfRows": rows, "pageNo": page}, key)
        batch = data.get("result") or []
        total = int(data.get("totalCount") or 0)
        items.extend(batch)
        log(f"  목록 {page}페이지: {len(batch)}건 (전체 {total}건)")
        if not batch or len(items) >= total or page >= 50:
            break
        page += 1
    return items


def fetch_detail(sn, key):
    data = api_get("detail", {"sn": sn}, key)
    return data.get("result") or {}


def split_codes(value):
    return {c.strip() for c in str(value or "").split(",") if c.strip()}


def is_wanted(item):
    if item.get("recrutSe") in WANTED_RECRUIT_SE:
        return True
    return bool(split_codes(item.get("hireTypeLst")) & WANTED_HIRE_TYPES)


def fmt_date(yyyymmdd):
    s = str(yyyymmdd or "")
    return f"{s[:4]}-{s[4:6]}-{s[6:8]}" if len(s) == 8 else s


def normalize(item, first_seen, detail=None):
    """API 원자료를 웹 페이지/알림에서 쓰기 좋은 형태로 정리."""
    sn = item.get("recrutPblntSn")
    job = {
        "sn": sn,
        "기관명": item.get("instNm") or "",
        "공고제목": (item.get("recrutPbancTtl") or "").strip(),
        "고용형태": item.get("hireTypeNmLst") or "",
        "채용구분": item.get("recrutSeNm") or "",
        "근무지역": ", ".join(s.strip() for s in (item.get("workRgnNmLst") or "").split(",") if s.strip()),
        "학력": item.get("acbgCondNmLst") or "",
        "직무분야": item.get("ncsCdNmLst") or "",
        "채용인원": item.get("recrutNope"),
        "대체인력": item.get("replmprYn") == "Y",
        "접수시작": fmt_date(item.get("pbancBgngYmd")),
        "접수마감": fmt_date(item.get("pbancEndYmd")),
        "청년인턴": bool(split_codes(item.get("hireTypeLst")) & WANTED_HIRE_TYPES),
        "신입": item.get("recrutSe") in WANTED_RECRUIT_SE,
        "잡알리오": ALIO_VIEW.format(sn=sn),
        "기관원문": item.get("srcUrl") or "",
        "처음발견": first_seen,
    }
    if detail:
        job["상세"] = {
            "지원자격": detail.get("aplyQlfcCn") or "",
            "전형절차": detail.get("scrnprcdrMthdExpln") or "",
            "우대사항": detail.get("prefCn") or "",
            "우대조건": detail.get("prefCondCn") or "",
            "첨부파일": [
                {"이름": f.get("atchFileNm"), "주소": f.get("url"), "유형": f.get("atchFileType")}
                for f in (detail.get("files") or [])
            ],
        }
    return job


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")


# ─────────────── 텔레그램 ───────────────
def tg_send(text):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat:
        return False
    try:
        r = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat, "text": text, "parse_mode": "HTML",
                  "disable_web_page_preview": True},
            timeout=20,
        )
        if not r.ok:
            log(f"  텔레그램 전송 실패: {r.text[:200]}")
        return r.ok
    except Exception as e:  # noqa: BLE001
        log(f"  텔레그램 전송 오류: {e}")
        return False


def dday(end):
    try:
        d = (datetime.strptime(end, "%Y-%m-%d").date() - datetime.now(KST).date()).days
        return "오늘 마감" if d == 0 else (f"D-{d}" if d > 0 else "마감")
    except ValueError:
        return ""


def job_message(job):
    e = html.escape
    tags = [t for t in [job["고용형태"], job["채용구분"]] if t]
    lines = [
        "🆕 <b>새 공고</b>",
        f"<b>{e(job['기관명'])}</b>",
        e(job["공고제목"]),
        "",
        f"📌 {e(' · '.join(tags))}",
        f"📍 {e(job['근무지역'] or '-')}   🎓 {e(job['학력'] or '-')}",
        f"🗓 {job['접수시작']} ~ {job['접수마감']} ({dday(job['접수마감'])})",
        f"🔗 <a href=\"{e(job['잡알리오'])}\">잡알리오에서 보기</a>",
    ]
    return "\n".join(lines)


def main():
    key = os.environ.get("DATA_GO_KR_KEY", "").strip()
    if not key:
        sys.exit("DATA_GO_KR_KEY(공공데이터포털 인증키)가 설정되지 않았습니다.")

    now = datetime.now(KST).strftime("%Y-%m-%d %H:%M")
    first_run = not SEEN_FILE.exists()
    seen = load_json(SEEN_FILE, {})                      # {sn: 처음 발견 시각}
    old_jobs = {str(j["sn"]): j for j in load_json(JOBS_FILE, {}).get("jobs", [])}

    log("진행 중인 공고 목록 가져오는 중…")
    items = fetch_ongoing_list(key)
    wanted = [it for it in items if is_wanted(it) and it.get("recrutPblntSn")]
    log(f"전체 {len(items)}건 중 조건(신입/청년인턴)에 맞는 공고 {len(wanted)}건")

    jobs, new_jobs = [], []
    for it in wanted:
        sn = str(it["recrutPblntSn"])
        is_new = sn not in seen
        first_seen = seen.get(sn, now)
        detail = None
        prev = old_jobs.get(sn)
        if prev and prev.get("상세"):
            detail_cached = prev["상세"]
        else:
            detail_cached = None
            try:
                detail = fetch_detail(sn, key)
            except Exception as e:  # noqa: BLE001
                log(f"  상세조회 실패(sn={sn}): {e}")
        job = normalize(it, first_seen, detail)
        if detail_cached:
            job["상세"] = detail_cached
        jobs.append(job)
        seen[sn] = first_seen
        if is_new:
            new_jobs.append(job)

    jobs.sort(key=lambda j: (j["접수마감"] or "9999", j["기관명"]))
    save_json(JOBS_FILE, {"updated": now, "count": len(jobs), "jobs": jobs})
    save_json(SEEN_FILE, seen)
    log(f"저장 완료: 진행 중 {len(jobs)}건, 새 공고 {len(new_jobs)}건")

    # ── 알림 ──
    if first_run:
        tg_send(f"✅ <b>공공기관 채용알림 시작!</b>\n현재 조건(신입·청년인턴)에 맞는 "
                f"진행 중 공고는 <b>{len(jobs)}건</b>이에요.\n"
                f"지금 있는 공고는 웹 페이지에서 확인하시고, 앞으로는 새 공고만 알려드릴게요.")
    elif new_jobs:
        for job in new_jobs[:MAX_ALERTS_PER_RUN]:
            tg_send(job_message(job))
            time.sleep(1)
        if len(new_jobs) > MAX_ALERTS_PER_RUN:
            rest = len(new_jobs) - MAX_ALERTS_PER_RUN
            tg_send(f"…외 새 공고 <b>{rest}건</b> 더 있어요. 웹 페이지에서 확인해 주세요.")


if __name__ == "__main__":
    main()
