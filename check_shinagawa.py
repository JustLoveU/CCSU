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
    return True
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


def login(session: requests.Session) -> bool:
    log("▶ 品川区システムへ認証ログインを実行します...")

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
            log("=> ★ ログイン成功！")
            return True
        else:
            log("=> 【ログイン失敗】認証できませんでした。")
            send_slack(
                f"🚨 *【品川区 認証ログイン失敗】*\n"
                f"• *時刻*: {datetime.now(JST).strftime('%Y-%m-%d %H:%M:%S')}\n"
                f"• *理由*: ID/パスワード不一致または認証拒否の可能性があります。"
            )
            return False
    except Exception as e:
        log(f"=> 【ログイン通信エラー】: {e}")
        send_slack(
            f"🚨 *【品川区 認証通信エラー】*\n"
            f"• *時刻*: {datetime.now(JST).strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"• *詳細*: `{e}`"
        )
        return False


def logout(session: requests.Session):
    try:
        session.post(LOGOUT_URL, data={"displayNo": "pawab2000"}, timeout=5)
        log("=> ログアウト完了（セッション破棄）")
    except Exception:
        pass


def get_confirm_page(session: requests.Session, candidate_raw: dict, area_bcd: str) -> str:
    slot_daystart = candidate_raw.get("_search_daystart") or datetime.now(JST).strftime("%Y-%m-%d")

    search_payload = [
        ("date", "4"),
        ("daystart", slot_daystart),
        ("days", TARGET_DAYS),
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

    soup_daily = BeautifulSoup(r_daily.text, "html.parser")
    apply_payload = {tag.get("name"): tag.get("value", "") for tag in soup_daily.find_all("input") if tag.get("name")}

    apply_payload.update({
        "date": "4",
        "daystart": slot_daystart,
        "days": TARGET_DAYS,
        "dayofweekClearFlg": "1",
        "timezoneClearFlg": "0",
        "selectAreaBcd": area_bcd,
        "selectIcd": "",
        "selectPpsClPpscd": TARGET_PURPOSE,
        "selectUseYmd": str(candidate_raw.get("useYmd", "")),
        "selectBldCd": str(candidate_raw.get("bcd", "")),
        "selectInstCd": str(candidate_raw.get("icd", "")),
        "selectPpsCd": str(candidate_raw.get("ppsCd", "")),
        "selectPpsClsCd": str(candidate_raw.get("ppsClsCd", "")),
        "selectStimeZoneNo": str(candidate_raw.get("tZoneNo", "")),
        "selectEtimeZoneNo": str(candidate_raw.get("tZoneNo", "")),
        "selectStime": str(candidate_raw.get("sTime", "")),
        "selectEtime": str(candidate_raw.get("eTime", "")),
        "selectApplyNum": APPLY_NUM,
        "availableTZoneNo": str(candidate_raw.get("tZoneNo", "")),
        "availableSTime": str(candidate_raw.get("sTime", "")),
        "availableETime": str(candidate_raw.get("eTime", "")),
        "displayNo": "prwrf1000",
        "displayNoFrm": "prwrc1000"
    })

    headers = {
        "Referer": DAILY_URL,
        "Origin": ORIGIN_URL,
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": "Mozilla/5.0"
    }

    r_apply = session.post(RESERVE_APPLY_URL, data=apply_payload, headers=headers, timeout=10)
    r_apply.encoding = "cp932"
    current_html = r_apply.text

    if "利用規約" in current_html:
        soup_agree = BeautifulSoup(current_html, "html.parser")
        agree_payload = {tag.get("name"): tag.get("value", "") for tag in soup_agree.find_all("input") if tag.get("name")}
        agree_payload["ruleFg"] = "1"

        r_agree = session.post(RESERVE_AGREEMENT_URL, data=agree_payload, headers=headers, timeout=10)
        r_agree.encoding = "cp932"
        current_html = r_agree.text

    return current_html


def build_final_payload(soup_confirm: BeautifulSoup, target_time_val: str, target_time_text: str) -> dict:
    form = soup_confirm.find("form")
    final_payload = {}
    if not form:
        return final_payload

    for tag in form.find_all("input"):
        name = tag.get("name")
        if not name:
            continue
        itype = tag.get("type", "text").lower()
        if itype in ["checkbox", "radio"]:
            if tag.has_attr("checked"):
                final_payload[name] = tag.get("value", "")
        elif itype not in ["button", "submit", "reset", "image"]:
            final_payload[name] = tag.get("value", "")

    for sel in form.find_all("select"):
        name = sel.get("name")
        if not name:
            continue
        options = sel.find_all("option")
        if not options:
            continue

        name_lower = name.lower()
        has_badminton = any("バド" in opt.get_text() for opt in options)
        if has_badminton or any(k in name_lower for k in ["pps", "purpose"]):
            bad_opt = next((opt for opt in options if "バド" in opt.get_text() or TARGET_PURPOSE in opt.get("value", "")), None)
            final_payload[name] = bad_opt.get("value", "") if bad_opt else TARGET_PURPOSE
            continue

        has_time = any(re.search(r'\d{1,2}[:時]\d{2}', opt.get_text()) for opt in options)
        if has_time or any(k in name_lower for k in ["stime", "etime", "tzone", "timezone"]):
            matched_opt = next((opt for opt in options if opt.get("value") == target_time_val or target_time_text in opt.get_text()), None)
            final_payload[name] = matched_opt.get("value", "") if matched_opt else target_time_val
            continue

        sel_opt = sel.find("option", selected=True) or options[0]
        final_payload[name] = sel_opt.get("value", "")

    final_payload.update({
        "applyNum": APPLY_NUM,
        "ninzu": APPLY_NUM,
        "purpose": TARGET_PURPOSE,
        "displayNo": "prwea1000",
        "selectRsvDetailNo": "0",
    })
    if target_time_val:
        final_payload["stimeZoneNo"] = str(target_time_val)
        final_payload["etimeZoneNo"] = str(target_time_val)

    return final_payload


def execute_single_booking(session: requests.Session, candidate_raw: dict, area_bcd: str) -> bool:
    mansion = candidate_raw.get("bcdNm", "")
    facility = candidate_raw.get("icdNm", "")
    use_date = str(candidate_raw.get("useYmd", ""))
    date_str = f"{use_date[:4]}-{use_date[4:6]}-{use_date[6:8]}"
    time_str = f"{candidate_raw.get('sJTime2', '')}〜{candidate_raw.get('eJTime2', '')}"
    tier_label = "第一梯隊" if candidate_raw.get("_priority_rank") == 0 else f"第二梯隊({candidate_raw.get('_priority_rank')}位)"
    slot_info = f"{date_str} {time_str} | {mansion} ({facility}) [{tier_label}]"

    log(f"★ 予約手続きを開始: {slot_info}")

    if not AUTO_BOOK:
        log("【安全確認モード】AUTO_BOOK=False のため予約確定POSTはスキップします。")
        return False

    confirm_html = get_confirm_page(session, candidate_raw, area_bcd)
    if "確認" not in confirm_html and "予約" not in confirm_html:
        log(f"【エラー】『{mansion}』の予約確認画面へ進めませんでした。")
        send_slack(
            f"⚠️ *【品川区 予約画面遷移エラー】*\n"
            f"• *対象*: {slot_info}\n"
            f"• *理由*: 予約確認画面へ進めませんでした。"
        )
        return False

    soup_confirm = BeautifulSoup(confirm_html, "html.parser")

    raw_time_options = []
    for sel in soup_confirm.find_all("select"):
        opts = sel.find_all("option")
        valid_opts = [
            (opt.get("value", ""), opt.get_text(strip=True))
            for opt in opts
            if opt.get("value") and opt.get("value") != "0" and "選択" not in opt.get_text()
        ]
        if any(re.search(r'\d{1,2}[:時]\d{2}', t) for v, t in valid_opts):
            raw_time_options = valid_opts
            break

    if raw_time_options:
        sorted_opts = sort_time_options_by_duration(raw_time_options)
        target_val, target_text, duration_min = sorted_opts[0]
        log(f"▶ プルダウン選択肢（全{len(sorted_opts)}個）から【最長時間枠】を選択:")
        log(f"   ★ 選択枠: 『{target_text}』 (利用時間: {duration_min/60:.1f}時間)")
    else:
        target_val = str(candidate_raw.get("tZoneNo", ""))
        target_text = time_str

    final_payload = build_final_payload(soup_confirm, target_val, target_text)

    headers = {
        "Referer": DAILY_URL,
        "Origin": ORIGIN_URL,
        "Content-Type": "application/x-www-form-urlencoded",
        "User-Agent": "Mozilla/5.0"
    }

    r_final = session.post(RESERVE_CONFIRM_URL, data=final_payload, headers=headers, timeout=10)
    r_final.encoding = "cp932"
    final_html = r_final.text

    if "完了" in final_html or "受付番号" in final_html or "予約番号" in final_html:
        rsv_no_match = re.search(r'(?:予約番号|受付番号)[：:\s]*([A-Za-z0-9\-]+)', final_html)
        rsv_no = rsv_no_match.group(1) if rsv_no_match else "画面参照"

        log(f"★★★ 【予約完了】 {mansion} / 枠: {target_text} / 予約番号: {rsv_no} ★★★")

        slack_msg = (
            f"🎉 *【品川区 予約完了】*\n"
            f"• *施設*: {mansion} ({facility}) [{tier_label}]\n"
            f"• *日時*: {date_str} {target_text}\n"
            f"• *人数*: {APPLY_NUM}人 (バドミントン)\n"
            f"• *予約番号*: `{rsv_no}`\n"
            f"• *確定時刻*: {datetime.now(JST).strftime('%H:%M:%S')}"
        )
        send_slack(slack_msg)
        return True
    else:
        log(f"【警告】『{mansion}』の完了画面キーワードが確認できませんでした。")
        send_slack(
            f"⚠️ *【品川区 予約確定未確認】*\n"
            f"• *対象*: {date_str} {target_text} | {mansion} ({facility}) [{tier_label}]\n"
            f"• *理由*: 完了画面キーワードが確認できませんでした。"
        )
        return False


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument("--area", default="", help="巡回地区（大崎 または 荏原）。未指定時は両地区を巡回")
    return parser.parse_known_args()[0]


def main():
    if not BASE_URL or (not TIER1_SCHOOLS and not TIER2_SCHOOLS):
        log("【エラー】必須環境変数（SHINAGAWA_BASE_URL / 対象校リスト）が未設定です。")
        send_slack("🚨 *【品川区 設定エラー】*\n必須環境変数（`SHINAGAWA_BASE_URL` または対象校リスト）が未設定です。")
        sys.exit(1)

    args = parse_args()

    if args.area and args.area in ALL_AREA_MAP:
        target_areas = {args.area: ALL_AREA_MAP[args.area]}
    else:
        target_areas = ALL_AREA_MAP

    windows, start_ymd, max_ymd, is_next_month_open = get_search_windows()
    start_disp = f"{start_ymd[:4]}-{start_ymd[4:6]}-{start_ymd[6:8]}"
    max_disp = f"{max_ymd[:4]}-{max_ymd[4:6]}-{max_ymd[6:8]}"
    mode_label = "翌月末まで公開中 (20日10:00以降)" if is_next_month_open else "当月末まで (20日10:00前)"

    log("=== 品川区学校施設 高速巡回ボット 起動（全曜日対応・土日祝水金木火月優先） ===")
    log(f"対象期間: {start_disp} 〜 {max_disp} 【{mode_label} / {len(windows)}区間】 / 平日: 18:00以降")
    log(f"巡回地区: {', '.join(target_areas.keys())} / 第一梯隊: {len(TIER1_SCHOOLS)}校 / 第二梯隊: {len(TIER2_SCHOOLS)}校 / 除外: {len(EXCLUDE_SCHOOLS)}校")

    if not USER_ID or not PASSWORD:
        log("【エラー】認証情報（SHINAGAWA_USER_ID / SHINAGAWA_PASSWORD）が未設定です。")
        send_slack("🚨 *【品川区 認証設定エラー】*\nログイン用認証情報（`SHINAGAWA_USER_ID` / `SHINAGAWA_PASSWORD`）が未設定のため予約を実行できません。")
        return

    session = requests.Session()
    adapter = HTTPAdapter(pool_connections=10, pool_maxsize=10, max_retries=0)
    session.mount("https://", adapter)
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Referer": INDEX_URL,
        "Origin": ORIGIN_URL,
    })

    logged_in = False

    try:
        session.get(INDEX_URL, timeout=8)

        initial_slots = scan_specified_districts(session, target_areas, windows, start_ymd, max_ymd, print_log=True)

        if not initial_slots:
            log("=> 対象期間内の空き枠はありませんでした。ログインせずに終了します。")
            return

        candidate_lines = []
        log("=" * 60)
        log(f"【検知候補リスト（優先順位順: 全 {len(initial_slots)} 件）】")
        for rank, s in enumerate(initial_slots, 1):
            use_d = str(s.get('useYmd', ''))
            d_str = f"{use_d[:4]}-{use_d[4:6]}-{use_d[6:8]}"
            t_str = f"{s.get('sJTime2', '')}〜{s.get('eJTime2', '')}"
            fac = s.get('bcdNm', '')
            rm = s.get('icdNm', '')
            tier_tag = "第一梯隊" if s.get("_priority_rank") == 0 else f"第二梯隊({s.get('_priority_rank')}位)"
            info_line = f"[{rank}位/{tier_tag}] {d_str} {t_str} | {fac} ({rm})"
            log(f"  {info_line}")
            candidate_lines.append(f"• {info_line}")
        log("=" * 60)

        if is_maintenance_time():
            log("【夜間メンテナンス時間帯 (JST 00:00〜05:00)】ログインせずSlack速報のみ送信して終了します。")
            slack_msg = (
                f"⚡ *【品川区 空き枠検知（夜間メンテ中）】*\n"
                f"05:01の定期便で自動予約を試みます。\n\n"
                + "\n".join(candidate_lines)
            )
            send_slack(slack_msg)
            return

        if not login(session):
            return
        logged_in = True

        MAX_BOOKINGS = 5
        booked_count = 0
        failed_slot_keys = set()
        current_slots = initial_slots

        for loop_idx in range(1, MAX_BOOKINGS + 1):
            if booked_count > 0:
                log(f"\n--- [予約ラウンド {loop_idx}/{MAX_BOOKINGS}] 再巡回中... ---")
                current_slots = scan_specified_districts(session, target_areas, windows, start_ymd, max_ymd, print_log=False)

            valid_slots = []
            for s in current_slots:
                key = (str(s.get("useYmd")), str(s.get("bcd")), str(s.get("icd")), str(s.get("sTime")))
                if key not in failed_slot_keys:
                    valid_slots.append(s)

            if not valid_slots:
                log("=> 対象枠がすべて完了したためループを終了します。")
                break

            target_slot = valid_slots[0]
            slot_key = (str(target_slot.get("useYmd")), str(target_slot.get("bcd")), str(target_slot.get("icd")), str(target_slot.get("sTime")))
            area_bcd = target_slot["_area_bcd"]

            success = execute_single_booking(session, target_slot, area_bcd)
            if success:
                booked_count += 1
                time.sleep(0.4)
            else:
                failed_slot_keys.add(slot_key)
                time.sleep(0.3)

        log(f"\n=== 予約処理完了: 合計 {booked_count} 件確定 ===")

    except Exception as e:
        tb_short = "".join(traceback.format_exc().splitlines()[-4:])
        log(f"【致命的エラー】予期せぬ例外が発生しました: {e}")
        send_slack(
            f"🚨 *【品川区 予期せぬエラー発生】*\n"
            f"• *時刻*: {datetime.now(JST).strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"• *例外*: `{type(e).__name__}: {e}`\n"
            f"• *トレース*: ```{tb_short}```"
        )
        raise

    finally:
        if logged_in:
            logout(session)
        log("=== 巡回処理 終了 ===")


if __name__ == "__main__":
    main()
