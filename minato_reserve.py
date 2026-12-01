#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
import sys
import re
import json
import time
import calendar
import traceback
import urllib.parse
from datetime import datetime, timedelta, timezone, date
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from bs4 import BeautifulSoup
from dotenv import load_dotenv

try:
    import jpholiday
except ImportError:
    jpholiday = None

load_dotenv()


def clean_env(key: str, default: str = "") -> str:
    return os.getenv(key, default).strip().strip('"').strip("'").strip()


def extract_clean_url(raw_val: str) -> str:
    val = raw_val.strip().strip('"').strip("'").strip()
    m = re.search(r'https?://[^\s\]\)\>"\']+', val)
    return m.group(0).rstrip("/") if m else val.rstrip("/")


def parse_csv_env(key: str) -> list[str]:
    val = clean_env(key)
    return [x.strip().strip('"').strip("'").strip() for x in val.split(",") if x.strip().strip('"').strip("'").strip()]


BASE_URL = extract_clean_url(clean_env("MINATO_BASE_URL"))
parsed_base = urllib.parse.urlparse(BASE_URL)
ORIGIN_URL = f"{parsed_base.scheme}://{parsed_base.netloc}" if BASE_URL else ""

INDEX_URL = f"{BASE_URL}/index.jsp"
LOGIN_PAGE_URL = f"{BASE_URL}/rsvWTransUserLoginAction.do"
LOGIN_URL = f"{BASE_URL}/rsvWUserAttestationLoginAction.do"
LOGOUT_URL = f"{BASE_URL}/rsvWTransUserAttestationEndAction.do"

SEARCH_URL = f"{BASE_URL}/rsvWOpeInstSrchVacantAction.do"
DAILY_URL = f"{BASE_URL}/rsvWOpeUnreservedDailyAction.do"
AJAX_URL = f"{BASE_URL}/rsvWOpeUnreservedSearchAjaxAction.do"

USER_ID = clean_env("RSV_USER_ID") or clean_env("MINATO_USER_ID")
PASSWORD = clean_env("RSV_PASSWORD") or clean_env("MINATO_PASSWORD")

SLACK_WEBHOOK_URL = extract_clean_url(
    clean_env("SLACK_WEBHOOK_URL") or clean_env("TLSLACK_WEBHOOK_URL")
)

ALL_SCHOOLS = set(parse_csv_env("MINATO_ALL_SCHOOLS"))
EXCLUDE_SCHOOLS = set(parse_csv_env("MINATO_EXCLUDE_SCHOOLS"))
PRIORITY_ORDER = parse_csv_env("MINATO_PRIORITY_SCHOOLS")

START_OFFSET_DAYS = 3
TARGET_DAYS = "31"
TARGET_PURPOSE = "2010_2010040"

AREA_MAP = {
    "麻布": "1000_0",
    "赤坂": "2000_0",
    "高輪": "3000_0",
    "芝浦港南": "4000_0",
    "芝": "5000_0",
}

OUTPUT_DIR = Path("output")
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
JST = timezone(timedelta(hours=9))


def is_japanese_holiday(d: date) -> bool:
    if jpholiday is not None:
        return bool(jpholiday.is_holiday(d))
    return False


def parse_start_minutes(slot: dict) -> int | None:
    """開始時刻を 0:00 からの経過分数（例: 18:00 -> 1080）に変換"""
    s_jtime = str(slot.get("sJTime2", "")).strip()
    m = re.search(r"(\d{1,2}):(\d{2})", s_jtime)
    if m:
        h, mins = int(m.group(1)), int(m.group(2))
        if 0 <= h <= 23 and 0 <= mins <= 59:
            return h * 60 + mins

    s_time = str(slot.get("sTime", "")).strip()
    m = re.search(r"(\d{1,2}):(\d{2})", s_time)
    if m:
        h, mins = int(m.group(1)), int(m.group(2))
        if 0 <= h <= 23 and 0 <= mins <= 59:
            return h * 60 + mins

    digits = "".join(ch for ch in s_time if ch.isdigit())
    if len(digits) in (3, 4):
        hhmm = digits.zfill(4)
        h, mins = int(hhmm[:2]), int(hhmm[2:4])
        if 0 <= h <= 23 and 0 <= mins <= 59:
            return h * 60 + mins

    return None


