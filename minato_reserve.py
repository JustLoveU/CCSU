#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
import re
import argparse
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

load_dotenv()

JST = timezone(timedelta(hours=9))
OUTPUT_DIR = Path("output")
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)


def clean_env(key: str, default: str = "") -> str:
    return os.getenv(key, default).strip().strip('"').strip("'").strip()


def extract_clean_url(raw_val: str) -> str:
    val = raw_val.strip().strip('"').strip("'").strip()
    m = re.search(r'https?://[^\s\]\)\>"\']+', val)
    return m.group(0).rstrip("/") if m else val.rstrip("/")


BASE_URL = extract_clean_url(clean_env("MINATO_BASE_URL"))
INDEX_URL = f"{BASE_URL}/index.jsp"
LOGIN_PAGE_URL = f"{BASE_URL}/rsvWTransUserLoginAction.do"
LOGIN_URL = f"{BASE_URL}/rsvWUserAttestationLoginAction.do"

USER_ID = clean_env("RSV_USER_ID") or clean_env("MINATO_USER_ID")
PASSWORD = clean_env("RSV_PASSWORD") or clean_env("MINATO_PASSWORD")
SLACK_WEBHOOK_URL = extract_clean_url(
    clean_env("SLACK_WEBHOOK_URL") or clean_env("TLSLACK_WEBHOOK_URL")
)


def log(msg: str):
    ts = datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] {msg}"
    print(line)
    with open(OUTPUT_DIR / "execution.log", "a", encoding="utf-8") as f:
        f.write(line + "\n")


def send_slack(text: str):
    if not SLACK_WEBHOOK_URL:
        return
    try:
        requests.post(SLACK_WEBHOOK_URL, json={"text": text[:3900]}, timeout=10)
    except Exception as e:
        log(f"Slack通知エラー: {e}")


def test_login_requests() -> bool:
    log("=== [requests方式] ログインテスト開始 ===")
    session = requests.Session()
    session.headers.update({
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        )
    })

    session.get(INDEX_URL, timeout=10)
    r_page = session.post(LOGIN_PAGE_URL, data={"displayNo": "pawab2000"}, timeout=10)
    r_page.encoding = "cp932"

    soup = BeautifulSoup(r_page.text, "html.parser")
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

    soup_auth = BeautifulSoup(r_auth.text, "html.parser")
    title = soup_auth.title.get_text(" ", strip=True) if soup_auth.title else ""
    body_text = soup_auth.get_text(" ", strip=True)

    log(f"応答タイトル: {title}")
    if "ログアウト" in body_text:
        log("★ [requests方式] ログイン成功！")
        return True

    log("× [requests方式] ログイン失敗（『ログアウト』表示なし）。")
    return False


def test_login_playwright() -> bool:
    log("=== [playwright方式] ログインテスト開始 ===")
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        log("× playwright がインストールされていません。")
        return False

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            viewport={"width": 1280, "height": 800},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            ),
        )
        page = context.new_page()
        page.set_default_timeout(15000)

        try:
            log(f"トップ画面へアクセス: {INDEX_URL}")
            page.goto(INDEX_URL, wait_until="domcontentloaded")
            page.wait_for_timeout(1200)
            log(f"初期URL={page.url} / タイトル={page.title()}")

            # すでに userId 入力欄がなければ、ログイン画面へ遷移する要素を探す
            if page.locator("input[name='userId']").count() == 0:
                login_candidates = page.locator(
                    "a, button, input[type='button'], input[type='submit']"
                ).filter(has_text=re.compile(r"ログイン"))
                count = login_candidates.count()
                log(f"ログイン遷移候補数: {count}")
                for i in range(count):
                    el = login_candidates.nth(i)
                    if el.is_visible():
                        txt = re.sub(r"\s+", " ", (el.inner_text() or el.get_attribute("value") or "")).strip()
                        log(f"ログイン遷移要素をクリック: index={i}, text={txt!r}")
                        el.click()
                        page.wait_for_load_state("domcontentloaded")
                        page.wait_for_timeout(1200)
                        break

            log(f"ログイン画面URL={page.url} / タイトル={page.title()}")

            # フォーム要素をログ出力（デバッグ用）
            inputs_info = page.evaluate(
                """() => Array.from(document.querySelectorAll('input')).map(el => ({
                    name: el.name || '',
                    id: el.id || '',
                    type: el.type || '',
                    visible: !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
                }))"""
            )
            log(f"検出されたinput一覧: {inputs_info}")

            page.screenshot(path=str(OUTPUT_DIR / "pw_before_login.png"), full_page=True)

            id_locator = page.locator("input[name='userId'], input[id*='userId']").first
            pw_locator = page.locator("input[name='password'], input[type='password']").first

            if id_locator.count() == 0 or pw_locator.count() == 0:
                log("× IDまたはパスワードの入力欄が見つかりません。")
                (OUTPUT_DIR / "pw_no_form.html").write_text(page.content(), encoding="utf-8")
                return False

            id_locator.fill(USER_ID)
            pw_locator.fill(PASSWORD)

            # reCAPTCHA等のトークン生成や入力イベント反映を待機
            page.wait_for_timeout(2000)

            # ログイン確定ボタンを探してクリック
            clicked = False
            btn_selectors = [
                "button:has-text('ログイン')",
                "input[type='submit'][value*='ログイン']",
                "input[type='button'][value*='ログイン']",
                "a:has-text('ログイン')",
                "[onclick*='Login'], [onclick*='login']",
            ]
            for sel in btn_selectors:
                loc = page.locator(sel)
                for i in range(loc.count()):
                    cand = loc.nth(i)
                    if cand.is_visible():
                        label = re.sub(r"\s+", " ", (cand.inner_text() or cand.get_attribute("value") or "")).strip()
                        log(f"送信ボタンをクリック: selector={sel}, label={label!r}")
                        cand.click()
                        clicked = True
                        break
                if clicked:
                    break

            if not clicked:
                log("× ログイン送信ボタンが見つかりませんでした。Enterキー送信を試行します。")
                pw_locator.press("Enter")

            try:
                page.wait_for_load_state("networkidle", timeout=8000)
            except Exception:
                pass
            page.wait_for_timeout(1500)

            title = page.title()
            body_text = re.sub(r"\s+", " ", page.locator("body").inner_text()).strip()
            log(f"送信後URL={page.url} / タイトル={title}")
            log(f"画面テキスト抜粋: {body_text[:250]}")

            page.screenshot(path=str(OUTPUT_DIR / "pw_after_login.png"), full_page=True)
            (OUTPUT_DIR / "pw_after_login.html").write_text(page.content(), encoding="utf-8")

            if "ログアウト" in body_text:
                log("★ [playwright方式] ログイン成功！")
                return True

            log("× [playwright方式] ログイン失敗（『ログアウト』表示なし）。")
            return False

        finally:
            browser.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--mode",
        choices=["requests", "playwright"],
        default=(clean_env("LOGIN_MODE").lower() or "playwright"),
    )
    args = parser.parse_known_args()[0]

    if not BASE_URL or not USER_ID or not PASSWORD:
        log("【エラー】MINATO_BASE_URL / RSV_USER_ID / RSV_PASSWORD が不足しています。")
        return

    ok = test_login_playwright() if args.mode == "playwright" else test_login_requests()

    send_slack(
        f"{'✅' if ok else '⚠️'} *【港区 ログインテスト ({args.mode})】*\n"
        f"• *結果*: {'成功' if ok else '失敗'}\n"
        f"• *時刻*: {datetime.now(JST).strftime('%Y-%m-%d %H:%M:%S')}"
    )


if __name__ == "__main__":
    main()
