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


def extract_auth_error_detail(html: str) -> str:
    """認証失敗画面からエラーメッセージやフォーム要素名を抽出"""
    if not html:
        return "(空レスポンス)"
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
    input_names = [t.get("name") for t in soup.find_all("input") if t.get("name")]
    msg_str = " / ".join(msgs[:3]) if msgs else "(明示エラー文なし)"
    return f"title='{title}' | msgs='{msg_str}' | inputs={input_names}"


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
            f"• *理由*: IDまたはパスワードが空です（環境変数名を確認してください）。"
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

        page_inputs = {
            tag.get("name"): tag.get("value", "")
            for tag in soup.find_all("input")
            if tag.get("name") and tag.get("type", "").lower() not in ["button", "submit", "reset", "image"]
        }
        login_jkey = page_inputs.get("loginJKey", "")
        page_disp_no = page_inputs.get("displayNo") or "pawab2100"

        payload = list(page_inputs.items())
        payload = [(k, v) for k, v in payload if k not in ("userId", "password", "loginCharPass", "displayNo", "loginJKey")]
        payload.extend([
            ("userId", user_id),
            ("password", password),
            ("fcflg", page_inputs.get("fcflg", "")),
            ("displayNo", page_disp_no),
            ("loginJKey", login_jkey),
        ])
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

        detail = extract_auth_error_detail(r_auth.text)
        log(f"=> 【{account_label} ログイン失敗】認証できませんでした ({detail})。")
        send_slack(
            f"🚨 *【港区 認証ログイン失敗】*\n"
            f"• *アカウント*: {account_label}\n"
            f"• *時刻*: {datetime.now(JST).strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"• *詳細*: `{detail}`"
        )
        return False

    except Exception as e:
        log(f"=> 【{account_label} ログイン通信エラー】: {e}")
        send_slack(
            f"🚨 *【港区 認証通信エラー】*\n"
            f"• *アカウント*: {account_label}\n"
            f"• *時刻*: {datetime.now(JST).strftime('%Y-%m-%d %H:%M:%S')}\n"
            f"• *詳細*: `{e}`"
        )
        return False