def is_allowed_by_time_and_day(slot: dict) -> bool:
    """
    平日の条件: 18:00 以降の枠のみ
    ※土日祝は時間帯制限なし
    """
    use_ymd = str(slot.get("useYmd", "")).strip()
    if len(use_ymd) != 8 or not use_ymd.isdigit():
        return False
    d = date(int(use_ymd[:4]), int(use_ymd[4:6]), int(use_ymd[6:8]))
    wd = d.weekday()  # 月=0 .. 金=4, 土=5, 日=6
    if wd in (5, 6) or is_japanese_holiday(d):
        return True

    start_mins = parse_start_minutes(slot)
    return start_mins is not None and start_mins >= 18 * 60


def get_weekday_priority(ymd_str: str) -> int:
    if len(ymd_str) != 8 or not ymd_str.isdigit():
        return 99
    d = date(int(ymd_str[:4]), int(ymd_str[4:6]), int(ymd_str[6:8]))
    wd = d.weekday()
    if wd == 5:
        return 0
    if wd == 6:
        return 1
    if is_japanese_holiday(d):
        return 2
    return {2: 3, 4: 4, 3: 5, 1: 6, 0: 7}.get(wd, 99)


def get_search_windows() -> tuple[list[tuple[str, str]], str, str]:
    now_jst = datetime.now(JST)
    start_dt = now_jst.date() + timedelta(days=START_OFFSET_DAYS)

    if now_jst.month == 12:
        next_year, next_month = now_jst.year + 1, 1
    else:
        next_year, next_month = now_jst.year, now_jst.month + 1
    last_day = calendar.monthrange(next_year, next_month)[1]
    max_dt = datetime(next_year, next_month, last_day).date()

    start_ymd = start_dt.strftime("%Y%m%d")
    max_ymd = max_dt.strftime("%Y%m%d")
    if start_dt > max_dt:
        return [], start_ymd, max_ymd

    windows = []
    w1_start = start_dt
    w1_end = w1_start + timedelta(days=30)
    windows.append((w1_start.strftime("%Y-%m-%d"), TARGET_DAYS))
    if w1_end < max_dt:
        windows.append(((w1_end + timedelta(days=1)).strftime("%Y-%m-%d"), TARGET_DAYS))
    return windows, start_ymd, max_ymd


def log(msg: str):
    timestamp = datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S")
    formatted = f"[{timestamp}] {msg}"
    print(formatted)
    with open(OUTPUT_DIR / "execution.log", "a", encoding="utf-8") as f:
        f.write(formatted + "\n")


def send_slack(text: str):
    if not SLACK_WEBHOOK_URL:
        log("【警告】SLACK_WEBHOOK_URL が未設定のため通知をスキップします。")
        return
    try:
        res = requests.post(SLACK_WEBHOOK_URL, json={"text": text[:3900]}, timeout=10)
        if res.status_code == 200:
            log("=> ★ Slack通知を送信しました！")
        else:
            log(f"【エラー】Slack送信失敗 (HTTP {res.status_code}): {res.text}")
    except Exception as e:
        log(f"【エラー】Slack通信例外: {e}")


def summarize_html(html: str) -> str:
    if not html:
        return "(空レスポンス)"
    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    body_text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
    return f"title='{title}' / text='{body_text[:120]}'"


def is_target_school(name: str) -> bool:
    clean_name = name.strip()
    if not clean_name:
        return False
    for ex in EXCLUDE_SCHOOLS:
        if clean_name == ex or ex in clean_name:
            return False
    for school in ALL_SCHOOLS:
        if clean_name == school or school in clean_name:
            return True
    return False


def get_school_priority(slot: dict) -> tuple:
    mansion = slot.get("bcdNm", "").strip()
    priority_score = 999
    for idx, p_name in enumerate(PRIORITY_ORDER):
        if mansion == p_name:
            priority_score = idx
            break
    if priority_score == 999:
        for idx, p_name in sorted(enumerate(PRIORITY_ORDER), key=lambda x: -len(x[1])):
            if p_name in mansion:
                priority_score = idx
                break
    use_date = str(slot.get("useYmd", "99999999"))
    return (priority_score, get_weekday_priority(use_date), use_date, str(slot.get("sTime", "9999")))


