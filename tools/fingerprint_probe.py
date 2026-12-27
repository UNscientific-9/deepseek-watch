"""DeepSeek API 模型指纹速查（单文件、纯本地）。

用法：
    python tools/fingerprint_probe.py

按提示输入 API Key（输入不回显；也可先设置 DEEPSEEK_API_KEY 环境变量）。对
deepseek-flash、deepseek-v4-pro 各发一次最小请求（消息 "hi"，max_tokens=1），
直接打印返回的 system_fingerprint。

可以原样发给别人使用：文件里不含任何个人信息；除调用 DeepSeek 官方接口外，
不向任何地方发送数据，也没有上传、统计或写盘代码。
"""

from __future__ import annotations

import getpass
import json
import os
import sys
import traceback
import urllib.error
import urllib.request

API_URL = "https://api.deepseek.com/chat/completions"
MODELS = ("deepseek-flash", "deepseek-v4-pro")
TIMEOUT_SECONDS = 20


def read_api_key() -> str:
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if key:
        return key
    return getpass.getpass("请输入 DeepSeek API Key（输入不回显），粘贴后按回车：").strip()


def probe(model: str, api_key: str) -> str:
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 1,
        "stream": False,
    }
    request = urllib.request.Request(
        API_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
        data = json.loads(response.read().decode("utf-8"))
    return str(data.get("system_fingerprint") or "")


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    print("DeepSeek API 模型指纹速查（单文件、纯本地）")
    print("说明：只在本机运行，不向第三方上传；API Key 只发给 DeepSeek 官方接口，不保存、不打印。")
    try:
        api_key = read_api_key()
    except (EOFError, KeyboardInterrupt):
        print("没输入 API Key，已退出。")
        return 1
    if not api_key:
        print("没输入 API Key，已退出。")
        return 1
    failed = 0
    for model in MODELS:
        print(f"正在请求 {model} ...", flush=True)
        try:
            fingerprint = probe(model, api_key)
        except urllib.error.HTTPError as exc:
            failed += 1
            print(f"{model}: HTTP {exc.code} {exc.read().decode('utf-8', 'replace')[:200]}", flush=True)
            continue
        except Exception as exc:
            failed += 1
            print(f"{model}: 请求失败：{exc}", flush=True)
            continue
        if not fingerprint:
            failed += 1
        print(f"{model}: system_fingerprint（模型指纹） = {fingerprint or '(响应里没有这个字段)'}", flush=True)
    print("\n说明：system_fingerprint 是 DeepSeek API 返回的模型指纹，不是账号信息。")
    return 1 if failed else 0


if __name__ == "__main__":
    try:
        code = main()
    except Exception:
        traceback.print_exc()
        code = 1
    try:
        input("按回车退出...")
    except (EOFError, KeyboardInterrupt):
        pass
    raise SystemExit(code)
