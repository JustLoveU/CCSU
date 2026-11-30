#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
import sys
import re
import json
import time
import calendar
import argparse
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


# ==================== 環境変数・設定読込 ====================
def clean_env(key: str, default: str = "") -> str:
    """環境変数の前後空白および誤って含まれた引用符を除去"""
    return os.getenv(key, default).strip().strip('"').strip("'").strip()


def extract_clean_url(raw_val: str) -> str:
    """Markdownリンクや引用符が混入していても純粋な https://... のみを抽出"""
    val = raw_val.strip().strip('"').strip("'").strip()
    m = re.search(r'https?://[^\s\]\)\>"\']+', val)
    if m:
        return m.group(0).rstrip("/")
    return val.rstrip("/")


def normalize_base_url(key: str) -> str:
    url = extract_clean_url(clean_env(key))
    if url and not url.startswith(("http://", "https://")):
        url = "https://" + url
    return url


def parse_csv_env(key: str) -> list[str]:
    val = clean_env(key)
    return [x.strip().strip('"').strip("'").strip() for x in val.split(",") if x.strip().strip('"').strip("'").strip()]


BASE_URL = normalize_base_url("SHINAGAWA_BASE_URL")
parsed_base = urllib.parse.urlparse(BASE_URL)
ORIGIN_URL = f"{parsed_base.scheme}://{parsed_base.netloc}" if BASE_URL else ""

INDEX_URL = f"{BASE_URL}/index.jsp"
LOGIN_PAGE_URL = f"{BASE_URL}/rsvWTransUserLoginAction.do"
LOGIN_URL = f"{BASE_URL}/rsvWUserAttestationLoginAction.do"
LOGOUT_URL = f"{BASE_URL}/rsvWTransUserAttestationEndAction.do"

SEARCH_URL = f"{BASE_URL}/rsvWOpeInstSrchVacantAction.do"
DAILY_URL = f"{BASE_URL}/rsvWOpeUnreservedDailyAction.do"
AJAX_URL = f"{BASE_URL}/rsvWOpeUnreservedSearchAjaxAction.do"

RESERVE_APPLY_URL = f"{BASE_URL}/rsvWOpeReservedApplyAction.do"
RESERVE_AGREEMENT_URL = f"{BASE_URL}/rsvWInstUseruleRsvApplyAction.do"
RESERVE_CONFIRM_URL = f"{BASE_URL}/rsvWInstRsvApplyAction.do"

USER_ID = clean_env("SHINAGAWA_USER_ID")
PASSWORD = clean_env("SHINAGAWA_PASSWORD")

# Slack Incoming Webhook 設定
SLACK_WEBHOOK_URL = extract_clean_url(clean_env("SLACK_WEBHOOK_URL"))

# 学校リスト（Secrets / 環境変数から読込）
TIER1_SCHOOLS = parse_csv_env("SHINAGAWA_TIER1_SCHOOLS")           # 第一梯隊（最優先グループ）
TIER2_SCHOOLS = parse_csv_env("SHINAGAWA_TIER2_SCHOOLS")           # 第二梯隊（指定順位通り）
EXCLUDE_SCHOOLS = set(parse_csv_env("SHINAGAWA_EXCLUDE_SCHOOLS"))  # 絶対除外校

TARGET_DAYS = "31"
TARGET_PURPOSE = "31000000_31010600"   # バドミントン
APPLY_NUM = "10"

# 第一梯隊・第二梯隊の全校が属する2地区
ALL_AREA_MAP = {
    "大崎": "1300_0",
    "荏原": "1100_0"
}

AUTO_BOOK = True

OUTPUT_DIR = Path("output")
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

JST = timezone(timedelta(hours=9))


def is_maintenance_time() -> bool:
    """JST 00:00 〜 04:59 のシステムメンテナンス時間帯か判定"""
    return 0 <= datetime.now(JST).hour < 5


