import argparse
import logging
import os
import secrets
import sys
from pathlib import Path

import uvicorn

from . import server, web
from .runtime import Runtime
from .settings import SettingsFile
from .store import Store

log = logging.getLogger("mailhub")


def serve(settings: SettingsFile, args):
    store = Store(settings.data_dir / "mail.db")
    runtime = Runtime(settings, store)
    if not settings.current.password_hash:
        log.warning("还没有登录密码，请运行: mailhub reset-password")
    log.info("网页: http://%s:%d/  MCP: /mcp", args.host, args.port)
    runtime.start()
    try:
        uvicorn.run(web.http_app(runtime), host=args.host, port=args.port,
                    log_level="warning", timeout_graceful_shutdown=3)
    finally:
        runtime.shutdown()


def mcp(settings: SettingsFile, args):
    server.build(settings, Store(settings.data_dir / "mail.db")).run("stdio")


def reset_password(settings: SettingsFile, args):
    password = secrets.token_urlsafe(18)
    with settings.update() as s:
        s.set_password(password)
        had_totp = bool(s.totp_secret)
        had_passkeys = bool(s.passkeys)
        # Whoever runs this may have lost the phone, or suspects that someone else got in.
        s.stop_totp()
        s.passkeys = []
    print(f"新的网页登录密码: {password}\n登录后可以在 设置 → 安全 里改成自己的。之前的登录已全部失效。")
    if had_totp:
        print("两步验证已关闭，需要的话请在 设置 → 安全 里重新开启。")
    if had_passkeys:
        print("通行密钥已全部移除，可以在 设置 → 安全 里重新添加。")


def main():
    env = os.environ.get
    parser = argparse.ArgumentParser(prog="mailhub")
    parser.add_argument("--data", default=env("MAILHUB_DATA", "data"), help="数据目录（默认 ./data）")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("serve", help="收信、推送并提供网页和 MCP (HTTP)")
    p.add_argument("--host", default=env("MAILHUB_HOST", "127.0.0.1"))
    p.add_argument("--port", type=int, default=int(env("MAILHUB_PORT", "8765")))
    p.set_defaults(run=serve)
    sub.add_parser("mcp", help="仅 MCP (stdio)，读取 serve 收到的邮件").set_defaults(run=mcp)
    sub.add_parser("reset-password", help="生成新的网页登录密码，并关闭两步验证、移除通行密钥").set_defaults(run=reset_password)
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # httpx logs request URLs, and Telegram URLs contain the bot token.
    for name in ("httpx", "mcp", "imapclient"):
        logging.getLogger(name).setLevel(logging.WARNING)
    args.run(SettingsFile(Path(args.data).expanduser().resolve()), args)


if __name__ == "__main__":
    sys.exit(main())
