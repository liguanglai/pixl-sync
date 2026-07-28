#!/usr/bin/env python3
"""pixl-sync：本地文件夹 → Pixl.js 增量同步工具。

特性：
- 增量：远端已有同名同大小文件自动跳过
- 自动改名：中文/超长文件名转成合规短名（路径≤63字节、文件名≤47字节），
  原始文件名写入设备"备注"元数据（设备和网页端都能看到）
- amiibo 识别：540 字节 bin 自动写入 amiibo ID 元数据，设备直接显示角色名
- watch 模式：常驻扫描，设备一进「蓝牙传输」模式就自动同步

用法：
    pixl_sync.py <本地目录> [远端目录]           # 默认远端 E:/<本地目录名>
    pixl_sync.py <本地目录> [远端目录] --dry-run  # 只看计划不动手
    pixl_sync.py <本地目录> [远端目录] --watch    # 常驻自动同步
"""
import asyncio
import binascii
import struct
import sys
import time
import unicodedata
from pathlib import Path

from bleak import BleakClient, BleakScanner

NUS_TX = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"
NUS_RX = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"

CMD_VERSION = 0x01
CMD_FILE_OPEN = 0x12
CMD_FILE_CLOSE = 0x13
CMD_FILE_WRITE = 0x15
CMD_DIR_READ = 0x16
CMD_DIR_CREATE = 0x17
CMD_REMOVE = 0x18
CMD_UPDATE_META = 0x1A

VFS_MODE_WRITE_CREATE_TRUNC = (1 << 4) | (1 << 2) | (1 << 1)  # WRITEONLY|CREATE|TRUNC
CHUNK_MORE = 0x8000
FRAME_DATA_MAX = 243
WRITE_DATA_MAX = FRAME_DATA_MAX - 1  # 每帧扣掉 1 字节 file id

MAX_NAME_BYTES = 47   # VFS_MAX_NAME_LEN 48 (含结尾符)
MAX_PATH_BYTES = 63   # VFS_MAX_PATH_LEN 64 (去掉盘符后的路径, 含结尾符)
MAX_NOTE_BYTES = 90

META_TYPE_NOTES = 1
META_TYPE_AMIIBO_ID = 3


def build_packet(cmd: int, data: bytes = b"", chunk: int = 0) -> bytes:
    return struct.pack("<BBH", cmd, 0, chunk) + data


def put_string(s: str) -> bytes:
    raw = s.encode("utf-8")
    return struct.pack("<H", len(raw)) + raw


def utf8_truncate(s: str, max_bytes: int) -> str:
    raw = s.encode("utf-8")
    if len(raw) <= max_bytes:
        return s
    while max_bytes > 0 and (raw[max_bytes] & 0xC0) == 0x80:
        max_bytes -= 1
    return raw[:max_bytes].decode("utf-8", "ignore")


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
        await self.send(cmd, data)
        _cmd, status, _chunk, payload = await self.recv_frame()
        if status != 0:
            raise RuntimeError(f"cmd 0x{cmd:02x} 错误状态 0x{status:02x}")
        return payload

    async def request_chunked_recv(self, cmd: int, data: bytes = b"") -> bytes:
        await self.send(cmd, data)
        result = bytearray()
        while True:
            _cmd, status, chunk, payload = await self.recv_frame()
            if status != 0:
                raise RuntimeError(f"cmd 0x{cmd:02x} 错误状态 0x{status:02x}")
            result += payload
            if not (chunk & CHUNK_MORE):
                break
        return bytes(result)


def parse_dir_listing(data: bytes):
    entries = []
    off = 0
    while off + 2 <= len(data):
        (name_len,) = struct.unpack_from("<H", data, off); off += 2
        name = data[off:off + name_len].decode("utf-8", "replace"); off += name_len
        size, = struct.unpack_from("<I", data, off); off += 4
        ftype = data[off]; off += 1
        meta_len = data[off]; off += 1
        off += meta_len
        entries.append({"name": name, "size": size, "type": ftype})
    return entries


