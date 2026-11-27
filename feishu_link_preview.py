#!/usr/bin/env python3
"""飞书链接预览长连接服务

签名里放 https://glm-usage-i2u3.zai.site 后，同事每次看到该链接，
飞书经长连接回调本服务（url.preview.get），返回实时用量数字作为预览文本。
数据复用 server.py 的采集逻辑（60 秒缓存），3 秒响应要求内绰绰有余。
"""
import os
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

# 加载 .env（凭证只存本机）
for line in (BASE / ".env").read_text().splitlines():
    line = line.strip()
    if line and not line.startswith("#") and "=" in line:
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip())

import lark_oapi as lark  # noqa: E402
from lark_oapi.event.callback.model.p2_url_preview_get import (  # noqa: E402
    P2URLPreviewGet,
    P2URLPreviewGetResponse,
    URLPreviewGetInline,
)

from server import fmt_tokens, get_data  # noqa: E402  复用数据采集（SQLite + Codex、Claude Code 会话 + git，60s 缓存）


def on_url_preview(data: P2URLPreviewGet) -> P2URLPreviewGetResponse:
    try:
        d = get_data()
        title = (
            f"Last 7 days: {fmt_tokens(d['week']['total_m'])} tokens"
            f" · code +{d['week']['add']:,}/-{d['week']['del']:,} lines"
        )
    except Exception as e:  # noqa: BLE001
        title = f"Usage service unavailable ({type(e).__name__})"
    try:
        viewer = (data.event.operator.open_id if data.event and data.event.operator else None)
        url = (data.event.context.url if data.event and data.event.context else None)
        print(f"[回调] 查看者={viewer} url={url} -> {title}", flush=True)
    except Exception:  # noqa: BLE001
        pass
    resp = P2URLPreviewGetResponse()
    resp.inline = URLPreviewGetInline()
    resp.inline.i18n_title = {"zh_cn": title, "en_us": title}
    return resp


def main() -> None:
    handler = (
        lark.EventDispatcherHandler.builder("", "")
        .register_p2_url_preview_get(on_url_preview)
        .build()
    )
    client = lark.ws.Client(
        os.environ["LARK_APP_ID"],
        os.environ["LARK_APP_SECRET"],
        event_handler=handler,
        log_level=lark.LogLevel.INFO,
    )
    print("starting feishu link-preview long connection...", flush=True)
    client.start()  # 阻塞运行，SDK 自带断线重连


if __name__ == "__main__":
    main()
