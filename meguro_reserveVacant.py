#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
import re
import json
import traceback
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from playwright.sync_api import sync_playwright

# ==========================================
# 環境変数・設定読込
# ==========================================
def clean_env(key: str, default: str = "") -> str:
    return os.getenv(key, default).strip().strip('"').strip("'").strip()


BASE_URL = clean_env("MEGURO_BASE_URL").rstrip("/")
LOGIN_URL = f"{BASE_URL}/Home/WgR_Login"
USER_ID = clean_env("MEGURO_USER_ID")
USER_PW = clean_env("MEGURO_USER_PW")
SLACK_WEBHOOK_URL = clean_env("SLACK_WEBHOOK_URL")
DRY_RUN = clean_env("DRY_RUN", "false").lower() == "true"

# 予約入力値
PURPOSE_TEXT = "バドミントン"
NUM_PEOPLE = "12"
MAX_SLOTS_PER_RUN = int(clean_env("MAX_SLOTS_PER_RUN", "3"))  # 1日あたりの上限コマ数（変更可能）

# 対象3校（施設コード・優先順位・体育館の部屋コード）
TARGET_SCHOOLS = {
    "093": {"checkbox_id": "checkShisetsu963093", "name": "大鳥中学校", "rank": 1, "gym_room": "04"},
    "091": {"checkbox_id": "checkShisetsu963091", "name": "田道小学校", "rank": 2, "gym_room": "05"},
    "089": {"checkbox_id": "checkShisetsu963089", "name": "下目黒小学校", "rank": 3, "gym_room": "06"},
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
    return 2      # 平日


def get_slot_priority(school_code: str, date_str: str, start_time_str: str) -> tuple | None:
    """
    優先順位:
      1: 大鳥中・田道小 の土日祝 午後 (12:00〜18:00未満)
      2: 下目黒小 の土日祝 午後
      3: 大鳥中・田道小 の土日祝 夜 (18:00以降)
      4: 下目黒小 の土日祝 夜
      5: 大鳥中 の平日 夜
      6: 田道小 の平日 夜
      7: 下目黒小 の平日 夜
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

    is_top2 = school_code in ("093", "091")  # 大鳥中・田道小
    school_rank = TARGET_SCHOOLS[school_code]["rank"]

    tier = None
    if is_hol and is_afternoon:
        tier = 1 if is_top2 else 2
    elif is_hol and is_night:
        tier = 3 if is_top2 else 4
    elif (not is_hol) and is_night:
        if school_code == "093":
            tier = 5
        elif school_code == "091":
            tier = 6
        elif school_code == "089":
            tier = 7

    if tier is None:
        return None

    return (tier, school_rank, date_str, start_time_str)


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

            login_btn = page.locator('a:has-text("ログイン"), input[value*="ログイン"]')
            if login_btn.count() > 0:
                login_btn.first.click()
                page.wait_for_load_state("networkidle")
            elif "WgR_Login" not in page.url:
                page.goto(LOGIN_URL, wait_until="networkidle")

            page.wait_for_selector('label[for="shukai"]', timeout=15000)
            page.click('label[for="shukai"]')
            page.wait_for_selector('#userID', state="visible")
            page.fill('#userID', USER_ID)
            page.fill('#passWord', USER_PW)
            page.click('li.next.login a')
            page.wait_for_selector('#category_14', timeout=20000)
            log("=> ★ ログイン成功！")

            # ==========================================
            # 2. メニュー (WgR_ModeSelect) -> 学校施設
            # ==========================================
            log("2. 学校施設を選択")
            page.click('#category_14')
            page.wait_for_selector('#btnNext', timeout=20000)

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
            page.wait_for_selector('#dpStartDate', timeout=20000)

            # ==========================================
            # 4. 施設別空き状況 (WgR_ShisetsubetsuAkiJoukyou)
            # ==========================================
            start_date = get_next_month_first_day()
            log(f"4. 施設別空き状況を表示: {start_date} から1ヶ月")
            page.fill('#dpStartDate', start_date)
            page.click('label[for="radioPeriod1month"]')
            page.click('#btnHyoji')
            page.wait_for_load_state("networkidle")
            page.wait_for_timeout(1500)

            # 体育館の空き（○ or △）セルのみ収集
            checkboxes = page.locator('input[type="checkbox"][name="checkdate"]')
            candidates = []
            for i in range(checkboxes.count()):
                cb = checkboxes.nth(i)
                cb_id = cb.get_attribute("id")
                val = cb.get_attribute("value") or ""
                label = page.locator(f'label[for="{cb_id}"]').inner_text().strip()
                if label in ("○", "△") and len(val) >= 13:
                    yyyymmdd = val[:8]
                    school_code = val[8:11]
                    room_code = val[11:13]
                    if school_code in TARGET_SCHOOLS and room_code == TARGET_SCHOOLS[school_code]["gym_room"]:
                        d_str = f"{yyyymmdd[:4]}-{yyyymmdd[4:6]}-{yyyymmdd[6:8]}"
                        s_rank = TARGET_SCHOOLS[school_code]["rank"]
                        d_rank = get_date_rank(d_str)
                        candidates.append(((d_rank, s_rank, d_str), cb_id, d_str, TARGET_SCHOOLS[school_code]["name"]))

            if not candidates:
                msg = f"ℹ️ {start_date} からの1ヶ月間で、対象3校の体育館に予約可能な空き枠（○/△）はありませんでした。"
                log(msg)
                send_slack(msg)
                return

            candidates.sort(key=lambda x: x[0])
            selected_days = candidates[:10]
            log(f"選択する体育館の日付セル: {len(selected_days)}件")
            for _, cb_id, d_str, s_name in selected_days:
                log(f"  - {s_name} {d_str}")
                page.click(f'label[for="{cb_id}"]')

            # 次へ進む → 時間帯別空き状況画面が出るまで確実に待つ
            page.click('.navbar li.next a')
            page.wait_for_selector('input[name="checktime"], h2:has-text("時間帯別空き状況")', timeout=25000)

            (DEBUG_DIR / "step5_jikan.html").write_text(page.content(), encoding="utf-8")
            page.screenshot(path=str(DEBUG_DIR / "step5_jikan.png"), full_page=True)

            # ==========================================
            # 5. 時間帯別空き状況 (WgR_JikantaibetsuAkiJoukyou)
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

                m = re.match(r"^(\d{3})(\d{2})(\d{8})\s+(\d{1,2}:\d{2})～(\d{1,2}:\d{2})", val.strip())
                if not m:
                    continue

                school_code, _room_code, yyyymmdd, start_t, end_t = m.groups()
                if school_code not in TARGET_SCHOOLS:
                    continue

                d_str = f"{yyyymmdd[:4]}-{yyyymmdd[4:6]}-{yyyymmdd[6:8]}"
                score = get_slot_priority(school_code, d_str, start_t)
                if score is not None:
                    slot_candidates.append((score, cb_id, TARGET_SCHOOLS[school_code]["name"], d_str, f"{start_t}～{end_t}"))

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

            page.click('.navbar li.next a')
            page.wait_for_selector('h2:has-text("詳細申請"), select, input[name*="Ninzu"]', timeout=25000)

            (DEBUG_DIR / "step6_shosai.html").write_text(page.content(), encoding="utf-8")
            page.screenshot(path=str(DEBUG_DIR / "step6_shosai.png"), full_page=True)

            # ==========================================
            # 6. 詳細申請画面 (WgR_ShousaiShinsei)
            # ==========================================
            log("6. 詳細申請を入力")
            # 利用人数（デフォルト12だが明示的に入力）
            ninzu_input = page.locator('input[name="spinnerNinzu"]')
            if ninzu_input.count() > 0:
                ninzu_input.first.fill(NUM_PEOPLE)

            # 使用目的：「バドミントン（学校）」のラジオボタンを選択
            badminton_label = page.locator('label[for="radioMokuteki180"], label:has-text("バドミントン（学校）")')
            if badminton_label.count() > 0:
                badminton_label.first.click()
            else:
                raise Exception("使用目的「バドミントン（学校）」が見つかりませんでした。")

            # 複数枠選択時の「まだ詳細申請をしていない他の申込も同じ申請内容にしますか？」→「はい」
            copy_yes = page.locator('label[for="radioItemCopyYes"]')
            if copy_yes.count() > 0 and copy_yes.is_visible():
                log("「同じ申請内容にしますか？」→ はい を選択")
                copy_yes.click()

            # 「確定」ボタンをクリックして申込確認画面へ
            page.click('.navbar li.next a')
            page.wait_for_load_state("networkidle")
            page.wait_for_timeout(1000)

            (DEBUG_DIR / "step7_kakunin.html").write_text(page.content(), encoding="utf-8")
            page.screenshot(path=str(DEBUG_DIR / "step7_kakunin.png"), full_page=True)

            # エラーダイアログが出ていないかチェック（例：上限超過など）
            err_dlg = page.locator('#messageDlg.failure, #messageDlg.info')
            if err_dlg.count() > 0 and err_dlg.first.is_visible():
                dlg_text = err_dlg.locator('div p').inner_text().strip()
                msg = f"⚠️ *【目黒区 予約申込エラー（詳細申請）】*\n• *理由*: {dlg_text}\n• *対象*:\n{chosen_summary}"
                log(msg)
                send_slack(msg)
                return

            if DRY_RUN:
                msg = f"🧪 *【目黒区 DRY_RUN完了】*（申込確認画面で停止しました）\n{chosen_summary}"
                log(msg)
                send_slack(msg)
                return

            # ==========================================
            # 7. 申込確認 -> 「申込」ボタンで最終確定
            # ==========================================
            log("7. 申込確認画面で最終申込を実行")
            final_btn = page.locator('.navbar li.next a')
            if final_btn.count() > 0:
                log(f"ボタン押下: {final_btn.first.inner_text().strip()}")
                final_btn.first.click()
                page.wait_for_load_state("networkidle")
                page.wait_for_timeout(1000)

            (DEBUG_DIR / "step8_kanryo.html").write_text(page.content(), encoding="utf-8")
            page.screenshot(path=str(DEBUG_DIR / "step8_kanryo.png"), full_page=True)

            # 最終画面でエラーダイアログ（1日3枠上限など）が出た場合をキャッチ
            err_dlg_final = page.locator('#messageDlg.failure')
            if err_dlg_final.count() > 0 and err_dlg_final.first.is_visible():
                dlg_text = err_dlg_final.locator('div p').inner_text().strip()
                msg = f"⚠️ *【目黒区 予約確定エラー】*\n• *理由*: {dlg_text}\n• *対象*:\n{chosen_summary}"
                log(msg)
                send_slack(msg)
                return

            body_text = page.locator("body").inner_text()
            if "完了" in body_text or "申込を受け付けました" in body_text or "受付番号" in body_text:
                msg = f"🎉 *【目黒区 施設予約完了】*\n{chosen_summary}"
            else:
                msg = f"⚠️ *【目黒区 予約完了未確認】*\n完了キーワードが確認できませんでした。Artifactsの `step8_kanryo.png` を確認してください。\n{chosen_summary}"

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