def get_confirm_page(session: requests.Session, candidate_raw: dict, area_bcd: str) -> tuple[str, str]:
    slot_daystart = candidate_raw.get("_search_daystart") or (datetime.now(JST).date() + timedelta(days=START_OFFSET_DAYS)).strftime("%Y-%m-%d")

    search_payload = [
        ("date", "5"),
        ("daystart", slot_daystart),
        ("days", TARGET_DAYS),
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

    soup_daily = BeautifulSoup(r_daily.text, "html.parser")
    apply_payload = {tag.get("name"): tag.get("value", "") for tag in soup_daily.find_all("input") if tag.get("name")}

    apply_payload.update({
        "date": "5",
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

    if is_home_screen(current_html):
        return current_html, "apply_bounced_to_home"

    if "利用規約" in current_html:
        soup_agree = BeautifulSoup(current_html, "html.parser")
        agree_payload = {tag.get("name"): tag.get("value", "") for tag in soup_agree.find_all("input") if tag.get("name")}
        agree_payload["ruleFg"] = "1"

        r_agree = session.post(RESERVE_AGREEMENT_URL, data=agree_payload, headers=headers, timeout=10)
        r_agree.encoding = "cp932"
        current_html = r_agree.text

        if is_home_screen(current_html):
            return current_html, "agreement_bounced_to_home"

    return current_html, "ok"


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
        has_badminton = any("バドミントン" in opt.get_text() for opt in options)
        if has_badminton or any(k in name_lower for k in ["pps", "purpose"]):
            bad_opt = next((opt for opt in options if "バドミントン" in opt.get_text() or TARGET_PURPOSE in opt.get("value", "")), None)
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


def execute_single_booking(session: requests.Session, candidate_raw: dict, area_bcd: str, account_label: str, idx_tag: int) -> bool:
    mansion = candidate_raw.get("bcdNm", "")
    facility = candidate_raw.get("icdNm", "")
    use_date = str(candidate_raw.get("useYmd", ""))
    date_str = f"{use_date[:4]}-{use_date[4:6]}-{use_date[6:8]}"
    time_str = f"{candidate_raw.get('sJTime2', '')}〜{candidate_raw.get('eJTime2', '')}"
    slot_info = f"{date_str} {time_str} | {mansion} ({facility})"
    raw_meta = (
        f"useYmd={candidate_raw.get('useYmd')}, bcd={candidate_raw.get('bcd')}, "
        f"icd={candidate_raw.get('icd')}, tZoneNo={candidate_raw.get('tZoneNo')}, "
        f"sTime={candidate_raw.get('sTime')}, eTime={candidate_raw.get('eTime')}"
    )

    log(f"★ [{account_label}] 予約手続きを開始: {slot_info}")
    log(f"   [raw] {raw_meta}")

    if not AUTO_BOOK:
        log("【安全確認モード】AUTO_BOOK=False のため予約確定POSTはスキップします。")
        return False

    confirm_html, step_status = get_confirm_page(session, candidate_raw, area_bcd)
    (OUTPUT_DIR / f"confirm_{idx_tag}.html").write_text(confirm_html, encoding="utf-8", errors="replace")

    if step_status != "ok" or is_home_screen(confirm_html):
        info = summarize_html(confirm_html)
        log(f"【エラー】『{mansion}』の申込/確認遷移で停止 (step={step_status} / {info})。")
        send_slack(
            f"⚠️ *【港区 予約画面遷移エラー】*\n"
            f"• *アカウント*: {account_label}\n"
            f"• *対象*: {slot_info}\n"
            f"• *段階*: `{step_status}`\n"
            f"• *画面情報*: `{info}`"
        )
        return False

    soup_confirm = BeautifulSoup(confirm_html, "html.parser")
    form_tag = soup_confirm.find("form")
    post_url = resolve_form_action_url(form_tag)
    form_action_raw = form_tag.get("action", "") if form_tag else "(no-form)"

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

    r_final = session.post(post_url, data=final_payload, headers=headers, timeout=10)
    r_final.encoding = "cp932"
    final_html = r_final.text
    (OUTPUT_DIR / f"final_{idx_tag}.html").write_text(final_html, encoding="utf-8", errors="replace")

    if "完了" in final_html or "受付番号" in final_html or "予約番号" in final_html:
        rsv_no_match = re.search(r'(?:予約番号|受付番号)[：:\s]*([A-Za-z0-9\-]+)', final_html)
        rsv_no = rsv_no_match.group(1) if rsv_no_match else "画面参照"

        log(f"★★★ 【予約完了・{account_label}】 {mansion} / 枠: {target_text} / 予約番号: {rsv_no} ★★★")

        slack_msg = (
            f"🎉 *【港区 予約完了】*\n"
            f"• *アカウント*: {account_label}\n"
            f"• *施設*: {mansion} ({facility})\n"
            f"• *日時*: {date_str} {target_text}\n"
            f"• *人数*: {APPLY_NUM}人 (バドミントン)\n"
            f"• *予約番号*: `{rsv_no}`\n"
            f"• *確定時刻*: {datetime.now(JST).strftime('%H:%M:%S')}"
        )
        send_slack(slack_msg)
        return True
    else:
        info = summarize_html(final_html)
        log(f"【警告】『{mansion}』の完了画面キーワードが確認できませんでした (action='{form_action_raw}' / {info})。")
        send_slack(
            f"⚠️ *【港区 予約確定未確認】*\n"
            f"• *アカウント*: {account_label}\n"
            f"• *対象*: {date_str} {target_text} | {mansion} ({facility})\n"
            f"• *画面情報*: `{info}`"
        )
        return False


def build_account_pool() -> list[tuple[str, str, str]]:
    """利用可能なアカウント一覧を構築"""
    pool = []
    if USER_ID_1 and PASSWORD_1:
        pool.append(("アカウント1", USER_ID_1, PASSWORD_1))
    if USER_ID_2 and PASSWORD_2:
        pool.append(("アカウント2", USER_ID_2, PASSWORD_2))
    return pool


def main():
    if not BASE_URL or not ALL_SCHOOLS:
        log("【エラー】必須環境変数（MINATO_BASE_URL / MINATO_ALL_SCHOOLS）が未設定です。")
        send_slack("🚨 *【港区 設定エラー】*\n必須環境変数（`MINATO_BASE_URL` または `MINATO_ALL_SCHOOLS`）が未設定です。")
        sys.exit(1)

    windows, start_ymd, max_ymd = get_search_windows()
    start_disp = f"{start_ymd[:4]}-{start_ymd[4:6]}-{start_ymd[6:8]}"
    max_disp = f"{max_ymd[:4]}-{max_ymd[4:6]}-{max_ymd[6:8]}"

    log("=== 港区学校施設 高速巡回ボット 起動（平日18時以降・2アカウント分散版） ===")
    log(f"対象期間: {start_disp} 〜 {max_disp} ({len(windows)}区間) / 曜日制限: なし / 対象校: {len(ALL_SCHOOLS)}校 / 除外: {len(EXCLUDE_SCHOOLS)}校")

    if not windows:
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

        initial_slots = scan_all_districts(session, windows, start_ymd, max_ymd, print_log=True)

        if not initial_slots:
            log("=> 全地区で対象枠はありませんでした。ログインせずに終了します。")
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
            info_line = f"[{rank}位] {d_str} {t_str} | {fac} ({rm})"
            log(f"  {info_line}")
            candidate_lines.append(f"• {info_line}")
        log("=" * 60)

        if is_maintenance_time():
            log("【夜間メンテナンス時間帯 (JST 00:00〜05:00)】ログインせずSlack速報のみ送信して終了します。")
            slack_msg = (
                f"⚡ *【港区 空き枠検知（夜間メンテ中）】*\n"
                f"05:01の定期便で自動予約を試みます。\n\n"
                + "\n".join(candidate_lines)
            )
            send_slack(slack_msg)
            return

        accounts = build_account_pool()
        if not accounts:
            log("【エラー】ログイン用認証情報（RSV_USER_ID / RSV_PASSWORD）が未設定です。")
            send_slack("🚨 *【港区 認証設定エラー】*\nログイン用認証情報（ID / パスワード）が未設定のため予約を実行できません。")
            return

        total_candidates = len(initial_slots)
        first_half_count = (total_candidates + 1) // 2
        if len(accounts) >= 2:
            first_idx = random.choice([0, 1])
            second_idx = 1 - first_idx
            log(f"▶ 2アカウント分散割当: 前半 {first_half_count}/{total_candidates} 件 → {accounts[first_idx][0]} / 後半 → {accounts[second_idx][0]}")
        else:
            first_idx = 0
            second_idx = 0
            log(f"▶ 単一アカウント運用: 全 {total_candidates} 件 → {accounts[0][0]}")

        MAX_BOOKINGS = 5
        booked_count = 0
        attempted_count = 0
        active_acc_idx: int | None = None
        failed_acc_indices: set[int] = set()
        failed_slot_keys: set[tuple] = set()
        current_slots = initial_slots

        for loop_idx in range(1, MAX_BOOKINGS + 1):
            if booked_count > 0:
                log(f"\n--- [予約ラウンド {loop_idx}/{MAX_BOOKINGS}] 再巡回中... ---")
                current_slots = scan_all_districts(session, windows, start_ymd, max_ymd, print_log=False)

            valid_slots = []
            for s in current_slots:
                key = (str(s.get("useYmd")), str(s.get("bcd")), str(s.get("icd")), str(s.get("sTime")))
                if key not in failed_slot_keys:
                    valid_slots.append(s)

            if not valid_slots:
                log("=> 対象枠がすべて完了したためループを終了します。")
                break

            progress_idx = max(booked_count, attempted_count)
            desired_acc_idx = first_idx if progress_idx < first_half_count else second_idx
            if desired_acc_idx in failed_acc_indices:
                other_idx = 1 - desired_acc_idx
                if len(accounts) >= 2 and other_idx not in failed_acc_indices:
                    desired_acc_idx = other_idx
                else:
                    return

            acc_label, acc_uid, acc_pwd = accounts[desired_acc_idx]

            if active_acc_idx != desired_acc_idx:
                if logged_in:
                    logout(session)
                    logged_in = False
                if not login_with_account(session, acc_label, acc_uid, acc_pwd):
                    failed_acc_indices.add(desired_acc_idx)
                    if len(accounts) >= 2 and (1 - desired_acc_idx) not in failed_acc_indices:
                        log("=> 別アカウントへ切り替えて再試行します...")
                        continue
                    return
                active_acc_idx = desired_acc_idx
                logged_in = True

            target_slot = valid_slots[0]
            slot_key = (str(target_slot.get("useYmd")), str(target_slot.get("bcd")), str(target_slot.get("icd")), str(target_slot.get("sTime")))
            area_bcd = target_slot["_area_bcd"]

            attempted_count += 1
            success = execute_single_booking(session, target_slot, area_bcd, acc_label, loop_idx)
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
            f"🚨 *【港区 予期せぬエラー発生】*\n"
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
