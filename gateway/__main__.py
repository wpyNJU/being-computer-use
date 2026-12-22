import argparse
import os
import ssl

from aiohttp import web

from .server import Config, make_app


def main():
    parser = argparse.ArgumentParser(description="Being Computer Use / Qwen4 WebSocket gateway")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", default=8790, type=int)
    parser.add_argument("--cert", default=os.getenv("TLS_CERT"))
    parser.add_argument("--key", default=os.getenv("TLS_KEY"))
    args = parser.parse_args()
    tls = None
    if args.cert and args.key:
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(args.cert, args.key)
    elif args.cert or args.key or args.host not in ("127.0.0.1", "::1", "localhost"):
        parser.error("Both --cert and --key are required to listen outside loopback")
    try:
        config = Config.load()
    except ValueError as error:
        parser.error(str(error))
    web.run_app(
        make_app(config),
        host=args.host,
        port=args.port,
        ssl_context=tls,
        access_log=None,
        handler_cancellation=True,
    )


if __name__ == "__main__":
    main()