def is_japanese_holiday(d: date) -> bool:
    """祝日判定（jpholiday 利用可能時はそちらを使用）"""
    if jpholiday is not None:
        return bool(jpholiday.is_holiday(d))
    return False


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

    s_time = str(slot.get("sTime", "")).strip()
    digits = "".join(ch for ch in s_time if ch.isdigit())
    if len(digits) >= 3:
        hhmm = int(digits[:4].ljust(4, "0"))
        if hhmm >= 1800:
            return True

    s_jtime = str(slot.get("sJTime2", "")).strip()
    if ":" in s_jtime:
        hour_part = s_jtime.split(":", 1)[0].strip()
        if hour_part.isdigit() and int(hour_part) >= 18:
            return True

    return False


def get_weekday_priority(ymd_str: str) -> int:
    """
    曜日優先順位:
      土(0) -> 日(1) -> 祝(2) -> 水(3) -> 金(4) -> 木(5) -> 火(6) -> 月(7)
    """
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
    weekday_rank = {
        2: 3,  # 水
        4: 4,  # 金
        3: 5,  # 木
        1: 6,  # 火
        0: 7,  # 月
    }
    return weekday_rank.get(wd, 99)


def get_search_windows() -> tuple[list[tuple[str, str]], str, str, bool]:
    now_jst = datetime.now(JST)
    start_dt = now_jst.date()

    is_next_month_open = (now_jst.day > 20) or (now_jst.day == 20 and now_jst.hour >= 10)

    if is_next_month_open:
        if now_jst.month == 12:
            target_year, target_month = now_jst.year + 1, 1
        else:
            target_year, target_month = now_jst.year, now_jst.month + 1
    else:
        target_year, target_month = now_jst.year, now_jst.month

    last_day = calendar.monthrange(target_year, target_month)[1]
    max_dt = datetime(target_year, target_month, last_day).date()

    start_ymd = start_dt.strftime("%Y%m%d")
    max_ymd = max_dt.strftime("%Y%m%d")

    windows = []
    w1_start = start_dt
    w1_end = w1_start + timedelta(days=30)
    windows.append((w1_start.strftime("%Y-%m-%d"), TARGET_DAYS))

    if w1_end < max_dt:
        w2_start = w1_end + timedelta(days=1)
        windows.append((w2_start.strftime("%Y-%m-%d"), TARGET_DAYS))

    return windows, start_ymd, max_ymd, is_next_month_open


def log(msg: str):
    timestamp = datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S")
    formatted = f"[{timestamp}] {msg}"
    print(formatted)
    with open(OUTPUT_DIR / "execution.log", "a", encoding="utf-8") as f:
        f.write(formatted + "\n")


def send_slack(text: str):
    """Slack Incoming Webhook 経由で通知を送信"""
    if not SLACK_WEBHOOK_URL:
        log("【警告】SLACK_WEBHOOK_URL が未設定のため通知をスキップします。")
        return

    try:
        res = requests.post(SLACK_WEBHOOK_URL, json={"text": text[:3900]}, timeout=8)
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


def get_school_rank(mansion: str) -> int | None:
    clean_name = mansion.strip()
    if not clean_name:
        return None

    for ex in EXCLUDE_SCHOOLS:
        if clean_name == ex or ex in clean_name:
            return None

    candidates = [(0, s) for s in TIER1_SCHOOLS] + [(idx + 1, s) for idx, s in enumerate(TIER2_SCHOOLS)]

    for rank, s in candidates:
        if clean_name == s:
            return rank

    for rank, s in sorted(candidates, key=lambda x: -len(x[1])):
        if s in clean_name:
            return rank

    return None


def get_slot_priority(slot: dict) -> tuple:
    rank = slot.get("_priority_rank", 999)
    use_date = str(slot.get("useYmd", "99999999"))
    wd_prio = get_weekday_priority(use_date)
    start_time = str(slot.get("sTime", "9999"))
    return (rank, wd_prio, use_date, start_time)


