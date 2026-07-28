#!/usr/bin/env python3
"""Pixl.js 体检脚本：扫描并连接设备，读取固件版本和磁盘信息。

用法：设备进入「蓝牙传输」模式后运行：
    .venv/bin/python pixl_probe.py
"""
import asyncio
import struct
import sys

from bleak import BleakClient, BleakScanner

NUS_SERVICE = "6e400001-b5a3-f393-e0a9-e50e24dcca9e"
NUS_TX = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"  # client -> device (write)
NUS_RX = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"  # device -> client (notify)

CMD_VERSION = 0x01
CMD_DISK_LIST = 0x10


def build_packet(cmd: int, data: bytes = b"", chunk: int = 0) -> bytes:
    return struct.pack("<BBH", cmd, 0, chunk) + data


class PixlSession:
    def __init__(self, client: BleakClient):
        self.client = client
        self.responses: asyncio.Queue = asyncio.Queue()

    def on_notify(self, _char, payload: bytearray):
        self.responses.put_nowait(bytes(payload))

    async def request(self, cmd: int, data: bytes = b"", timeout: float = 5.0) -> bytes:
        await self.client.write_gatt_char(NUS_TX, build_packet(cmd, data), response=False)
        resp = await asyncio.wait_for(self.responses.get(), timeout)
        r_cmd, r_status, r_chunk = struct.unpack_from("<BBH", resp, 0)
        if r_status != 0:
            raise RuntimeError(f"cmd 0x{cmd:02x} 返回错误状态 0x{r_status:02x}")
        return resp[4:]


def parse_disk_list(data: bytes):
    drives = []
    (count,) = struct.unpack_from("<B", data, 0)
    off = 1
    for _ in range(count):
        (status,) = struct.unpack_from("<B", data, off); off += 1
        label = chr(data[off]); off += 1
        (name_len,) = struct.unpack_from("<H", data, off); off += 2
        name = data[off:off + name_len].decode("utf-8", "replace"); off += name_len
        total, used = struct.unpack_from("<II", data, off); off += 8
        drives.append((status, label, name, total, used))
    return drives


async def main():
    print("正在扫描 Pixl.js（请确认设备已进入「蓝牙传输」模式）...")
    device = None
    for attempt in range(3):
        devices = await BleakScanner.discover(timeout=6.0)
        candidates = [d for d in devices if d.name and "pixl" in d.name.lower()]
        if candidates:
            device = candidates[0]
            break
        print(f"  第 {attempt + 1} 次扫描未发现，重试...")
    if not device:
        names = sorted({d.name for d in devices if d.name})
        print("未找到 Pixl.js。当前能扫到的设备名：", names or "(无)")
        sys.exit(1)

    print(f"发现设备: name={device.name!r} address={device.address}")

    async with BleakClient(device) as client:
        mtu = getattr(client, "mtu_size", None)
        print(f"已连接，MTU = {mtu}")
        print("GATT 服务列表:")
        for svc in client.services:
            print(f"  {svc.uuid}  ({svc.description})")

        session = PixlSession(client)
        await client.start_notify(NUS_RX, session.on_notify)

        ver_raw = await session.request(CMD_VERSION)
        (ver_len,) = struct.unpack_from("<H", ver_raw, 0)
        version = ver_raw[2:2 + ver_len].decode("utf-8", "replace")
        print(f"\n固件版本: {version}")

        try:
            disks = parse_disk_list(await session.request(CMD_DISK_LIST))
            print("磁盘列表:")
            for status, label, name, total, used in disks:
                state = "可用" if status == 0 else f"不可用(0x{status:02x})"
                print(f"  {label}: {name}  {state}  总容量 {total / 1024:.0f} KB / 已用 {used / 1024:.0f} KB")
        except Exception as e:
            print(f"读取磁盘列表失败: {e}")

        await client.stop_notify(NUS_RX)


if __name__ == "__main__":
    asyncio.run(main())
