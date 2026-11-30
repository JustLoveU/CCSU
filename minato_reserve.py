#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
import re
import argparse
from datetime import datetime, timedelta, timezone

import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv

load_dotenv()

JST = timezone(timedelta(hours=9))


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
    print(f"[{ts}] {msg}")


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
        log("× playwright がインストールされていません（`pip install playwright && playwright install chromium`）。")
        return False

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/124.0.0.0 Safari/537.36"
            )
        )
        page = context.new_page()
        page.set_default_timeout(15000)

        try:
            page.goto(INDEX_URL, wait_until="domcontentloaded")
            page.wait_for_timeout(1000)

            login_trigger = page.locator(
                "a, button, input[type='button'], input[type='submit']"
            ).filter(has_text=re.compile(r"ログイン")).first
            if login_trigger.count() > 0:
                login_trigger.click()
                page.wait_for_load_state("domcontentloaded")
                page.wait_for_timeout(1000)

            id_input = page.locator(
                "input[name='userId'], input[id*='userId'], input[type='text']"
            ).first
            pw_input = page.locator("input[name='password'], input[type='password']").first

            id_input.fill(USER_ID)
            pw_input.fill(PASSWORD)

            # reCAPTCHA等のトークン生成完了を待機
            page.wait_for_timeout(1500)

            submit_btn = page.locator(
                "button:has-text('ログイン'), input[type='submit'][value*='ログイン'], "
                "input[type='button'][value*='ログイン'], a:has-text('ログイン')"
            ).first
            submit_btn.click()

            page.wait_for_load_state("domcontentloaded")
            page.wait_for_timeout(1500)

            title = page.title()
            body_text = page.locator("body").inner_text()
            log(f"応答タイトル: {title}")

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
        default=(clean_env("LOGIN_MODE").lower() or "requests"),
    )
    args = parser.parse_known_args()[0]

    if not BASE_URL or not USER_ID or not PASSWORD:
        log("【エラー】MINATO_BASE_URL / RSV_USER_ID / RSV_PASSWORD が不足しています。")
        return

    if args.mode == "playwright":
        ok = test_login_playwright()
    else:
        ok = test_login_requests()

    send_slack(
        f"{'✅' if ok else '⚠️'} *【港区 ログインテスト ({args.mode})】*\n"
        f"• *結果*: {'成功' if ok else '失敗'}\n"
        f"• *時刻*: {datetime.now(JST).strftime('%Y-%m-%d %H:%M:%S')}"
    )


if __name__ == "__main__":
    main()
