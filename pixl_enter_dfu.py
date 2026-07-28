#!/usr/bin/env python3
"""让 Pixl.js 通过官方协议 0x02 进入真正的 bootloader DFU 模式，
然后扫描周围广播，找出 bootloader 的广播名。

用法：设备进入「蓝牙传输」模式后运行。
"""
import asyncio
import struct
import sys

from bleak import BleakClient, BleakScanner

NUS_TX = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"
NUS_RX = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"
CMD_ENTER_DFU = 0x02


async def main():
    print("扫描 Pixl.js（蓝牙传输模式）...")
    device = None
    for _ in range(3):
        devices = await BleakScanner.discover(timeout=6.0)
        found = [d for d in devices if d.name and "pixl" in d.name.lower()]
        if found:
            device = found[0]
            break
    if not device:
        print("未找到 Pixl.js，请确认设备在「蓝牙传输」模式")
        sys.exit(1)

    print(f"已找到 {device.name}，连接并发送进入 DFU 命令 (0x02)...")
    got_resp = asyncio.Event()

    def on_notify(_c, payload: bytearray):
        if len(payload) >= 2 and payload[0] == CMD_ENTER_DFU:
            print(f"设备应答: status=0x{payload[1]:02x}（0 = 即将重启进 DFU）")
            got_resp.set()

    try:
        async with BleakClient(device) as client:
            await client.start_notify(NUS_RX, on_notify)
            await client.write_gatt_char(NUS_TX, struct.pack("<BBH", CMD_ENTER_DFU, 0, 0), response=False)
            try:
                await asyncio.wait_for(got_resp.wait(), 5.0)
            except asyncio.TimeoutError:
                print("（5 秒内没有应答——如果设备直接重启断连了，这是正常现象）")
    except Exception as e:
        print(f"连接中断: {e}（设备重启进 DFU 时会主动断开，属正常）")

    print("\n等设备重启，扫描 12 秒看它现在叫什么名字 ...")
    await asyncio.sleep(3)
    devices = await BleakScanner.discover(timeout=12.0)
    named = sorted({d.name for d in devices if d.name})
    print("当前扫到的设备名：")
    for n in named:
        mark = "  ← 可能是它!" if any(k in n.lower() for k in ("dfu", "pixl", "pensieve")) else ""
        print(f"  {n}{mark}")


if __name__ == "__main__":
    asyncio.run(main())
