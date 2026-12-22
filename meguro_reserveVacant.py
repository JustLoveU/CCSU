#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
import re
import json
import traceback
import urllib.request
from datetime import datetime, date, timedelta, timezone
from pathlib import Path
from playwright.sync_api import sync_playwright

# ==========================================
# 環境変数・設定読込
# ==========================================
def clean_env(key: str, default: str = "") -> str:
    return os.getenv(key, default).strip().strip('"').strip("'").strip()


BASE_URL = clean_env("MEGURO_BASE_URL")
USER_ID = clean_env("MEGURO_USER_ID")
USER_PW = clean_env("MEGURO_USER_PW")
SLACK_WEBHOOK_URL = clean_env("SLACK_WEBHOOK_URL")
DRY_RUN = clean_env("DRY_RUN", "false").lower() == "true"
LOGIN_URL = f"{BASE_URL}/Home/WgR_Login"

# 予約入力値
PURPOSE_TEXT = "バドミントン"
NUM_PEOPLE = "12"
MAX_SLOTS_PER_RUN = 3  # 同一操作日の上限コマ数

# 対象3校（施設コードと優先順位）
TARGET_SCHOOLS = {
    "093": {"checkbox_id": "checkShisetsu963093", "name": "大鳥中学校", "rank": 1},
    "091": {"checkbox_id": "checkShisetsu963091", "name": "田道小学校", "rank": 2},
    "089": {"checkbox_id": "checkShisetsu963089", "name": "下目黒小学校", "rank": 3},
}

# 2026-2028 祝日データ
HOLIDAYS = {
    "2026-01-01", "2026-01-12", "2026-02-11", "2026-02-23", "2026-03-20", "2026-04-29",
    "2026-05-03", "2026-05-04", "2026-05-05", "2026-05-06", "2026-07-20", "2026-08-11",
    "2026-09-21", "2026-09-22", "2026-09-23", "2026-10-12", "2026-11-03", "2026-11-23",
    "2027-01-01", "2027-01-11", "2027-02-11", "2027-02-23", "2027-03-21", "2027-03-22",
    "2027-04-29", "2027-05-03", "2027-05-04", "2027-05-05", "2027-07-19", "2027-08-11",
    "2027-09-20", "2027-09-23", "2027-10-11", "2027-11-03", "2027-11-23",
    "2028-01-01", "2028-01-10", "2028-02-11", "2028-02-23", "2028-03-20", "2028-04-29",
    "2028-05-03", "2028-05-04", "2028-05-05", "2028-07-17", "2028-08-11", "2028-09-18",
    "2028-09-22", "2028-10-09", "2028-11-03", "2028-11-23"
}

JST = timezone(timedelta(hours=9))
DEBUG_DIR = Path("debug")
DEBUG_DIR.mkdir(parents=True, exist_ok=True)