def sort_time_options_by_duration(options: list[tuple[str, str]]) -> list[tuple[str, str, int]]:
    parsed = []
    for val, text in options:
        times = re.findall(r'(\d{1,2}):(\d{2})', text)
        if len(times) >= 2:
            sh, sm = int(times[0][0]), int(times[0][1])
            eh, em = int(times[1][0]), int(times[1][1])
            duration = (eh * 60 + em) - (sh * 60 + sm)
            parsed.append((val, text, duration, sh * 60 + sm))
        else:
            parsed.append((val, text, 0, 9999))

    parsed.sort(key=lambda x: (-x[2], x[3]))
    return [(item[0], item[1], item[2]) for item in parsed]


def extract_form_data(html: str) -> dict:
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

        r_ajax = session.post(AJAX_URL, data=encoded, headers=headers, timeout=8)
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
                str(item.get("sTime", ""))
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
        ("date", "4"),
        ("daystart", daystart),
        ("days", days),
        ("dayofweekClearFlg", "1"),
        ("timezoneClearFlg", "0"),
        ("selectAreaBcd", area_bcd),
        ("selectIcd", ""),
        ("selectPpsClPpscd", TARGET_PURPOSE),
        ("displayNo", "pawab2000"),
        ("displayNoFrm", "pawab2000"),
    ]

    session.post(SEARCH_URL, data=search_payload, timeout=8)

    r_daily = session.post(DAILY_URL, data={"displayNo": "prwrc2000"}, timeout=8)
    r_daily.encoding = "cp932"

    form_data = extract_form_data(r_daily.text)
    if not form_data:
        return []

    return fetch_all_slots_paged(session, form_data)


def scan_specified_districts(
    session: requests.Session,
    target_areas: dict,
    windows: list[tuple[str, str]],
    start_ymd: str,
    max_ymd: str,
    print_log: bool = True
) -> list[dict]:
    detected_slots = []
    seen_slot_keys = set()

    for area_name, area_bcd in target_areas.items():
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

                mansion = slot.get("bcdNm", "")
                rank = get_school_rank(mansion)
                if rank is None:
                    continue

                if not is_allowed_by_time_and_day(slot):
                    continue

                slot_key = (use_ymd, str(slot.get("bcd", "")), str(slot.get("icd", "")), str(slot.get("sTime", "")))
                if slot_key in seen_slot_keys:
                    continue
                seen_slot_keys.add(slot_key)

                slot["_area_name"] = area_name
                slot["_area_bcd"] = area_bcd
                slot["_search_daystart"] = daystart
                slot["_priority_rank"] = rank
                area_target_slots.append(slot)

        elapsed = (time.time() - t0) * 1000

        if print_log:
            if area_target_slots:
                log(f"[{area_name}地区] ★ 対象校の空き枠を {len(area_target_slots)} 件検出！ ({elapsed:.1f}ms)")
            else:
                log(f"[{area_name}地区] 対象校の空きなし (全{total_scanned}件走査 / {elapsed:.1f}ms)")

        detected_slots.extend(area_target_slots)

    detected_slots.sort(key=get_slot_priority)
    return detected_slots


def login(session: requests.Session) -> tuple[bool, str]:
    log("▶ 品川区システムへ認証ログインを実行します...")

    if not USER_ID or not PASSWORD:
        msg = "ログイン失敗（IDまたはパスワードが未設定）"
        log(f"=> {msg}")
        return False, msg

    try:
        r = session.post(LOGIN_PAGE_URL, data={"displayNo": "pawab2000"}, timeout=8)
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

        r_auth = session.post(LOGIN_URL, data=payload, timeout=8)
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


def logout(session: requests.Session):
    try:
        session.post(LOGOUT_URL, data={"displayNo": "pawab2000"}, timeout=5)
        log("=> ログアウト完了（セッション破棄）")
    except Exception:
        pass


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument
