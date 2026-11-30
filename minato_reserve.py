#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
import sys
import re
import json
import time
import random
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


BASE_URL = normalize_base_url("MINATO_BASE_URL")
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

# アカウント設定（第1・第2アカウント）
USER_ID_1 = clean_env("RSV_USER_ID") or clean_env("MINATO_USER_ID")
PASSWORD_1 = clean_env("RSV_PASSWORD") or clean_env("MINATO_PASSWORD")
USER_ID_2 = clean_env("RSV_USER_ID2") or clean_env("MINATO_USER_ID2")
PASSWORD_2 = (
    clean_env("RSV_PASSWORD2")
    or clean_env("MINATO_PASSWORD2")
    or PASSWORD_1
)

# Slack Incoming Webhook 設定
SLACK_WEBHOOK_URL = extract_clean_url(clean_env("SLACK_WEBHOOK_URL"))

# 学校リスト（Secrets / 環境変数から読込）
ALL_SCHOOLS = set(parse_csv_env("MINATO_ALL_SCHOOLS"))
EXCLUDE_SCHOOLS = set(parse_csv_env("MINATO_EXCLUDE_SCHOOLS"))
PRIORITY_ORDER = parse_csv_env("MINATO_PRIORITY_SCHOOLS")

START_OFFSET_DAYS = 3                   # 検索開始日: 3日先から
TARGET_DAYS = "31"                      # 1回あたりの検索期間上限
TARGET_PURPOSE = "2010_2010040"         # バドミントン
APPLY_NUM = "10"