def log(msg: str):
    ts = datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def send_slack(message: str):
    if not SLACK_WEBHOOK_URL:
        log(f"[Slack Mock] {message}")
        return
    try:
        req = urllib.request.Request(
            SLACK_WEBHOOK_URL,
            data=json.dumps({"text": message[:3900]}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=10) as res:
            log(f"Slack notified: {res.status}")
    except Exception as e:
        log(f"【エラー】Slack通知失敗: {e}")


def get_next_month_first_day() -> str:
    today = datetime.now(JST).date()
    year = today.year + (1 if today.month == 12 else 0)
    month = 1 if today.month == 12 else today.month + 1
    return f"{year}/{month}/1"


def get_date_rank(date_str: str) -> int:
    """施設別空き状況で選ぶための曜日優先度（小さいほど優先）"""
    dt = datetime.strptime(date_str, "%Y-%m-%d")
    wd = dt.weekday()  # 0:月 ... 6:日
    if date_str in HOLIDAYS or wd >= 5:
        return 1  # 土日祝
    if wd == 2:
        return 2  # 水
    if wd == 4:
        return 3  # 金
    return 4      # 月火木


def get_slot_priority(school_rank: int, date_str: str, start_time_str: str) -> tuple | None:
    """
    優先順位タプル (時間枠優先度, 学校優先度, 日付) を返す。
    1: 土日祝の午後 (12:00〜18:00未満)
    2: 土日祝の夜 (18:00以降)
    3: 水曜日の夜
    4: 金曜日の夜
    5: 月火木の夜
    """
    dt = datetime.strptime(date_str, "%Y-%m-%d")
    wd = dt.weekday()
    is_hol = (date_str in HOLIDAYS) or (wd >= 5)

    m = re.search(r"(\d{1,2}):(\d{2})", start_time_str)
    if not m:
        return None
    time_val = int(m.group(1)) * 60 + int(m.group(2))

    is_afternoon = (12 * 60) <= time_val < (18 * 60)
    is_night = time_val >= (18 * 60)

    time_rank = None
    if is_hol and is_afternoon:
        time_rank = 1
    elif is_hol and is_night:
        time_rank = 2
    elif wd == 2 and is_night:
        time_rank = 3
    elif wd == 4 and is_night:
        time_rank = 4
    elif wd in (0, 1, 3) and is_night:
        time_rank = 5

    if time_rank is None:
        return None

    return (time_rank, school_rank, date_str)


def main():
    if not USER_ID or not USER_PW:
        raise ValueError("MEGURO_USER_ID / MEGURO_USER_PW が設定されていません。")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            viewport={"width": 1280, "height": 900},
            user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            locale="ja-JP",
            timezone_id="Asia/Tokyo",
        )
        page = context.new_page()

        try:
            # ==========================================
            # 1. トップページ経由でセッション開始 → ログイン
            # ==========================================
            log("1. トップページへアクセスしてセッション開始")
            page.goto(BASE_URL, wait_until="networkidle")
            log(f"Top URL: {page.url}")

            login_btn = page.locator('a:has-text("ログイン"), input[value*="ログイン"]')
            if login_btn.count() > 0:
                log("トップページのログインボタンをクリックします")
                login_btn.first.click()
                page.wait_for_load_state("networkidle")
            elif "WgR_Login" not in page.url:
                page.goto(LOGIN_URL, wait_until="networkidle")

            log(f"Login Page URL: {page.url}")
            page.screenshot(path=str(DEBUG_DIR / "step1_login.png"), full_page=True)

            page.wait_for_selector('label[for="shukai"]', timeout=15000)
            page.click('label[for="shukai"]')
            page.wait_for_selector('#userID', state="visible")
            page.fill('#userID', USER_ID)
            page.fill('#passWord', USER_PW)
            page.click('li.next.login a')
            page.wait_for_load_state("networkidle")

            if "WgR_Login" in page.url:
                raise Exception("ログイン失敗: ID/PW または画面遷移を確認してください。")
            log("=> ★ ログイン成功！")

            # ==========================================
            # 2. メニュー (WgR_ModeSelect) -> 学校施設
            # ==========================================
            log("2. 学校施設を選択")
            page.click('#category_14')
            page.wait_for_load_state("networkidle")

            # ==========================================
            # 3. 施設検索 (WgR_ShisetsuKensaku) -> 3校選択
            # ==========================================
            log("3. 対象3校を選択")
            more_btn = page.locator('#nextpage a')
            if more_btn.count() > 0 and more_btn.is_visible():
                more_btn.click()
                page.wait_for_selector('#checkShisetsu963093', timeout=10000)

            for info in TARGET_SCHOOLS.values():
                page.click(f'label[for="{info["checkbox_id"]}"]')

            page.click('#btnNext')
            page.wait_for_load_state("networkidle")

            # ==========================================
            # 4. 施設別空き状況 (WgR_ShisetsubetsuAkiJoukyou)
            # ==========================================
            start_date = get_next_month_first_day()
            log(f"4. 施設別空き状況を表示: {start_date} から1ヶ月")
            page.fill('#dpStartDate', start_date)
            page.click('label[for="radioPeriod1month"]')
            page.click('#btnHyoji')
            page.wait_for_load_state("networkidle")

            checkboxes = page.locator('input[type="checkbox"][name="checkdate"]')
            candidates = []
            for i in range(checkboxes.count()):
                cb = checkboxes.nth(i)
                cb_id = cb.get_attribute("id")
                val = cb.get_attribute("value") or ""
                label = page.locator(f'label[for="{cb_id}"]').inner_text().strip()
                if label in ("○", "△") and len(val) >= 11:
                    yyyymmdd = val[:8]
                    school_code = val[8:11]
                    if school_code in TARGET_SCHOOLS:
                        d_str = f"{yyyymmdd[:4]}-{yyyymmdd[4:6]}-{yyyymmdd[6:8]}"
                        s_rank = TARGET_SCHOOLS[school_code]["rank"]
                        d_rank = get_date_rank(d_str)
                        candidates.append(((d_rank, s_rank, d_str), cb_id, d_str, TARGET_SCHOOLS[school_code]["name"]))

            if not candidates:
                msg = f"ℹ️ {start_date} からの1ヶ月間で、対象3校に予約可能な空き枠（○/△）はありませんでした。"
                log(msg)
                send_slack(msg)
                return

            candidates.sort(key=lambda x: x[0])
            selected_days = candidates[:10]
            log(f"選択する日付セル: {len(selected_days)}件")
            for _, cb_id, d_str, s_name in selected_days:
                log(f"  - {s_name} {d_str}")
                page.click(f'label[for="{cb_id}"]')

            page.click('li.next a')
            page.wait_for_load_state("networkidle")

            # デバッグ保存
            (DEBUG_DIR / "step5_jikan.html").write_text(page.content(), encoding="utf-8")
            page.screenshot(path=str(DEBUG_DIR / "step5_jikan.png"), full_page=True)

            # ==========================================
            # 5. 時間帯別空き状況 (WgR_JikantaibetsuAkiJoukyou)
            #    value例: "0910520270111  12:00～15:00"
            # ==========================================
            log("5. 時間帯別空き状況を解析中...")
            slot_candidates = []
            time_cbs = page.locator('input[type="checkbox"][name="checktime"]')

            for i in range(time_cbs.count()):
                cb = time_cbs.nth(i)
                cb_id = cb.get_attribute("id")
                val = cb.get_attribute("value") or ""
                if not cb_id:
                    continue

                label_text = page.locator(f'label[for="{cb_id}"]').inner_text().strip()
                if "○" not in label_text:
                    continue

                # 正規表現で 学校コード(3桁)・部屋コード(2桁)・日付(8桁)・時間 を抽出
                m = re.match(r"^(\d{3})(\d{2})(\d{8})\s+(\d{1,2}:\d{2})～(\d{1,2}:\d{2})", val.strip())
                if not m:
                    continue

                school_code, _room_code, yyyymmdd, start_t, end_t = m.groups()
                if school_code not in TARGET_SCHOOLS:
                    continue

                d_str = f"{yyyymmdd[:4]}-{yyyymmdd[4:6]}-{yyyymmdd[6:8]}"
                s_info = TARGET_SCHOOLS[school_code]
                score = get_slot_priority(s_info["rank"], d_str, start_t)
                if score is not None:
                    slot_candidates.append((score, cb_id, s_info["name"], d_str, f"{start_t}～{end_t}"))

            if not slot_candidates:
                msg = "ℹ️ 対象時間帯の優先順位に合致する空き枠（○）はありませんでした。"
                log(msg)
                send_slack(msg)
                return

            slot_candidates.sort(key=lambda x: x[0])
            chosen_slots = slot_candidates[:MAX_SLOTS_PER_RUN]
            chosen_summary = "\n".join([f"・{s[2]} {s[3]} {s[4]}" for s in chosen_slots])
            log(f"予約対象として選択 ({len(chosen_slots)}件):\n{chosen_summary}")

            for _, cb_id, _, _, _ in chosen_slots:
                page.click(f'label[for="{cb_id}"]')

            page.click('li.next a')
            page.wait_for_load_state("networkidle")

            (DEBUG_DIR / "step6_shosai.html").write_text(page.content(), encoding="utf-8")
            page.screenshot(path=str(DEBUG_DIR / "step6_shosai.png"), full_page=True)

            # ==========================================
            # 6. 詳細申請画面
            # ==========================================
            log("6. 詳細申請を入力")
            purpose_select = page.locator('select').filter(has_text=PURPOSE_TEXT)
            if purpose_select.count() > 0:
                purpose_select.first.select_option(label=PURPOSE_TEXT)
            else:
                purpose_input = page.locator('input[type="text"][name*="Mokuteki"], input[type="text"][id*="mokuteki"]')
                if purpose_input.count() > 0:
                    purpose_input.first.fill(PURPOSE_TEXT)

            ninzu_input = page.locator('input[name*="Ninzu"], input[id*="ninzu"], input[name*="ninzu"]')
            if ninzu_input.count() > 0:
                ninzu_input.first.fill(NUM_PEOPLE)

            if len(chosen_slots) > 1:
                same_cb = page.locator('label:has-text("複数同様"), label:has-text("同じ設定")')
                if same_cb.count() > 0:
                    same_cb.first.click()

            page.click('li.next a')
            page.wait_for_load_state("networkidle")

            (DEBUG_DIR / "step7_kakunin.html").write_text(page.content(), encoding="utf-8")
            page.screenshot(path=str(DEBUG_DIR / "step7_kakunin.png"), full_page=True)

            if DRY_RUN:
                msg = f"🧪 *【目黒区 DRY_RUN完了】*（予約確定は押していません）\n{chosen_summary}"
                log(msg)
                send_slack(msg)
                return

            # ==========================================
            # 7. 申込確認 -> 予約確定
            # ==========================================
            log("7. 予約を確定")
            page.click('li.next a')
            page.wait_for_load_state("networkidle")

            (DEBUG_DIR / "step8_kanryo.html").write_text(page.content(), encoding="utf-8")
            page.screenshot(path=str(DEBUG_DIR / "step8_kanryo.png"), full_page=True)

            msg = f"🎉 *【目黒区 施設予約完了】*\n{chosen_summary}"
            log(msg)
            send_slack(msg)

        except Exception as e:
            tb_short = "".join(traceback.format_exc().splitlines()[-4:])
            err_msg = (
                f"🚨 *【目黒区 予約スクリプトエラー】*\n"
                f"• *例外*: `{type(e).__name__}: {e}`\n"
                f"• *トレース*: ```{tb_short}```"
            )
            log(err_msg)
            try:
                page.screenshot(path=str(DEBUG_DIR / "error.png"), full_page=True)
            except Exception:
                pass
            send_slack(err_msg)
            raise
        finally:
            browser.close()


if __name__ == "__main__":
    main()
