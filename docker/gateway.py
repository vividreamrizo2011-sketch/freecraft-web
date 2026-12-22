#!/usr/bin/env python3
"""Single-port HTTP/WebSocket gateway for Render's free web service.

Render exposes only one HTTP port. EaglerXServer owns that port for the
browser client, landing page and health check, so this gateway sits in front
of it and peels off one extra WebSocket path:

  /java  -> raw TCP tunnel to Paper's localhost listener (native Java clients
            using java-bridge/FreecraftJavaBridge.exe)

Everything else is forwarded byte-for-byte to Paper/EaglerXServer on
127.0.0.1:BACKEND_PORT.
"""
import asyncio
import base64
import hashlib
import os
import struct

PORT = int(os.environ.get("PORT", "10000"))
BACKEND_HOST = os.environ.get("BACKEND_HOST", "127.0.0.1")
BACKEND_PORT = int(os.environ.get("BACKEND_PORT", "10001"))
JAVA_PATH = "/java"
WS_GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
HEAD_TIMEOUT = 10.0
CONNECT_TIMEOUT = 10.0
MAX_HEAD = 32768
MAX_WS_MESSAGE = 8 * 1024 * 1024
CHUNK = 32768


def log(msg):
    print("[gateway] " + msg, flush=True)


async def close_writer(writer):
    try:
        writer.close()
        await writer.wait_closed()
    except Exception:
        pass


async def pump_raw(reader, writer):
    """Copy bytes until EOF, then half-close the destination. Returns success."""
    try:
        while True:
            data = await reader.read(CHUNK)
            if not data:
                try:
                    if writer.can_write_eof():
                        writer.write_eof()
                except Exception:
                    pass
                return True
            writer.write(data)
            await writer.drain()
    except Exception:
        return False


async def forward_raw(client_reader, client_writer, head):
    """Transparent byte pipe to EaglerXServer (HTTP, landing page, WS game)."""
    try:
        b_reader, b_writer = await asyncio.wait_for(
            asyncio.open_connection(BACKEND_HOST, BACKEND_PORT), CONNECT_TIMEOUT
        )
    except Exception:
        client_writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        try:
            await client_writer.drain()
        except Exception:
            pass
        await close_writer(client_writer)
        return

    try:
        b_writer.write(head)
        await b_writer.drain()
        c2b = asyncio.create_task(pump_raw(client_reader, b_writer))
        b2c = asyncio.create_task(pump_raw(b_reader, client_writer))
        done, _ = await asyncio.wait({c2b, b2c}, return_when=asyncio.FIRST_COMPLETED)
        if b2c in done:
            # Backend finished the response; give the client a moment to close.
            if not c2b.done():
                await asyncio.wait({c2b}, timeout=3.0)
        elif c2b in done:
            # Client half-closed; only wait for the backend if the read was clean.
            clean = False
            try:
                clean = c2b.result()
            except Exception:
                pass
            if clean and not b2c.done():
                await asyncio.wait({b2c}, timeout=60.0)
        for task in (c2b, b2c):
            if not task.done():
                task.cancel()
        for task in (c2b, b2c):
            try:
                await task
            except BaseException:
                pass
    finally:
        await close_writer(b_writer)
        await close_writer(client_writer)


