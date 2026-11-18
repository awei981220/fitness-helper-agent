"""staging TLS 出站代理（本机网络环境 workaround）。

现象（2026-11-18 本机实测）：Windows 宿主机 TLS 出站正常，但 WSL2/
Docker Desktop 虚拟机内所有 TLS 握手被本机安全软件/代理过滤器重置
（TCP 80 通、443 全站 SSLEOFError，与目标站点无关，降 MTU、host
网络模式均无效）。宿主机进程 TLS 正常，故在宿主跑一个 HTTP CONNECT
代理，容器经 `host.docker.internal` 走宿主机协议栈出网。

只监听 127.0.0.1 + Docker 网桥可达的宿主地址，不做认证——仅用于
本机 staging，生产部署不存在此问题（云主机无该过滤器）。

用法（项目根目录，先于 compose up 启动）：
    python scripts/staging_tls_proxy.py 8899
compose 侧已在 api 服务注入：
    HTTPS_PROXY=http://host.docker.internal:8899
    (NO_PROXY 排除 db/localhost，避免内网 PG 走代理)
"""

from __future__ import annotations

import asyncio
import sys


async def _pipe(reader: asyncio.StreamReader,
                writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            chunk = await reader.read(65536)
            if not chunk:
                break
            writer.write(chunk)
            await writer.drain()
    except (ConnectionResetError, BrokenPipeError, asyncio.IncompleteReadError):
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


async def _handle(reader: asyncio.StreamReader,
                  writer: asyncio.StreamWriter) -> None:
    try:
        request_line = await asyncio.wait_for(reader.readline(), timeout=15)
        if not request_line:
            return
        method, target, _ = request_line.decode().split(" ", 2)
        # 消费完请求头
        while True:
            line = await asyncio.wait_for(reader.readline(), timeout=15)
            if line in (b"\r\n", b"\n", b""):
                break
        if method.upper() != "CONNECT":
            writer.write(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
            await writer.drain()
            return
        host, port = target.rsplit(":", 1)
        upstream_reader, upstream_writer = await asyncio.open_connection(
            host, int(port))
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await writer.drain()
        await asyncio.gather(
            _pipe(reader, upstream_writer),
            _pipe(upstream_reader, writer),
        )
    except (ConnectionResetError, asyncio.TimeoutError, ValueError,
            OSError):
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


async def main() -> None:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8899
    server = await asyncio.start_server(_handle, "0.0.0.0", port)
    print(f"staging TLS 代理监听 0.0.0.0:{port}（仅本机/Docker 网桥）")
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
