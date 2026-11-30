import argparse
import os
import sys
import traceback
from datetime import datetime
from pathlib import Path
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

OUTPUT_DIR = Path("output")
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

BASE_URL = os.environ.get("MINATO_BASE_URL") or "https://web101.rsv.ws-scs.jp/web/index.jsp"
LOGIN_URL = "https://web101.rsv.ws-scs.jp/web/rsvWTransUserLoginAction.do"

USER_ID = os.environ.get("RSV_USER_ID")
PASSWORD = os.environ.get("RSV_PASSWORD")


def save_debug_artifacts(page, prefix: str):
    """現在の画面のスクリーンショットとHTMLソースを output/ に保存する"""
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    png_path = OUTPUT_DIR / f"{prefix}_{timestamp}.png"
    html_path = OUTPUT_DIR / f"{prefix}_{timestamp}.html"
    try:
        page.screenshot(path=str(png_path), full_page=True)
        html_path.write_text(page.content(), encoding="utf-8")
        print(f"[DEBUG] 保存完了: {png_path}, {html_path}")
    except Exception as e:
        print(f"[DEBUG] デバッグ情報の保存に失敗しました: {e}")


def run_playwright():
    if not USER_ID or not PASSWORD:
        print("[ERROR] 環境変数 RSV_USER_ID または RSV_PASSWORD が設定されていません。")
        sys.exit(1)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            viewport={"width": 1280, "height": 800},
            locale="ja-JP",
            timezone_id="Asia/Tokyo",
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/128.0.0.0 Safari/537.36"
            ),
        )
        page = context.new_page()

        try:
            # 1. トップページ(index.jsp)からログイン画面へ遷移（最初から確実なルートを通る）
            print(f"[INFO] トップページへアクセス中: {BASE_URL}")
            page.goto(BASE_URL, wait_until="networkidle", timeout=30000)

            if page.locator("#userId").count() == 0:
                print("[INFO] ログイン画面へ遷移中...")
                page.locator('a:has-text("ログイン"), button:has-text("ログイン")').first.click()
                page.wait_for_load_state("networkidle")

            # 2. IDとパスワードの入力（前後の空白・改行を念のため除去）
            print("[INFO] 利用者番号とパスワードを入力中...")
            page.locator("#userId").fill(USER_ID.strip())
            page.locator("#password").fill(PASSWORD.strip())

            # 3. 同意チェックボックスにチェックを入れる
            checkboxes = page.locator('input[type="checkbox"]')
            count = checkboxes.count()
            print(f"[INFO] 画面内のチェックボックス検出数: {count}")
            for i in range(count):
                cb = checkboxes.nth(i)
                if cb.is_visible() and not cb.is_checked():
                    print(f"[INFO] チェックボックス ({i}) にチェックを入れます...")
                    # ラベル等に隠れている場合も考慮し force=True で確実にチェック
                    cb.check(force=True)

            # 送信直前の状態を保存（チェックが入ったか確認用）
            save_debug_artifacts(page, "01_before_login")

            # 4. ログインボタン（#btn-go）のクリック
            print("[INFO] ログインボタンをクリック中...")
            with page.expect_navigation(wait_until="networkidle", timeout=30000):
                page.locator("#btn-go").click()

            # 5. ログイン後の状態確認
            save_debug_artifacts(page, "02_after_login")
            print(f"[INFO] 遷移後のURL: {page.url}")
            print(f"[INFO] ページタイトル: {page.title()}")

            body_text = page.locator("body").inner_text()
            if "ログアウト" in body_text or "マイページ" in body_text or "予約申込" in body_text:
                print("[SUCCESS] ログインに成功しました！")
            elif "エラー" in body_text or "正しくありません" in body_text or page.locator("#userId").count() > 0:
                print("[ERROR] ログインに失敗しました。output/ のスクリーンショットを確認してください。")
                sys.exit(1)
            else:
                print("[WARN] ログイン後の画面判定が不明確です。output/ のスクリーンショットを確認してください。")

        except PlaywrightTimeoutError as e:
            print(f"[ERROR] タイムアウトが発生しました: {e}")
            save_debug_artifacts(page, "99_timeout_error")
            sys.exit(1)
        except Exception as e:
            print(f"[ERROR] 予期せぬエラーが発生しました: {e}")
            traceback.print_exc()
            save_debug_artifacts(page, "99_unexpected_error")
            sys.exit(1)
        finally:
            browser.close()


def main():
    parser = argparse.ArgumentParser(description="港区施設予約システム 自動化スクリプト")
    parser.add_argument(
        "--mode",
        type=str,
        default="playwright",
        choices=["playwright"],
        help="実行モード",
    )
    args = parser.parse_args()

    if args.mode == "playwright":
        run_playwright()


if __name__ == "__main__":
    main()
