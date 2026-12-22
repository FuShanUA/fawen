import asyncio
import glob
import json
import os
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import qrcode

from bilibili_api.utils.network import get_buvid

SKILL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ASSETS_DIR = os.path.join(SKILL_DIR, "assets")
COOKIES_FILE = os.path.join(ASSETS_DIR, "cookies.json")
QR_GENERATE_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/generate"
QR_POLL_URL = "https://passport.bilibili.com/x/passport-login/web/qrcode/poll"
QR_LOGIN_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.bilibili.com/",
}


def _load_previous_buvids():
    try:
        with open(COOKIES_FILE, "r", encoding="utf-8") as handle:
            cookies = json.load(handle)
        return {
            name: cookies.get(name)
            for name in ("buvid3", "buvid4")
            if cookies.get(name)
        }
    except (OSError, ValueError):
        return {}


def _parse_set_cookie_headers(headers):
    cookies = {}
    for header in headers.get_list("set-cookie"):
        pair = header.split(";", 1)[0]
        if "=" not in pair:
            continue
        name, value = pair.split("=", 1)
        if value:
            cookies[name.strip()] = value.strip()
    return cookies


def _cookies_from_client(client):
    cookies = {}
    for cookie in client.cookies.jar:
        if cookie.value:
            cookies[cookie.name] = cookie.value
    return cookies


def _cookies_from_url(url):
    query = parse_qs(urlsplit(url).query)
    return {
        name: query[name][0]
        for name in ("SESSDATA", "bili_jct", "DedeUserID", "buvid3", "buvid4")
        if query.get(name)
    }


def _merge_cookies(*cookie_dicts):
    cookies = {}
    for source in cookie_dicts:
        cookies.update({name: value for name, value in source.items() if value})
    return cookies


async def _get_missing_buvids(cookies):
    if cookies.get("buvid3") and cookies.get("buvid4"):
        return
    try:
        buvid3, buvid4 = await get_buvid()
    except Exception:
        return
    cookies.setdefault("buvid3", buvid3)
    cookies.setdefault("buvid4", buvid4)


async def _exchange_login_url(client, login_url):
    if not login_url:
        return {}
    response = await client.get(login_url)
    return _merge_cookies(
        _parse_set_cookie_headers(response.headers),
        _cookies_from_client(client),
    )


async def _generate_qrcode(client):
    response = await client.get(
        QR_GENERATE_URL,
        params={"source": "main-fe-header"},
    )
    payload = response.json()
    if payload.get("code") != 0:
        raise RuntimeError(f"生成二维码失败: {payload.get('message') or payload.get('code')}")

    data = payload.get("data") or {}
    qr_url = data.get("url", "")
    qrcode_key = data.get("qrcode_key", "")
    if not qr_url or not qrcode_key:
        raise RuntimeError("生成二维码失败: 响应缺少 url 或 qrcode_key")
    return qr_url, qrcode_key


async def _poll_qrcode(client, qrcode_key):
    response = await client.get(
        QR_POLL_URL,
        params={"qrcode_key": qrcode_key, "source": "main-fe-header"},
    )
    payload = response.json()
    if payload.get("code") != 0:
        raise RuntimeError(f"二维码状态查询失败: {payload.get('message') or payload.get('code')}")

    data = payload.get("data") or {}
    code = data.get("code")
    if code == 86101:
        return "scan", None, data
    if code == 86090:
        return "confirm", None, data
    if code == 86038:
        return "timeout", None, data
    if code != 0:
        return "timeout", None, data

    login_url = data.get("url", "")
    cookies = _merge_cookies(
        _parse_set_cookie_headers(response.headers),
        _cookies_from_client(client),
        _cookies_from_url(login_url),
    )
    if not cookies.get("SESSDATA") or not cookies.get("bili_jct"):
        cookies.update(await _exchange_login_url(client, login_url))
    cookies["ac_time_value"] = data.get("refresh_token", "")
    return "done", cookies, data

async def main():
    print("正在获取登录二维码...")
    previous_buvids = _load_previous_buvids()
    for stale_path in glob.glob(os.path.join(ASSETS_DIR, "qrcode*.png")):
        try:
            os.remove(stale_path)
        except OSError:
            pass
    img_path = os.path.join(ASSETS_DIR, f"qrcode-{int(time.time() * 1000)}.png")

    async with httpx.AsyncClient(
        headers=QR_LOGIN_HEADERS,
        timeout=30,
        follow_redirects=True,
    ) as client:
        qr_url, qrcode_key = await _generate_qrcode(client)

        qr = qrcode.QRCode(border=2)
        qr.add_data(qr_url)
        img = qr.make_image(fill_color="black", back_color="white")
        os.makedirs(ASSETS_DIR, exist_ok=True)
        img.save(img_path)

        print("\n" + "=" * 60)
        print(f"二维码图片已生成: {img_path}")
        print("请用 Bilibili App 扫码登录。")
        print(f"或点击此链接确认: {qr_url}")
        print("=" * 60)
        print("\n正在等待确认...")

        last_state = None
        while True:
            try:
                state, cookies, _ = await _poll_qrcode(client, qrcode_key)
            except (httpx.HTTPError, ValueError) as exc:
                print(f">>> [状态] 查询失败，将继续重试: {type(exc).__name__}")
                await asyncio.sleep(2)
                continue

            if state == last_state:
                await asyncio.sleep(2)
                continue
            last_state = state

            if state == "scan":
                print(">>> [状态] 等待扫码...")
            elif state == "confirm":
                print(">>> [状态] 已扫码，请在手机上确认。")
            elif state == "done":
                cookies.update(previous_buvids)
                await _get_missing_buvids(cookies)

                missing = [
                    name
                    for name in ("SESSDATA", "bili_jct", "buvid3")
                    if not cookies.get(name)
                ]
                if missing:
                    print(f">>> 登录失败：未获取到 {', '.join(missing)}，请重新运行脚本。")
                    return

                saved_cookies = {
                    name: cookies[name]
                    for name in ("SESSDATA", "bili_jct", "buvid3", "buvid4")
                    if cookies.get(name)
                }
                if cookies.get("ac_time_value"):
                    saved_cookies["ac_time_value"] = cookies["ac_time_value"]

                os.makedirs(ASSETS_DIR, exist_ok=True)
                with open(COOKIES_FILE, "w", encoding="utf-8") as handle:
                    json.dump(saved_cookies, handle, indent=2)

                print("\n>>> 登录成功！")
                print(f"Cookie 已保存至: {COOKIES_FILE}")
                print(
                    "Cookie 字段: "
                    + ", ".join(f"{name}({len(str(value))})" for name, value in saved_cookies.items())
                )
                if os.path.exists(img_path):
                    os.remove(img_path)
                return
            elif state == "timeout":
                print("\n>>> 超时，请重新运行脚本。")
                return

            await asyncio.sleep(2)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n已取消。")
