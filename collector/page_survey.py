"""页面勘察：带登录态打开抖店后台，人工点击罗盘页面，脚本在后台录下接口返回。

运行：uv run python -m collector.page_survey
录到的内容在 data/survey/<时间>/：
  index.jsonl   每个接口一行（序号、所在页面、请求方式、地址、请求参数）
  0001.json ... 各接口返回的原始内容
  page_N.html / page_N.png   结束时每个标签页的页面内容和截图
"""

import asyncio
import json
from datetime import datetime

from playwright.async_api import async_playwright

from collector.common import AUTH_PATH, BASE_URL, CONTEXT_OPTIONS, LAUNCH_OPTIONS, ROOT


async def main():
    out_dir = ROOT / "data" / "survey" / datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir.mkdir(parents=True)
    index = (out_dir / "index.jsonl").open("w", encoding="utf-8")
    seq = 0

    async def record(response):
        nonlocal seq
        if "json" not in response.headers.get("content-type", ""):
            return
        try:
            body = await response.text()
        except Exception:
            return  # 页面跳转后拿不到返回内容，属正常情况
        seq += 1
        n = seq
        (out_dir / f"{n:04d}.json").write_text(body, encoding="utf-8")
        request = response.request
        index.write(
            json.dumps(
                {
                    "seq": n,
                    "page_url": response.frame.page.url,
                    "status": response.status,
                    "method": request.method,
                    "url": response.url,
                    "post_data": request.post_data,
                },
                ensure_ascii=False,
            )
            + "\n"
        )
        index.flush()

    async with async_playwright() as p:
        browser = await p.chromium.launch(**LAUNCH_OPTIONS)
        context = await browser.new_context(storage_state=AUTH_PATH, **CONTEXT_OPTIONS)
        context.on("response", record)
        page = await context.new_page()
        await page.goto(BASE_URL)
        print(f"打开后的地址：{page.url}（如果是登录页，说明登录态没生效）")
        await asyncio.to_thread(
            input,
            "请在浏览器里依次操作：电商罗盘 → 市场 → 市场排行 → 商品榜，"
            "选女装类目、切换昨日/近7日、翻页或滚动到底。全部点完后回到这里按回车：",
        )
        for i, pg in enumerate(context.pages, 1):
            (out_dir / f"page_{i}.html").write_text(await pg.content(), encoding="utf-8")
            await pg.screenshot(path=out_dir / f"page_{i}.png", full_page=True)
            print(f"标签页 {i}：{pg.url}")
        await browser.close()
    index.close()
    print(f"共录到 {seq} 个接口返回，保存在：{out_dir}")


if __name__ == "__main__":
    asyncio.run(main())