def extract_form_data(html: str) -> dict | None:
    m = re.search(r'var formData = (\{.*?\});', html, re.S)
    if not m:
        return None
    return json.loads(m.group(1))


def fetch_all_slots_paged(session: requests.Session, form_data: dict, limit_max: int = 100) -> list[dict]:
    results = []
    seen_keys = set()
    offset = 0
    headers = {
        "X-Requested-With": "XMLHttpRequest",
        "Referer": DAILY_URL,
        "Origin": ORIGIN_URL,
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
    }
    while True:
        form_data["offset"] = offset
        encoded = urllib.parse.urlencode(form_data, doseq=True)
        r_ajax = session.post(AJAX_URL, data=encoded, headers=headers, timeout=10)
        r_ajax.encoding = "cp932"
        try:
            data = r_ajax.json()
        except Exception:
            break
        rows = data.get("results", [])
        if not rows:
            break
        for item in rows:
            unique_key = (
                str(item.get("useYmd", "")),
                str(item.get("bcd", "")),
                str(item.get("icd", "")),
                str(item.get("sTime", "")),
            )
            if unique_key not in seen_keys:
                seen_keys.add(unique_key)
                results.append(item)
        next_offset = data.get("next")
        if not next_offset or int(next_offset) <= offset or int(next_offset) >= limit_max:
            break
        offset = int(next_offset)
    return results


def search_district_slots(session: requests.Session, area_bcd: str, daystart: str, days: str) -> list[dict]:
    search_payload = [
        ("date", "5"),
        ("daystart", daystart),
        ("days", days),
        ("dayofweekClearFlg", "1"),
        ("timezoneClearFlg", "0"),
        ("selectAreaBcd", area_bcd),
        ("selectIcd", ""),
        ("selectPpsClPpscd", TARGET_PURPOSE),
        ("displayNo", "pawab2000"),
        ("displayNoFrm", "pawab2000"),
        ("timezone", "9"),
    ]
    session.post(SEARCH_URL, data=search_payload, timeout=10)
    r_daily = session.post(DAILY_URL, data={"displayNo": "prwrc2000"}, timeout=10)
    r_daily.encoding = "cp932"
    form_data = extract_form_data(r_daily.text)
    if not form_data:
        return []
    return fetch_all_slots_paged(session, form_data)


def scan_all_districts(session: requests.Session, windows: list[tuple[str, str]], start_ymd: str, max_ymd: str) -> list[dict]:
    detected_slots = []
    seen_slot_keys = set()
    for area_name, area_bcd in AREA_MAP.items():
        t0 = time.time()
        total_scanned = 0
        area_target_slots = []
        for daystart, days in windows:
            all_slots = search_district_slots(session, area_bcd, daystart, days)
            total_scanned += len(all_slots)
            for slot in all_slots:
                use_ymd = str(slot.get("useYmd", ""))
                if not use_ymd or use_ymd < start_ymd or use_ymd > max_ymd:
                    continue
                if not is_target_school(slot.get("bcdNm", "")):
                    continue
                if not is_allowed_by_time_and_day(slot):
                    continue
                slot_key = (use_ymd, str(slot.get("bcd", "")), str(slot.get("icd", "")), str(slot.get("sTime", "")))
                if slot_key in seen_slot_keys:
                    continue
                seen_slot_keys.add(slot_key)
                area_target_slots.append(slot)
        elapsed = (time.time() - t0) * 1000
        if area_target_slots:
            log(f"[{area_name}地区] ★ 対象枠を {len(area_target_slots)} 件検出！ ({elapsed:.1f}ms)")
        else:
            log(f"[{area_name}地区] 対象枠なし (全{total_scanned}件走査 / {elapsed:.1f}ms)")
        detected_slots.extend(area_target_slots)
    detected_slots.sort(key=get_school_priority)
    return detected_slots


