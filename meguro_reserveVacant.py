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

NUM_PEOPLE = "12"
MAX_SLOTS_PER_RUN = int(clean_env("MAX_SLOTS_PER_RUN", "3"))

TARGET_SCHOOLS = {
    "093": {"checkbox_id": "checkShisetsu963093", "name": "大鳥中学校", "rank": 1, "gym_room": "04"},
    "091": {"checkbox_id": "checkShisetsu963091", "name": "田道小学校", "rank": 2, "gym_room": "05"},
    "089": {"checkbox_id": "checkShisetsu963089", "name": "下目黒小学校", "rank": 3, "gym_room": "06"},
}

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
    dt = datetime.strptime(date_str, "%Y-%m-%d")
    wd = dt.weekday()
    return 1 if (date_str in HOLIDAYS or wd >= 5) else 2


def get_slot_priority(school_code: str, date_str: str, start_time_str: str) -> tuple | None:
    """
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
    is_top2 = school_code in ("093", "091")

    tier = None
    if is_hol and is_afternoon:
        tier = 1 if is_top2 else 2
    elif is_hol and is_night:
        tier = 3 if is_top2 else 4
    elif (not is_hol) and is_night:
        tier = {"093": 5, "091": 6, "089": 7}.get(school_code)

    if tier is None:
        return None
    return (tier, TARGET_SCHOOLS[school_code]["rank"], date_str, start_time_str)


def check_message_dialog(page) -> str | None:
    """remodalのメッセージダイアログ（エラー・警告・通知）のテキストを取得"""
    dlg = page.locator('#messageDlg')
    if dlg.count() > 0:
        cls = dlg.get_attribute("class") or ""
        p_text = dlg.locator('div p').inner_text().strip() if dlg.locator('div p').count() > 0 else ""
        if p_text and any(k in cls for k in ("failure", "info", "notice")):
            return p_text
    return None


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

        # 画像・フォント・動画のみブロック（CSSは読み込むことでレイアウト崩れ・クリック遮断を防止）
        page.route(
            "**/*",
            lambda route: route.abort()
            if route.request.resource_type in ("image", "font", "media")
            else route.continue_(),
        )

        try:
            # 1. トップページ → ログイン
            log("1. トップページへアクセスしてセッション開始")
            page.goto(BASE_URL, wait_until="domcontentloaded")

            login_btn = page.locator('a:has-text("ログイン"), input[value*="ログイン"]')
            if login_btn.count() > 0:
                with page.expect_navigation(wait_until="domcontentloaded"):
                    login_btn.first.click()
            elif "WgR_Login" not in page.url:
                page.goto(LOGIN_URL, wait_until="domcontentloaded")

            page.wait_for_selector('label[for="shukai"]', timeout=15000)
            page.click('label[for="shukai"]')
            page.fill('#userID', USER_ID)
            page.fill('#passWord', USER_PW)
            with page.expect_navigation(wait_until="domcontentloaded"):
                page.click('li.next.login a')
            page.wait_for_selector('#category_14', timeout=15000)
            log("=> ★ ログイン成功！")

            # 2. 学校施設（未読メッセージ等のモーダルに邪魔されないよう直接PostBack）
            log("2. 学校施設を選択")
            with page.expect_navigation(wait_until="domcontentloaded"):
                page.evaluate("__doPostBack('ssCategory', '14')")
            page.wait_for_selector('#btnNext', timeout=15000)
            # 表示中のremodalダイアログがあれば閉じる
            close_btn = page.locator('.remodal-overlay[style*="display: block"] .remodal-close')
            if close_btn.count() > 0:
                close_btn.first.click()

            # 3. 対象3校を選択
            log("3. 対象3校を選択")
            more_btn = page.locator('#nextpage a')
            if more_btn.count() > 0 and more_btn.is_visible():
                more_btn.click()
                page.wait_for_selector('#checkShisetsu963093', timeout=10000)

            for info in TARGET_SCHOOLS.values():
                page.click(f'label[for="{info["checkbox_id"]}"]')

            with page.expect_navigation(wait_until="domcontentloaded"):
                page.click('#btnNext')
            page.wait_for_selector('#dpStartDate', timeout=15000)

            # 4. 施設別空き状況
            start_date = get_next_month_first_day()
            log(f"4. 施設別空き状況を表示: {start_date} から1ヶ月")
            # カレンダーポップアップに邪魔されず直接値をセットして「1ヶ月」を選択
            page.evaluate(
                """(d) => {
                    const input = document.querySelector('#dpStartDate');
                    if (input) { input.value = d; input.blur(); }
                    const radio = document.querySelector('#radioPeriod1month');
                    if (radio) { radio.checked = true; }
                    const dp = document.querySelector('#ui-datepicker-div');
                    if (dp) { dp.style.display = 'none'; }
                }""",
                start_date,
            )
            with page.expect_navigation(wait_until="domcontentloaded"):
                page.click('#btnHyoji')
            page.wait_for_selector('input[type="checkbox"][name="checkdate"]', timeout=15000)
            checkboxes = page.locator('input[type="checkbox"][name="checkdate"]')
            candidates = []
            for i in range(checkboxes.count()):
                cb = checkboxes.nth(i)
                cb_id = cb.get_attribute("id")
                val = cb.get_attribute("value") or ""
                label = page.locator(f'label[for="{cb_id}"]').inner_text().strip()
                if label in ("○", "△") and len(val) >= 13:
                    yyyymmdd, school_code, room_code = val[:8], val[8:11], val[11:13]
                    if school_code in TARGET_SCHOOLS and room_code == TARGET_SCHOOLS[school_code]["gym_room"]:
                        d_str = f"{yyyymmdd[:4]}-{yyyymmdd[4:6]}-{yyyymmdd[6:8]}"
                        candidates.append(
                            ((get_date_rank(d_str), TARGET_SCHOOLS[school_code]["rank"], d_str),
                             cb_id, d_str, TARGET_SCHOOLS[school_code]["name"])
                        )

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
                page.locator(f'#{cb_id}').evaluate("el => { el.checked = true; }")

            with page.expect_navigation(wait_until="domcontentloaded"):
                page.click('.navbar li.next a')
            page.wait_for_selector('input[name="checktime"], h2:has-text("時間帯別空き状況")', timeout=20000)

            # 5. 時間帯別空き状況
            log("5. 時間帯別空き状況を解析中...")
            slot_candidates = []
            time_cbs = page.locator('input[type="checkbox"][name="checktime"]')
            for i in range(time_cbs.count()):
                cb = time_cbs.nth(i)
                cb_id = cb.get_attribute("id")
                val = cb.get_attribute("value") or ""
                if not cb_id:
                    continue
                if "○" not in page.locator(f'label[for="{cb_id}"]').inner_text():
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
                page.locator(f'#{cb_id}').evaluate("el => { el.checked = true; }")

            with page.expect_navigation(wait_until="domcontentloaded"):
                page.click('.navbar li.next a')
            page.wait_for_selector('input[name="spinnerNinzu"], h2:has-text("詳細申請")', timeout=20000)

            # 6. 詳細申請
            log("6. 詳細申請を入力")
            page.fill('input[name="spinnerNinzu"]', NUM_PEOPLE)
            page.click('label[for="radioMokuteki180"]')

            copy_yes = page.locator('label[for="radioItemCopyYes"]')
            if copy_yes.count() > 0:
                log("「同じ申請内容にしますか？」→ はい を選択")
                copy_yes.click()

            with page.expect_navigation(wait_until="domcontentloaded"):
                page.click('.navbar li.next a')

            # 遷移後のエラーダイアログ確認
            dlg_text = check_message_dialog(page)
            if dlg_text:
                msg = f"⚠️ *【目黒区 予約申込エラー（詳細申請）】*\n• *理由*: {dlg_text}\n• *対象*:\n{chosen_summary}"
                log(msg)
                send_slack(msg)
                return

            (DEBUG_DIR / "step7_kakunin.html").write_text(page.content(), encoding="utf-8")

            if DRY_RUN:
                msg = f"🧪 *【目黒区 DRY_RUN完了】*（申込確認画面で停止しました）\n{chosen_summary}"
                log(msg)
                send_slack(msg)
                return

            # 7. 申込確認 -> 最終申込
            log("7. 申込確認画面で最終申込を実行")
            final_btn = page.locator('ul.request input.btnBlue, .navbar li.next a')
            if final_btn.count() == 0:
                msg = f"⚠️ *【目黒区 予約確定エラー】*\n• *理由*: 申込ボタンが見つかりませんでした。\n• *対象*:\n{chosen_summary}"
                log(msg)
                send_slack(msg)
                return

            log("「申込」ボタンを押下します")
            with page.expect_navigation(wait_until="domcontentloaded"):
                final_btn.first.click()

            (DEBUG_DIR / "step8_kanryo.html").write_text(page.content(), encoding="utf-8")

            dlg_final = check_message_dialog(page)
            if dlg_final:
                msg = f"⚠️ *【目黒区 予約確定エラー】*\n• *理由*: {dlg_final}\n• *対象*:\n{chosen_summary}"
                log(msg)
                send_slack(msg)
                return

            body_text = page.locator("body").inner_text()
            if "まだ申込は完了していません" in body_text:
                msg = f"⚠️ *【目黒区 予約確定失敗】*\n申込確認画面から進めませんでした（1日3枠上限等の可能性）。`step8_kanryo.html` を確認してください。\n{chosen_summary}"
            elif any(k in body_text for k in ("申込を受け付けました", "予約を受け付けました", "受付番号", "申込完了")):
                msg = f"🎉 *【目黒区 施設予約完了】*\n{chosen_summary}"
            else:
                msg = f"⚠️ *【目黒区 予約完了未確認】*\n完了キーワードが確認できませんでした。`step8_kanryo.html` を確認してください。\n{chosen_summary}"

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
            # 終了時に確実にログアウト（ポップアップが開いていても直接PostBack）
            try:
                if page.locator('input[id="btnConfirm"], a[href="#logoutConfirm"]').count() > 0:
                    with page.expect_navigation(wait_until="domcontentloaded", timeout=5000):
                        page.evaluate("if (typeof __doPostBack === 'function') { __doPostBack('logout', ''); }")
                    log("=> ログアウト完了")
            except Exception as e:
                log(f"=> ログアウト処理スキップ/例外: {e}")
            browser.close()


if __name__ == "__main__":
    main()
