# pixl-sync

> BLE command-line toolkit for the [Pixl.js](https://github.com/solosky/pixl.js) amiibo emulator:
> incremental folder → device sync, full-disk backup, device probing, and DFU entry.
> Its main reason to exist: **the official web tool chokes on CJK and long filenames** —
> this one renames them automatically and preserves the original name in the device's note metadata.

一套用蓝牙操作 Pixl.js amiibo 模拟器的命令行工具：**本地文件夹增量同步、全盘备份、设备体检、进入 DFU**。

## 为什么写这个

官方网页工具 <https://pixl.amiibo.xyz/> 好用，但有两个卡点：

1. **中文文件名 / 长路径会报错或写坏文件** —— 固件的硬限制是全路径 ≤63 字节、文件名 ≤47 字节，
   而 UTF-8 下一个中文占 3 字节，一个稍长的中文名就爆了
2. **没有增量同步** —— 每次都得手动挑文件，本地库一更新就得重来一遍

`pixl_sync.py` 解决的就是这两件事：自动把不合规的文件名转成 ASCII 短名（带 CRC 后缀防撞），
**把原始文件名写进设备的"备注"元数据**（设备和网页端都能看到原名），远端已有的同名同大小文件自动跳过。

## 安装

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt   # 只依赖 bleak
```

需要 Python 3.9+，实测环境 Python 3.13 + bleak 3.0.2。macOS / Linux / Windows 理论都可以，
本工具在 **macOS** 上开发和验证。

## 使用

所有脚本都要求设备先进「**蓝牙传输**」模式（屏幕上显示 MAC 地址那个界面）。

```bash
# 体检：读固件版本 + 磁盘信息
.venv/bin/python pixl_probe.py

# 全盘备份（递归下载设备 E: 盘所有文件，容错跳过坏文件）
.venv/bin/python pixl_backup.py [备份目录]

# 增量同步：本地目录 → 设备
.venv/bin/python pixl_sync.py <本地目录> [远端目录]            # 默认远端 E:/<本地目录名>
.venv/bin/python pixl_sync.py <本地目录> E:/amiibo --dry-run   # 只看计划，不动设备
.venv/bin/python pixl_sync.py <本地目录> E:/amiibo --watch     # 常驻，设备一上线就自动同步

# 让设备从「蓝牙传输」模式重启进 bootloader DFU（只负责进 DFU，不做刷写）
.venv/bin/python pixl_enter_dfu.py
```

### pixl_sync.py 做了什么

| 能力 | 说明 |
|---|---|
| 增量 | 远端已存在的同名同大小文件直接跳过 |
| 自动改名 | 超出 63/47 字节限制或含非 ASCII 的文件名 → ASCII 短名 + CRC 后缀 |
| 保留原名 | 原始文件名写入设备备注元数据（`0x1A`），设备上仍能看懂是哪张卡 |
| amiibo 识别 | 540 字节的 bin 自动写入 amiibo ID 元数据，设备直接显示角色名 |
| watch 模式 | 常驻扫描，设备一进传输模式就自动跑一轮同步 |

## 注意事项

- 设备约 5 分钟熄屏，**睡眠会断开 BLE** —— 单轮操作尽量控制在 5 分钟内，长任务前让屏幕保持唤醒
- 固件的 `0x11` 格式化命令执行后**必须重启设备**才会重新挂载文件系统，否则所有文件操作返回 `0x01`
- SPIFFS 的「已用空间」统计包含未 GC 的脏页，大量小文件写入后数字会虚高，属正常现象
- 旧版魔改固件（2.4.x 底子的第三方 fork）的 BLE **读文件**功能有 bug，备份读不出来是固件问题，
  不是脚本问题 —— 刷官方固件即可

更多协议细节见 [`docs/PROTOCOL.md`](docs/PROTOCOL.md)，刷机踩坑记录见 [`docs/FLASHING.md`](docs/FLASHING.md)。

## 本仓库不包含

**不提供、也请不要提交 issue 索取**：

- `key_retail.bin` 等 amiibo 加密密钥
- 任何 amiibo `.bin` dump 文件
- 固件二进制包（去 [upstream releases](https://github.com/solosky/pixl.js/releases) 下载）

这些属于第三方版权内容，请自行合法获取。本工具只是一个通用的文件传输客户端，
不解析、不生成、不分发 amiibo 数据。

## 致谢与引用

- **[solosky/pixl.js](https://github.com/solosky/pixl.js)** —— 设备固件本体，GPL-2.0。
  本工具的 BLE 协议实现依据其仓库内的协议文档 `docs/zh/05+1-ble_protocol.md` 并对照固件源码核对。
  没有这个项目就没有这套工具，强烈建议先去点个 star。
- **[Nordic Semiconductor nRF Connect for Mobile](https://www.nordicsemi.com/Products/Development-tools/nRF-Connect-for-mobile)**
  —— 刷固件用它最稳（见 `docs/FLASHING.md`）
- **[bleak](https://github.com/hbldh/bleak)** —— 跨平台 Python BLE 库

## License

本仓库的脚本以 [MIT](LICENSE) 发布。

这些脚本是独立编写的 BLE 客户端实现，不包含也不链接 pixl.js 固件代码；
固件本身是 GPL-2.0，归 [solosky](https://github.com/solosky) 及其贡献者所有。
