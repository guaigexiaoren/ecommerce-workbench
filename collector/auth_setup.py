"""首次登录：弹出浏览器，人工扫码，导出登录态到 state/douyin_auth.json。

运行：uv run python -m collector.auth_setup
"""

import asyncio

from playwright.async_api import async_playwright

from collector.common import AUTH_PATH, BASE_URL, CONTEXT_OPTIONS, LAUNCH_OPTIONS


async def main():
    AUTH_PATH.parent.mkdir(exist_ok=True)
    async with async_playwright() as p:
        browser = await p.chromium.launch(**LAUNCH_OPTIONS)
        context = await browser.new_context(**CONTEXT_OPTIONS)
        page = await context.new_page()
        await page.goto(BASE_URL)
        await asyncio.to_thread(
            input, "请在弹出的浏览器里用子账号登录，看到抖店后台首页后，回到这里按回车："
        )
        await context.storage_state(path=AUTH_PATH)
        await browser.close()
    AUTH_PATH.chmod(0o600)
    print(f"登录态已保存：{AUTH_PATH}（等同账号密码，不要外传）")


if __name__ == "__main__":
    asyncio.run(main())