AREA_MAP = {
    "麻布": "1000_0",
    "赤坂": "2000_0",
    "高輪": "3000_0",
    "芝浦港南": "4000_0",
    "芝": "5000_0"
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
        w2_start = w1_end + timedelta(days=1)
        windows.append((w2_start.strftime("%Y-%m-%d"), TARGET_DAYS))

    return windows, start_ymd, max_ymd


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
    """HTMLからタイトルや主要メッセージの抜粋を取得"""
    if not html:
        return "(空レスポンス)"
    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    body_text = re.sub(r"\s+", " ", soup.get_text(" ", strip=True))
    snippet = body_text[:150]
    return f"title='{title}' / text='{snippet}'"


def extract_auth_error_detail(html: str, resp_url: str = "") -> str:
    """認証失敗画面からエラーメッセージや画面情報を抽出"""
    if not html:
        return f"(空レスポンス / url={resp_url})"
    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    msgs = []
    for el in soup.find_all(["p", "div", "span", "li", "label"]):
        txt = re.sub(r"\s+", " ", el.get_text(" ", strip=True))
        if not txt or len(txt) > 160:
            continue
        if any(k in txt for k in ["エラー", "失敗", "一致", "ロック", "入力", "認証", "期限", "不正", "無効"]):
            if "対応ブラウザ" not in txt and txt not in msgs:
                msgs.append(txt)
    msg_str = " / ".join(msgs[:3]) if msgs else "(明示エラー文なし)"
    return f"url='{resp_url}' | title='{title}' | msgs='{msg_str}'"


def is_home_screen(html: str) -> bool:
    """ホーム画面またはログイン画面へ戻されているかを厳密判定"""
    if not html:
        return True
    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    if "ホーム画面" in title or "ログイン画面" in title:
        return True
    input_names = {t.get("name") for t in soup.find_all("input") if t.get("name")}
    if "recaptchaToken" in input_names or ("userId" in input_names and "password" in input_names):
        return True
    return False


def resolve_form_action_url(form_tag) -> str:
    """フォームの action 属性から送信先URLを解決"""
    if not form_tag:
        return RESERVE_CONFIRM_URL
    action = (form_tag.get("action") or "").strip()
    if not action or action == "index.jsp":
        return RESERVE_CONFIRM_URL
    if action.startswith("http://") or action.startswith("https://"):
        return action
    if action.startswith("/"):
        return f"{ORIGIN_URL}{action}"
    return urllib.parse.urljoin(f"{BASE_URL}/", action)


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
    """優先度ソート: (学校優先度, 曜日優先度[土日祝水金木火月], 利用日昇順, 開始時刻昇順)"""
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
    wd_prio = get_weekday_priority(use_date)
    start_time = str(slot.get("sTime", "9999"))
    return (priority_score, wd_prio, use_date, start_time)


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

    session.post(SEARCH_URL, data=search_payload, timeout=8)

    r_daily = session.post(DAILY_URL, data={"displayNo": "prwrc2000"}, timeout=8)
    r_daily.encoding = "cp932"

    form_data = extract_form_data(r_daily.text)
    if not form_data:
        return []

    return fetch_all_slots_paged(session, form_data)


def scan_all_districts(session: requests.Session, windows: list[tuple[str, str]], start_ymd: str, max_ymd: str, print_log: bool = True) -> list[dict]:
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

                mansion = slot.get("bcdNm", "")
                if not is_target_school(mansion):
                    continue

                slot_key = (use_ymd, str(slot.get("bcd", "")), str(slot.get("icd", "")), str(slot.get("sTime", "")))
                if slot_key in seen_slot_keys:
                    continue
                seen_slot_keys.add(slot_key)

                slot["_area_name"] = area_name
                slot["_area_bcd"] = area_bcd
                slot["_search_daystart"] = daystart
                area_target_slots.append(slot)

        elapsed = (time.time() - t0) * 1000

        if print_log:
            if area_target_slots:
                log(f"[{area_name}地区] ★ 対象枠を {len(area_target_slots)} 件検出！ ({elapsed:.1f}ms)")
            else:
                log(f"[{area_name}地区] 対象枠なし (全{total_scanned}件走査 / {elapsed:.1f}ms)")

        detected_slots.extend(area_target_slots)

    detected_slots.sort(key=get_school_priority)
    return detected_slots


def logout(session: requests.Session):
    try:
        session.post(LOGOUT_URL, data={"displayNo": "pawab2000"}, timeout=5)
        log("=> ログアウト完了（セッション破棄）")
    except Exception:
        pass


def is_authenticated_html(html: str) -> bool:
    """ログアウト表示の有無でのみ認証成功を厳密判定"""
    return bool(html and "ログアウト" in html)


def login_with_account(session: requests.Session, account_label: str, user_id: str, password: str) -> bool:
    log(f"▶ [{account_label}] 認証ログインを実行します... (id_len={len(user_id)}, pw_len={len(password)})")

    if not user_id or not password:
        log(f"=> 【{account_label} ログイン失敗】IDまたはパスワードが空です。")
        send_slack(
            f"🚨 *【港区 認証ログイン失敗】*\n"
            f"• *アカウント*: {account_label}\n"
            f"• *時刻*: {datetime.now(JST).strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"• *理由*: IDまたはパスワードが空です。"
        )
        return False

    try:
        login_headers = {
            "Referer": LOGIN_PAGE_URL,
            "Origin": ORIGIN_URL,
            "Content-Type": "application/x-www-form-urlencoded",
            "User-Agent": "Mozilla/5.0"
        }

        r = session.post(LOGIN_PAGE_URL, data={"displayNo": "pawab2000"}, headers=login_headers, timeout=8)
        r.encoding = "cp932"
        soup = BeautifulSoup(r.text, "html.parser")

        jkey_tag = soup.find("input", {"name": "loginJKey"})
        login_jkey = jkey_tag.get("value", "") if jkey_tag else ""
        log(f"   [login_page] status={r.status_code}, jkey_len={len(login_jkey)}")

        payload = [
            ("userId", user_id),
            ("password", password),
            ("fcflg", ""),
            ("displayNo", "pawab2100"),
            ("loginJKey", login_jkey),
        ]
        for ch in password:
            payload.append(("loginCharPass", ch))

        r_auth = session.post(LOGIN_URL, data=payload, headers=login_headers, timeout=8)
        r_auth.encoding = "cp932"

        if is_authenticated_html(r_auth.text):
            log(f"=> ★ [{account_label}] ログイン成功！")
            return True

        r_top = session.get(INDEX_URL, timeout=8)
        r_top.encoding = "cp932"
        if is_authenticated_html(r_top.text):
            log(f"=> ★ [{account_label}] ログイン成功（トップ遷移確認）！")
            return True

        detail = extract_auth_error_detail(r_auth.text, str(r_auth.url))
        log(f"=> 【{account_label} ログイン失敗】認証できませんでした ({detail})。")
        send_slack(
            f"🚨 *【港区 認証ログイン失敗】*\n"
            f"• *アカウント*: {account_label}\n"