def unmask(payload, mask):
    n = len(payload)
    if n == 0:
        return payload
    key = (mask * (n // 4 + 4))[:n]
    return (int.from_bytes(payload, "big") ^ int.from_bytes(key, "big")).to_bytes(n, "big")


async def ws_read(reader):
    """Read one masked client WebSocket frame: (fin, opcode, payload)."""
    b0, b1 = await reader.readexactly(2)
    if b0 & 0x70:
        raise ValueError("reserved bits set")
    fin = bool(b0 & 0x80)
    opcode = b0 & 0x0F
    if not (b1 & 0x80):
        raise ValueError("client frame is not masked")
    length = b1 & 0x7F
    if length == 126:
        length = struct.unpack("!H", await reader.readexactly(2))[0]
    elif length == 127:
        length = struct.unpack("!Q", await reader.readexactly(8))[0]
    if length > MAX_WS_MESSAGE:
        raise ValueError("frame too large")
    mask = await reader.readexactly(4)
    payload = await reader.readexactly(length) if length else b""
    if length:
        payload = unmask(payload, mask)
    return fin, opcode, payload


async def ws_send(writer, opcode, payload=b""):
    n = len(payload)
    if n < 126:
        header = struct.pack("!BB", 0x80 | opcode, n)
    elif n < 65536:
        header = struct.pack("!BBH", 0x80 | opcode, 126, n)
    else:
        header = struct.pack("!BBQ", 0x80 | opcode, 127, n)
    writer.write(header)
    if payload:
        writer.write(payload)
    await writer.drain()


async def ws_to_tcp(ws_reader, ws_writer, tcp_writer, state):
    """Decode binary WebSocket frames and write the raw stream to Paper."""
    fragmented = False
    frag = bytearray()
    try:
        while True:
            fin, opcode, payload = await ws_read(ws_reader)
            if opcode == 0x08:  # close
                if not state["close_sent"]:
                    state["close_sent"] = True
                    try:
                        await ws_send(ws_writer, 0x08, payload[:2])
                    except Exception:
                        pass
                # Closing Paper's socket also unblocks the other direction.
                try:
                    tcp_writer.close()
                except Exception:
                    pass
                return True
            if opcode == 0x09:  # ping
                await ws_send(ws_writer, 0x0A, payload)
                continue
            if opcode == 0x0A:  # pong
                continue
            if opcode == 0x02:  # binary
                if fragmented:
                    raise ValueError("new data frame during fragmented message")
                fragmented = True
                frag = bytearray(payload)
            elif opcode == 0x00:  # continuation
                if not fragmented:
                    raise ValueError("unexpected continuation frame")
                frag += payload
                if len(frag) > MAX_WS_MESSAGE:
                    raise ValueError("message too large")
            else:
                raise ValueError("unsupported opcode %d" % opcode)
            if fin:
                if frag:
                    tcp_writer.write(frag)
                    await tcp_writer.drain()
                frag = bytearray()
                fragmented = False
    except (asyncio.IncompleteReadError, ConnectionError, OSError, ValueError):
        return False


async def tcp_to_ws(tcp_reader, ws_writer, state):
    """Read Paper's raw TCP stream and send it as binary WebSocket frames."""
    try:
        while True:
            data = await tcp_reader.read(CHUNK)
            if not data:
                if not state["close_sent"]:
                    state["close_sent"] = True
                    try:
                        await ws_send(ws_writer, 0x08, struct.pack("!H", 1000))
                    except Exception:
                        pass
                return True
            await ws_send(ws_writer, 0x02, data)
    except (ConnectionError, OSError):
        return False


async def handle_java_ws(client_reader, client_writer, headers):
    try:
        b_reader, b_writer = await asyncio.wait_for(
            asyncio.open_connection(BACKEND_HOST, BACKEND_PORT), CONNECT_TIMEOUT
        )
    except Exception:
        client_writer.write(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        try:
            await client_writer.drain()
        except Exception:
            pass
        await close_writer(client_writer)
        return

    try:
        key = headers["sec-websocket-key"].encode("ascii")
        accept = base64.b64encode(hashlib.sha1(key + WS_GUID).digest()).decode("ascii")
        client_writer.write(
            (
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                "Sec-WebSocket-Accept: " + accept + "\r\n\r\n"
            ).encode("ascii")
        )
        await client_writer.drain()
        log("java tunnel connected")

        state = {"close_sent": False}
        tasks = [
            asyncio.create_task(ws_to_tcp(client_reader, client_writer, b_writer, state)),
            asyncio.create_task(tcp_to_ws(b_reader, client_writer, state)),
        ]
        _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if pending:
            await asyncio.wait(pending, timeout=3.0)
        for task in tasks:
            if not task.done():
                task.cancel()
        for task in tasks:
            try:
                await task
            except BaseException:
                pass
    finally:
        await close_writer(b_writer)
        await close_writer(client_writer)


async def handle_client(reader, writer):
    try:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEAD_TIMEOUT)
    except Exception:
        await close_writer(writer)
        return
    if len(head) > MAX_HEAD:
        try:
            writer.write(b"HTTP/1.1 431 Request Header Fields Too Large\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
        except Exception:
            pass
        await close_writer(writer)
        return

    lines = head[:-4].split(b"\r\n")
    try:
        request_line = lines[0].decode("latin1")
        parts = request_line.split(" ")
        headers = {}
        for line in lines[1:]:
            if b":" in line:
                name, value = line.split(b":", 1)
                headers[name.strip().lower().decode("latin1")] = value.strip().decode("latin1")
    except Exception:
        await close_writer(writer)
        return

    path = parts[1].split("?", 1)[0] if len(parts) >= 2 else ""
    if parts and parts[0] == "GET" and path == JAVA_PATH:
        if "websocket" not in headers.get("upgrade", "").lower() or "sec-websocket-key" not in headers:
            try:
                writer.write(b"HTTP/1.1 426 Upgrade Required\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await writer.drain()
            except Exception:
                pass
            await close_writer(writer)
            return
        await handle_java_ws(reader, writer, headers)
    else:
        await forward_raw(reader, writer, head)


async def main():
    server = await asyncio.start_server(handle_client, "0.0.0.0", PORT, limit=65536)
    log("listening on 0.0.0.0:%d -> %s:%d (java tunnel %s)" % (PORT, BACKEND_HOST, BACKEND_PORT, JAVA_PATH))
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
