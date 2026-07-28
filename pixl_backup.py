#!/usr/bin/env python3
"""Pixl.js 全盘备份：递归下载设备 E: 盘所有文件到本地。

用法：设备进入「蓝牙传输」模式后运行：
    .venv/bin/python pixl_backup.py [备份目录]
"""
import asyncio
import json
import struct
import sys
import time
from pathlib import Path

from bleak import BleakClient, BleakScanner

NUS_TX = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"
NUS_RX = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"

CMD_VERSION = 0x01
CMD_FILE_OPEN = 0x12
CMD_FILE_CLOSE = 0x13
CMD_FILE_READ = 0x14
CMD_DIR_READ = 0x16

VFS_MODE_READONLY = 1 << 3

CHUNK_MORE = 0x8000


def build_packet(cmd: int, data: bytes = b"", chunk: int = 0) -> bytes:
    return struct.pack("<BBH", cmd, 0, chunk) + data


def put_string(s: str) -> bytes:
    raw = s.encode("utf-8")
    return struct.pack("<H", len(raw)) + raw


class PixlSession:
    def __init__(self, client: BleakClient):
        self.client = client
        self.frames: asyncio.Queue = asyncio.Queue()

    def on_notify(self, _char, payload: bytearray):
        self.frames.put_nowait(bytes(payload))

    async def start(self):
        await self.client.start_notify(NUS_RX, self.on_notify)

    async def send(self, cmd: int, data: bytes = b"", chunk: int = 0):
        await self.client.write_gatt_char(NUS_TX, build_packet(cmd, data, chunk), response=False)

    async def recv_frame(self, timeout: float = 10.0):
        raw = await asyncio.wait_for(self.frames.get(), timeout)
        cmd, status, chunk = struct.unpack_from("<BBH", raw, 0)
        return cmd, status, chunk, raw[4:]

    async def request_simple(self, cmd: int, data: bytes = b"") -> bytes:
        """单帧请求-应答"""
        await self.send(cmd, data)
        r_cmd, status, _chunk, payload = await self.recv_frame()
        if status != 0:
            raise RuntimeError(f"cmd 0x{cmd:02x} 错误状态 0x{status:02x}")
        return payload

    async def request_chunked(self, cmd: int, data: bytes = b"") -> bytes:
        """请求后接收 chunk 流，直到高位为 0 的结束帧"""
        await self.send(cmd, data)
        result = bytearray()
        while True:
            r_cmd, status, chunk, payload = await self.recv_frame()
            if status != 0:
                raise RuntimeError(f"cmd 0x{cmd:02x} 错误状态 0x{status:02x}")
            result += payload
            if not (chunk & CHUNK_MORE):
                break
        return bytes(result)

    async def flush(self, quiet_time: float = 0.5):
        """清空残留通知帧，避免错误后与下一次请求错位"""
        try:
            while True:
                await asyncio.wait_for(self.frames.get(), quiet_time)
        except asyncio.TimeoutError:
            pass


def parse_dir_listing(data: bytes):
    entries = []
    off = 0
    while off + 2 <= len(data):
        (name_len,) = struct.unpack_from("<H", data, off); off += 2
        name = data[off:off + name_len].decode("utf-8", "replace"); off += name_len
        size, = struct.unpack_from("<I", data, off); off += 4
        ftype = data[off]; off += 1
        meta_len = data[off]; off += 1
        meta = data[off:off + meta_len]; off += meta_len
        entries.append({"name": name, "size": size, "type": ftype, "meta": meta.hex()})
    return entries


async def walk(session: PixlSession, path: str, manifest: list):
    listing = parse_dir_listing(await session.request_chunked(CMD_DIR_READ, put_string(path)))
    for e in listing:
        full = f"{path.rstrip('/')}/{e['name']}"
        e["path"] = full
        manifest.append(e)
        if e["type"] == 1:
            await walk(session, full, manifest)


async def download_file(session: PixlSession, path: str, expected_size: int) -> bytes:
    payload = await session.request_simple(CMD_FILE_OPEN, put_string(path) + struct.pack("<I", VFS_MODE_READONLY))
    file_id = payload[0] if payload else 0
    try:
        data = await session.request_chunked(CMD_FILE_READ, struct.pack("<B", file_id))
    finally:
        try:
            await session.request_simple(CMD_FILE_CLOSE, struct.pack("<B", file_id))
        except Exception:
            await session.flush()
    if expected_size and len(data) != expected_size:
        print(f"    ⚠️ 大小不符: 期望 {expected_size} 实际 {len(data)}")
    return data


async def main():
    backup_root = Path(sys.argv[1] if len(sys.argv) > 1 else
                       f"pixl_backup_{time.strftime('%Y%m%d_%H%M%S')}")

    print("扫描 Pixl.js ...")
    device = None
    for _ in range(3):
        devices = await BleakScanner.discover(timeout=6.0)
        found = [d for d in devices if d.name and "pixl" in d.name.lower()]
        if found:
            device = found[0]
            break
    if not device:
        print("未找到设备，请确认已进入「蓝牙传输」模式")
        sys.exit(1)

    async with BleakClient(device) as client:
        session = PixlSession(client)
        await session.start()

        ver_raw = await session.request_simple(CMD_VERSION)
        (ver_len,) = struct.unpack_from("<H", ver_raw, 0)
        print(f"已连接，固件版本: {ver_raw[2:2 + ver_len].decode()}")

        print("读取文件树 ...")
        manifest = []
        await walk(session, "E:/", manifest)

        files = [e for e in manifest if e["type"] == 0]
        dirs = [e for e in manifest if e["type"] == 1]
        total_bytes = sum(e["size"] for e in files)
        print(f"共 {len(dirs)} 个目录，{len(files)} 个文件，{total_bytes / 1024:.0f} KB\n")

        backup_root.mkdir(parents=True, exist_ok=True)
        done_bytes = 0
        failures = []
        t0 = time.time()
        for i, e in enumerate(files, 1):
            rel = e["path"][len("E:/"):]
            local = backup_root / rel
            local.parent.mkdir(parents=True, exist_ok=True)
            try:
                data = await download_file(session, e["path"], e["size"])
            except Exception as err:
                await session.flush()
                failures.append({"path": e["path"], "size": e["size"], "error": str(err)})
                print(f"  [{i}/{len(files)}] ❌ {rel}  ({err})")
                continue
            local.write_bytes(data)
            done_bytes += len(data)
            speed = done_bytes / max(time.time() - t0, 0.1) / 1024
            print(f"  [{i}/{len(files)}] {rel}  {len(data)}B  ({speed:.1f} KB/s)")

        (backup_root / "_manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2))
        (backup_root / "_failures.json").write_text(
            json.dumps(failures, ensure_ascii=False, indent=2))
        print(f"\n✅ 备份完成 → {backup_root}  ({done_bytes / 1024:.0f} KB, "
              f"成功 {len(files) - len(failures)}/{len(files)}, 耗时 {time.time() - t0:.0f}s)")
        if failures:
            print(f"⚠️ {len(failures)} 个文件读取失败（多为路径超长），清单见 _failures.json")


if __name__ == "__main__":
    asyncio.run(main())
