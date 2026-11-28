#!/usr/bin/env python3
"""飞书链接预览长连接服务

飞书个人签名里放一个链接，同事每次看到它，飞书就经长连接回调本服务
（url.preview.get），返回实时用量数字作为预览文本。链接指向哪里无所谓，
回调不看网址；要让飞书为这个链接生成预览，得在飞书开放平台的应用里配好
「链接预览」规则。凭证放在同目录的 .env 里（LARK_APP_ID、LARK_APP_SECRET，
样例见 .env.example）。
数据复用 server.py 的采集逻辑（60 秒缓存），3 秒响应要求内绰绰有余。
"""
import os
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

# 加载 .env（凭证只放本机，不进 git）。没配签名卡的人没有这个文件
env_file = BASE / ".env"
for line in env_file.read_text().splitlines() if env_file.exists() else []:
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
    if not (os.environ.get("LARK_APP_ID") and os.environ.get("LARK_APP_SECRET")):
        # 没填凭证就带着提示退出。launchd 隔十秒还会再拉一次，原因在日志里看得到
        sys.exit("请先在 .env 里填好 LARK_APP_ID 和 LARK_APP_SECRET（样例见 .env.example）")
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
