import os
import re
import json
import calendar
import urllib.request
from datetime import datetime, date
from playwright.sync_api import sync_playwright

# ==========================================
# 環境変数（GitHub Secretsから取得）
# ==========================================
LOGIN_URL = os.environ.get("MEGURO_BASE_URL", "MEGURO_BASE_URL")
USER_ID = os.environ.get("MEGURO_USER_ID", "MEGURO_USER_ID")
USER_PW = os.environ.get("MEGURO_USER_PW", "MEGURO_USER_PW")
SLACK_WEBHOOK_URL = os.environ.get("SLACK_WEBHOOK_URL", "SLACK_WEBHOOK_URL")
DRY_RUN = os.environ.get("DRY_RUN", "false").lower() == "true"  # trueなら申込確認の手前で停止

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


def send_slack(message: str):
    if not SLACK_WEBHOOK_URL:
        print(f"[Slack Mock] {message}")
        return
    req = urllib.request.Request(
        SLACK_WEBHOOK_URL,
        data=json.dumps({"text": message}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req) as res:
        print(f"Slack notified: {res.status}")


def get_next_month_first_day() -> str:
    today = date.today()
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
    時間帯別空き状況での最終優先順位 (時間枠優先度, 学校優先度) を返す。
    対象外は None。
    """
    dt = datetime.strptime(date_str, "%Y-%m-%d")
    wd = dt.weekday()
    is_hol = (date_str in HOLIDAYS) or (wd >= 5)

    m = re.search(r"(\d{1,2}):(\d{2})", start_time_str)
    if not m:
        return None
    time_val = int(m.group(1)) * 60 + int(m.group(2))

    is_afternoon = (12 * 60) <= time_val < (18 * 60)      # 12:00〜18:00未満 (12:00-15:00, 15:00-18:00)
    is_night = time_val >= (18 * 60)                       # 18:00以降 (土日祝18:00-21:00 / 平日18:30-21:00)

    time_rank = None
    if is_hol and is_afternoon:
        time_rank = 1  # 1. 土日祝の午後
    elif is_hol and is_night:
        time_rank = 2  # 2. 土日祝の夜
    elif wd == 2 and is_night:
        time_rank = 3  # 3. 水曜日の夜
    elif wd == 4 and is_night:
        time_rank = 4  # 4. 金曜日の夜
    elif wd in (0, 1, 3) and is_night:
        time_rank = 5  # 5. 月火木の夜

    if time_rank is None:
        return None

    return (time_rank, school_rank, date_str)


def main():
    if not USER_ID or not USER_PW:
        raise ValueError("MEGURO_USER_ID / MEGURO_USER_PW が設定されていません。")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport={"width": 1280, "height": 900})
        page = context.new_page()

        try:
            # ==========================================
            # 1. ログイン (WgR_Login)
            # ==========================================
            print("1. ログイン画面へアクセス")
            page.goto(LOGIN_URL, wait_until="networkidle")
            page.click('label[for="shukai"]')
            page.wait_for_selector('#userID', state="visible")
            page.fill('#userID', USER_ID)
            page.fill('#passWord', USER_PW)
            page.click('li.next.login a')
            page.wait_for_load_state("networkidle")

            if "WgR_Login" in page.url:
                raise Exception("ログイン失敗: ID/PW または画面遷移を確認してください。")
            print("ログイン成功")

            # ==========================================
            # 2. メニュー (WgR_ModeSelect) -> 学校施設
            # ==========================================
            print("2. 学校施設を選択")
            page.click('#category_14')
            page.wait_for_load_state("networkidle")

            # ==========================================
            # 3. 施設検索 (WgR_ShisetsuKensaku) -> 3校選択
            # ==========================================
            print("3. 対象3校を選択")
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
            print(f"4. 施設別空き状況を表示: {start_date} から1ヶ月")
            page.fill('#dpStartDate', start_date)
            page.click('label[for="radioPeriod1month"]')
            page.click('#btnHyoji')
            page.wait_for_load_state("networkidle")

            # 空き（○ or △）のチェックボックスを収集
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
                print(msg)
                send_slack(msg)
                return

            # 最大10件まで選択して次へ
            candidates.sort(key=lambda x: x[0])
            selected_days = candidates[:10]
            print(f"選択する日付セル: {len(selected_days)}件")
            for _, cb_id, d_str, s_name in selected_days:
                print(f"  - {s_name} {d_str}")
                page.click(f'label[for="{cb_id}"]')

            page.click('li.next a')
            page.wait_for_load_state("networkidle")

            # デバッグ用HTML保存（時間帯別画面の構造確認用）
            os.makedirs("debug", exist_ok=True)
            with open("debug/step5_jikan.html", "w", encoding="utf-8") as f:
                f.write(page.content())
            page.screenshot(path="debug/step5_jikan.png", full_page=True)

            # ==========================================
            # 5. 時間帯別空き状況（○の枠を優先度順に最大3コマ選択）
            # ==========================================
            print("5. 時間帯別空き状況を解析中...")
            slot_candidates = []

            # 各学校のセクション（.item）を走査
            items = page.locator('.item')
            for i in range(items.count()):
                item = items.nth(i)
                header_text = item.locator('h3').inner_text() if item.locator('h3').count() > 0 else ""

                school_rank = None
                school_name = header_text.strip()
                for info in TARGET_SCHOOLS.values():
                    if info["name"] in header_text:
                        school_rank = info["rank"]
                        school_name = info["name"]
                        break
                if school_rank is None:
                    continue

                # テーブル内の各チェックボックス（○の枠）を取得
                cbs = item.locator('input[type="checkbox"]')
                for j in range(cbs.count()):
                    cb = cbs.nth(j)
                    cb_id = cb.get_attribute("id")
                    if not cb_id:
                        continue
                    label_el = item.locator(f'label[for="{cb_id}"]')
                    if label_el.count() == 0:
                        continue
                    label_text = label_el.inner_text().strip()
                    if "○" not in label_text:
                        continue

                    # value や行テキストから日付・開始時間を推定
                    val = cb.get_attribute("value") or ""
                    tr_text = cb.locator('xpath=ancestor::tr[1]').inner_text()

                    date_match = re.search(r"(20\d{2})(\d{2})(\d{2})", val)
                    if date_match:
                        d_str = f"{date_match.group(1)}-{date_match.group(2)}-{date_match.group(3)}"
                    else:
                        # テキストから "2027年1月5日" 等を抽出するフォールバック
                        dm2 = re.search(r"(20\d{2})[年/](\d{1,2})[月/](\d{1,2})", tr_text)
                        d_str = f"{dm2.group(1)}-{int(dm2.group(2)):02d}-{int(dm2.group(3)):02d}" if dm2 else None

                    # 時間枠は列ヘッダーまたはlabelテキストから取得
                    time_match = re.search(r"(\d{1,2}:\d{2})", label_text) or re.search(r"(\d{1,2}:\d{2})", val)
                    if not time_match:
                        # thヘッダーからの推定
                        td_idx = cb.locator('xpath=ancestor::td[1]').evaluate("el => el.cellIndex")
                        th_text = item.locator('table thead tr th').nth(td_idx).inner_text() if item.locator('table thead tr th').count() > td_idx else ""
                        time_match = re.search(r"(\d{1,2}:\d{2})", th_text)

                    if d_str and time_match:
                        t_str = time_match.group(1)
                        score = get_slot_priority(school_rank, d_str, t_str)
                        if score is not None:
                            slot_candidates.append((score, cb_id, school_name, d_str, t_str))

            if not slot_candidates:
                msg = "ℹ️ 対象時間帯の優先順位に合致する空き枠（○）はありませんでした。"
                print(msg)
                send_slack(msg)
                return

            slot_candidates.sort(key=lambda x: x[0])
            chosen_slots = slot_candidates[:MAX_SLOTS_PER_RUN]
            chosen_summary = "\n".join([f"・{s[2]} {s[3]} {s[4]}〜" for s in chosen_slots])
            print(f"予約対象として選択:\n{chosen_summary}")

            for _, cb_id, _, _, _ in chosen_slots:
                page.click(f'label[for="{cb_id}"]')

            page.click('li.next a')
            page.wait_for_load_state("networkidle")

            # デバッグ用保存（詳細申請画面）
            with open("debug/step6_shosai.html", "w", encoding="utf-8") as f:
                f.write(page.content())
            page.screenshot(path="debug/step6_shosai.png", full_page=True)

            # ==========================================
            # 6. 詳細申請画面
            #    - 利用目的: バドミントン
            #    - 人数: 12
            #    - 複数同様設定: ON（複数選択時）
            # ==========================================
            print("6. 詳細申請を入力")
            # 利用目的（select または input）
            purpose_select = page.locator('select').filter(has_text=PURPOSE_TEXT)
            if purpose_select.count() > 0:
                purpose_select.first.select_option(label=PURPOSE_TEXT)
            else:
                purpose_input = page.locator('input[type="text"][name*="Mokuteki"], input[type="text"][id*="mokuteki"]')
                if purpose_input.count() > 0:
                    purpose_input.first.fill(PURPOSE_TEXT)

            # 人数入力
            ninzu_input = page.locator('input[name*="Ninzu"], input[id*="ninzu"], input[name*="ninzu"]')
            if ninzu_input.count() > 0:
                ninzu_input.first.fill(NUM_PEOPLE)

            # 複数同様設定チェックボックス
            if len(chosen_slots) > 1:
                same_cb = page.locator('label:has-text("複数同様"), label:has-text("同じ設定")')
                if same_cb.count() > 0:
                    same_cb.first.click()

            page.click('li.next a')
            page.wait_for_load_state("networkidle")

            # デバッグ用保存（申込確認画面）
            with open("debug/step7_kakunin.html", "w", encoding="utf-8") as f:
                f.write(page.content())
            page.screenshot(path="debug/step7_kakunin.png", full_page=True)

            if DRY_RUN:
                msg = f"🧪 *DRY_RUN完了*（予約確定は押していません）\n{chosen_summary}"
                print(msg)
                send_slack(msg)
                return

            # ==========================================
            # 7. 申込確認 -> 予約確定
            # ==========================================
            print("7. 予約を確定")
            page.click('li.next a')
            page.wait_for_load_state("networkidle")

            with open("debug/step8_kanryo.html", "w", encoding="utf-8") as f:
                f.write(page.content())

            msg = f"✅ *施設予約完了*\n{chosen_summary}"
            print(msg)
            send_slack(msg)

        except Exception as e:
            err_msg = f"⚠️ *予約スクリプトエラー*\n{str(e)}"
            print(err_msg)
            try:
                os.makedirs("debug", exist_ok=True)
                page.screenshot(path="debug/error.png", full_page=True)
            except Exception:
                pass
            send_slack(err_msg)
            raise
        finally:
            browser.close()


if __name__ == "__main__":
    main()