async def remote_walk(session: PixlSession, path: str, index: dict):
    """递归读取远端目录，index[完整路径] = size（目录为 -1）"""
    try:
        listing = parse_dir_listing(await session.request_chunked_recv(CMD_DIR_READ, put_string(path)))
    except RuntimeError:
        return  # 目录不存在
    for e in listing:
        full = f"{path.rstrip('/')}/{e['name']}"
        if e["type"] == 1:
            index[full] = -1
            await remote_walk(session, full, index)
        else:
            index[full] = e["size"]


def shorten_name(name: str, used: set, path_budget: int) -> str:
    """把文件名压到 MAX_NAME_BYTES/path_budget 字节内，非 ASCII 转短名+CRC 后缀"""
    p = Path(name)
    stem, ext = p.stem, p.suffix
    limit = min(MAX_NAME_BYTES, path_budget)

    ascii_stem = "".join(
        c for c in unicodedata.normalize("NFKD", stem)
        if c.isascii() and (c.isalnum() or c in "-_ .()[]")
    ).strip()

    if name.isascii() and len(name.encode()) <= limit and name not in used:
        return name

    tag = "_" + format(binascii.crc32(name.encode("utf-8")) & 0xFFFFFF, "06x")
    room = limit - len(tag) - len(ext.encode())
    short = (ascii_stem[:max(room, 0)].rstrip(" .") or "f") + tag + ext
    while len(short.encode()) > limit:
        ascii_stem = ascii_stem[:-1]
        short = (ascii_stem or "f") + tag + ext
    return short


def build_meta(note: str | None, amiibo_id: tuple | None) -> bytes:
    body = b""
    if note:
        note_raw = utf8_truncate(note, MAX_NOTE_BYTES - 1).encode("utf-8")
        body += struct.pack("<BB", META_TYPE_NOTES, len(note_raw)) + note_raw
    if amiibo_id:
        body += struct.pack("<BII", META_TYPE_AMIIBO_ID, amiibo_id[0], amiibo_id[1])
    return body


def extract_amiibo_id(data: bytes):
    """540 字节标准 NTAG215 dump：head/tail 在偏移 84 的 8 个字节"""
    if len(data) != 540:
        return None
    head = struct.unpack_from(">I", data, 84)[0]
    tail = struct.unpack_from(">I", data, 88)[0]
    if head == 0 and tail == 0:
        return None
    return head, tail


async def upload_file(session: PixlSession, remote_path: str, data: bytes):
    payload = await session.request_simple(
        CMD_FILE_OPEN, put_string(remote_path) + struct.pack("<I", VFS_MODE_WRITE_CREATE_TRUNC))
    file_id = payload[0] if payload else 0

    offsets = range(0, len(data), WRITE_DATA_MAX) if data else [0]
    total_chunks = len(list(offsets))
    for i, off in enumerate(range(0, max(len(data), 1), WRITE_DATA_MAX)):
        piece = data[off:off + WRITE_DATA_MAX]
        last = (i == total_chunks - 1)
        chunk = i | (0 if last else CHUNK_MORE)
        await session.send(CMD_FILE_WRITE, struct.pack("<B", file_id) + piece, chunk)
        if last:
            _cmd, status, _chunk, _p = await session.recv_frame(timeout=15.0)
            if status != 0:
                raise RuntimeError(f"写入失败 状态 0x{status:02x}")
    await session.request_simple(CMD_FILE_CLOSE, struct.pack("<B", file_id))


async def find_device(scan_timeout: float = 6.0):
    devices = await BleakScanner.discover(timeout=scan_timeout)
    found = [d for d in devices if d.name and "pixl" in d.name.lower()]
    return found[0] if found else None


def plan_sync(local_root: Path, remote_root: str, remote_index: dict):
    """生成 (动作列表, 需要的远端目录列表)"""
    actions, need_dirs, failures = [], [], []
    used_names: dict[str, set] = {}

    def map_dir(local_dir: Path, remote_dir: str):
        entries = sorted(local_dir.iterdir(), key=lambda p: p.name)
        for item in entries:
            if item.name.startswith(".") or item.name.startswith("_"):
                continue
            base_bytes = len(remote_dir.split(":", 1)[1].encode()) + 1  # 去盘符后的目录+斜杠
            budget = MAX_PATH_BYTES - base_bytes
            if budget <= 4:
                failures.append((str(item), "目录太深，路径预算不足"))
                continue
            used = used_names.setdefault(remote_dir, set())
            short = shorten_name(item.name, used, budget)
            used.add(short)
            remote_path = f"{remote_dir}/{short}"
            if item.is_dir():
                if remote_index.get(remote_path) != -1:
                    need_dirs.append(remote_path)
                map_dir(item, remote_path)
            else:
                size = item.stat().st_size
                if remote_index.get(remote_path) == size:
                    continue  # 已存在且大小一致
                note = item.name if short != item.name else None
                actions.append((item, remote_path, size, note))

    map_dir(local_root, remote_root.rstrip("/"))
    return actions, need_dirs, failures


