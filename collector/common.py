from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
AUTH_PATH = ROOT / "state" / "douyin_auth.json"
BASE_URL = "https://fxg.jinritemai.com"

# 登录和采集必须用同一套浏览器参数，否则登录态容易失效
LAUNCH_OPTIONS = {
    "channel": "chrome",  # 用本机已装的 Chrome
    "headless": False,
    "args": ["--disable-blink-features=AutomationControlled"],
}
CONTEXT_OPTIONS = {
    "locale": "zh-CN",
    "viewport": {"width": 1440, "height": 900},
}
