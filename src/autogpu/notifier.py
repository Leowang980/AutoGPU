"""本地桌面通知、终端响铃与可选 Webhook 推送。"""

from __future__ import annotations

import asyncio
import platform
import subprocess
import sys

import httpx


def terminal_bell() -> None:
    """触发终端响铃。"""
    try:
        sys.stdout.write("\a")
        sys.stdout.flush()
    except Exception:
        pass


def desktop_notify(title: str, message: str) -> None:
    """在 macOS 上弹出系统通知（失败时静默忽略）。"""
    if platform.system() != "Darwin":
        return
    safe_title = title.replace("\\", "\\\\").replace('"', '\\"')
    safe_msg = message.replace("\\", "\\\\").replace('"', '\\"')
    script = f'display notification "{safe_msg}" with title "{safe_title}" sound name "Glass"'
    try:
        subprocess.Popen(
            ["osascript", "-e", script],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        pass


async def send_webhook(webhook_url: str, title: str, message: str) -> None:
    """向飞书/钉钉/通用 JSON Webhook 发送通知。"""
    url = webhook_url.strip()
    if not url:
        return
    payload: dict
    if "feishu.cn" in url or "larksuite.com" in url:
        payload = {"msg_type": "text", "content": {"text": f"{title}\n{message}"}}
    elif "dingtalk.com" in url:
        payload = {"msgtype": "text", "text": {"content": f"{title}\n{message}"}}
    else:
        payload = {"title": title, "message": message}
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            await client.post(url, json=payload)
    except Exception:
        pass


async def notify_all(title: str, message: str, webhook_url: str = "") -> None:
    """统一发送响铃 + 桌面通知 + 可选 Webhook。"""
    terminal_bell()
    desktop_notify(title, message)
    if webhook_url.strip():
        await asyncio.shield(send_webhook(webhook_url, title, message))