async def sync_once(local_root: Path, remote_root: str, dry_run: bool) -> bool:
    device = await find_device()
    if not device:
        print("未找到 Pixl.js（需要设备处于「蓝牙传输」模式）")
        return False

    async with BleakClient(device) as client:
        session = PixlSession(client)
        await session.start()
        ver_raw = await session.request_simple(CMD_VERSION)
        (ver_len,) = struct.unpack_from("<H", ver_raw, 0)
        print(f"已连接 Pixl.js，固件 {ver_raw[2:2 + ver_len].decode()}")

        print(f"读取远端目录 {remote_root} ...")
        remote_index: dict = {}
        await remote_walk(session, remote_root, remote_index)

        actions, need_dirs, failures = plan_sync(local_root, remote_root, remote_index)
        skipped = sum(1 for _ in local_root.rglob("*") if _.is_file()) - len(actions)
        print(f"计划：新建目录 {len(need_dirs)} 个，上传 {len(actions)} 个文件，跳过 {skipped} 个（已同步）")

        if dry_run:
            for d in need_dirs:
                print(f"  [mkdir] {d}")
            for local, remote, size, note in actions:
                tag = f"  (备注: {note})" if note else ""
                print(f"  [up] {local.name} → {remote}  {size}B{tag}")
            for path, why in failures:
                print(f"  [跳过] {path}: {why}")
            return True

        for d in need_dirs:
            await session.request_simple(CMD_DIR_CREATE, put_string(d))
            print(f"  [mkdir] {d}")

        t0, done = time.time(), 0
        for i, (local, remote, size, note) in enumerate(actions, 1):
            data = local.read_bytes()
            await upload_file(session, remote, data)
            meta = build_meta(note, extract_amiibo_id(data))
            if meta:
                try:
                    await session.request_simple(
                        CMD_UPDATE_META, put_string(remote) + struct.pack("<B", len(meta)) + meta)
                except RuntimeError as e:
                    print(f"    ⚠️ 备注写入失败: {e}")
            done += size
            speed = done / max(time.time() - t0, 0.1) / 1024
            tag = f"  (原名: {note})" if note else ""
            print(f"  [{i}/{len(actions)}] {remote}  {size}B  ({speed:.1f} KB/s){tag}")

        for path, why in failures:
            print(f"  ⚠️ 未同步 {path}: {why}")
        print(f"✅ 同步完成：上传 {len(actions)} 个文件 ({done / 1024:.0f} KB)，跳过 {skipped} 个")
        return True


async def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    flags = {a for a in sys.argv[1:] if a.startswith("--")}
    if not args:
        print(__doc__)
        sys.exit(1)

    local_root = Path(args[0]).expanduser().resolve()
    if not local_root.is_dir():
        print(f"本地目录不存在: {local_root}")
        sys.exit(1)
    remote_root = args[1] if len(args) > 1 else f"E:/{local_root.name}"
    if not remote_root[0].isalpha() or remote_root[1] != ":":
        print(f"远端路径需要带盘符，比如 E:/amiibo，当前: {remote_root}")
        sys.exit(1)

    dry_run = "--dry-run" in flags
    if "--watch" in flags:
        print(f"watch 模式：本地 {local_root} → 设备 {remote_root}")
        print("把设备拨到「蓝牙传输」模式即自动同步（Ctrl+C 退出）")
        while True:
            try:
                ok = await sync_once(local_root, remote_root, dry_run)
            except Exception as e:
                print(f"同步中断: {e}，稍后重试")
                ok = False
            await asyncio.sleep(60 if ok else 15)
    else:
        await sync_once(local_root, remote_root, dry_run)


if __name__ == "__main__":
    asyncio.run(main())