def login_requests(session: requests.Session) -> tuple[bool, str]:
    log("▶ [requests] 認証ログインを実行します...")
    if not USER_ID or not PASSWORD:
        msg = "ログイン失敗（IDまたはパスワードが空）"
        log(f"=> {msg}")
        return False, msg

    try:
        r = session.post(LOGIN_PAGE_URL, data={"displayNo": "pawab2000"}, timeout=10)
        r.encoding = "cp932"
        soup = BeautifulSoup(r.text, "html.parser")
        jkey_tag = soup.find("input", {"name": "loginJKey"})
        login_jkey = jkey_tag.get("value", "") if jkey_tag else ""

        payload = [
            ("userId", USER_ID),
            ("password", PASSWORD),
            ("fcflg", ""),
            ("displayNo", "pawab2100"),
            ("loginJKey", login_jkey),
        ]
        for ch in PASSWORD:
            payload.append(("loginCharPass", ch))

        r_auth = session.post(LOGIN_URL, data=payload, timeout=10)
        r_auth.encoding = "cp932"

        if "ログアウト" in r_auth.text:
            msg = "ログイン成功"
            log(f"=> ★ {msg}")
            return True, msg

        info = summarize_html(r_auth.text)
        msg = f"ログイン失敗（{info}）"
        log(f"=> {msg}")
        return False, msg
    except Exception as e:
        msg = f"ログイン失敗（通信例外: {e}）"
        log(f"=> {msg}")
        return False, msg


def logout_requests(session: requests.Session):
    try:
        session.post(LOGOUT_URL, data={"displayNo": "pawab2000"}, timeout=5)
        log("=> ログアウト完了（セッション破棄）")
    except Exception:
        pass


def main():
    if not BASE_URL or not ALL_SCHOOLS:
        log("【エラー】必須環境変数（MINATO_BASE_URL / MINATO_ALL_SCHOOLS）が未設定です。")
        sys.exit(1)

    windows, start_ymd, max_ymd = get_search_windows()
    start_disp = f"{start_ymd[:4]}-{start_ymd[4:6]}-{start_ymd[6:8]}"
    max_disp = f"{max_ymd[:4]}-{max_ymd[4:6]}-{max_ymd[6:8]}"

    log("=== 港区学校施設 巡回＆通知ボット 起動 ===")
    log(f"対象期間: {start_disp} 〜 {max_disp} ({len(windows)}区間) / 平日: 18:00以降 / 対象校: {len(ALL_SCHOOLS)}校 / 除外: {len(EXCLUDE_SCHOOLS)}校")

    if not windows:
        return

    session = requests.Session()
    adapter = HTTPAdapter(pool_connections=10, pool_maxsize=10, max_retries=1)
    session.mount("https://", adapter)
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Referer": INDEX_URL,
        "Origin": ORIGIN_URL,
    })

    logged_in = False
    try:
        session.get(INDEX_URL, timeout=8)
        slots = scan_all_districts(session, windows, start_ymd, max_ymd)

        if not slots:
            log("=> 全地区で対象枠はありませんでした。")
            return

        logged_in, login_result_text = login_requests(session)

        lines = []
        for rank, s in enumerate(slots, 1):
            use_d = str(s.get("useYmd", ""))
            d_str = f"{use_d[:4]}-{use_d[4:6]}-{use_d[6:8]}"
            t_str = f"{s.get('sJTime2', '')}〜{s.get('eJTime2', '')}"
            fac = s.get("bcdNm", "")
            rm = s.get("icdNm", "")
            line = f"[{rank}位] {d_str} {t_str} | {fac} ({rm})"
            log(f"  {line}")
            lines.append(f"• {line}")

        slack_text = (
            f"🏸 *【港区 空き枠検知（全 {len(slots)} 件）】*\n"
            f"• *ログイン結果*: {login_result_text}\n\n"
            + "\n".join(lines)
        )
        send_slack(slack_text)

    except Exception as e:
        tb_short = "".join(traceback.format_exc().splitlines()[-4:])
        log(f"【致命的エラー】予期せぬ例外が発生しました: {e}")
        send_slack(
            f"🚨 *【港区 予期せぬエラー発生】*\n"
            f"• *時刻*: {datetime.now(JST).strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"• *例外*: `{type(e).__name__}: {e}`\n"
            f"• *トレース*: ```{tb_short}```"
        )
        raise
    finally:
        if logged_in:
            logout_requests(session)
        log("=== 巡回処理 終了 ===")


if __name__ == "__main__":
    main()
