# wx-homeprint

> 基于 **飞牛 NAS（fnOS / Linux）+ 微信小号 + 原生 IPP 协议** 的家庭局域网自动唤醒打印与文件桥接系统。
> 专为解决「惠普 M233dw 等局域网打印机远程云打印无法自动唤醒」痛点而设计，全家私聊微信小号即可秒打文档与照片，无需常开 Windows 电脑，无需每位家人安装插件或机器人。

[![License: MIT](https://img.shields.io/badge/License-MIT-006859.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg)](https://www.python.org/)
[![Tests](https://img.shields.io/badge/Unit%20Tests-61%20Passed-10B981.svg)](#运行测试)

![wx-homeprint 封面](assets/cover.jpg)

---

## 为什么做这个项目？

很多家用激光打印机（例如 **HP LaserJet MFP M233dw**）都有一个让人头疼的问题：
- **局域网电脑直连打印**时，打印机可以从深度休眠中被唤醒并立刻出纸；
- 一旦用官方**远程云打印**，只要机器进入休眠，任务就死等超时，必须走到机器旁边手动按电源键才能唤醒。

早期的“监控下载目录”土办法虽然能凑合打印，但存在**无法识别发送人、无法回传打印回执、容易重复出纸、缺乏安全隔离**等缺陷。

**`wx-homeprint`** 从零重构了整套链路：在 NAS 上运行一个与打印进程彻底隔离的 Linux 微信容器作为入口，把微信私聊收到的文件、照片与文本指令通过文件桥接（Bridge）交给宿主机的 SQLite + 原生 IPP 打印守护进程，完成**局域网唤醒 → 安全沙箱格式转换 → 原生 IPP 提交与状态闭环 → 原会话精准回执**。

---

## 核心特性

- **全家零门槛使用**：只需给家里专用的微信小号发私聊即可打印，Windows/Mac 电脑可以彻底关机；支持照片（JPEG/PNG/WebP/BMP/TIFF）、PDF、Word/Excel/PowerPoint、TXT。
- **局域网双路唤醒 + 原生 IPP 直连**（`app/printer.py`）：
  - 发送 UDP 9 端口 WoL 魔术包 + TCP 9100 探针唤醒休眠打印机；
  - 校验设备型号正则与 `printer-uuid`，杜绝局域网 DHCP 漂移导致误打；
  - 本地通过 `cupsfilter` / Ghostscript 渲染为 A4 600dpi 灰度 PWG Raster 或 PCLm，直接以 IPP 1.1 `Print-Job` 投递并通过 `Get-Job-Attributes` 轮询闭环；
  - 严格区分 `NotSent`（发送前失败，安全报错）与 `Uncertain`（发送中断/结果不明，绝不自动重发，杜绝疯狂吐纸）。
- **零延迟「多份打印」状态机**（`app/service.py`）：
  - 发文件后**不等待**用户输入，立刻进入转换和第 1 份打印流程；
  - 若在发文件后单独发数字 `N`（`1`–`99`，支持全角数字）：
    - **提交前收到**：在转换与唤醒结束后、`Print-Job` 构造前的 `reserve()` 回调中最后一次排空事件，直接通过打印机原生 IPP `copies=N` 一次性提交 `N` 份；
    - **打印中 / 完成后收到**：记录目标总份数，待首批 IPP 确认完成后自动补印剩余 `N - 已印份数`；
    - **幂等防呆**：重复发 `10` 不多打；先发 `10` 再发 `12` 只补印 2 份；发「清除补印」立即取消资格并清理原件缓存。
- **按人隔离的精准回执与指令体系**（`app/chat.py` + `app/wxui.py`）：
  - 基于 Linux 微信 Qt 无障碍接口（AT-SPI over D-Bus）+ 剪贴板提取附件，不依赖私有协议破解，严格排除群聊与同名好友；
  - 解决 Linux 微信“持续显示未读角标导致回复阻塞”的顽疾，按发送顺序逐条核对气泡回传状态；
  - 支持指令：`双面` / `单面`、`只存` / `取消只存`（仅暂存 NAS 24 小时不打印，通过桌面端取回）、`状态` / `记录`、`1–99`、`清除补印`、`帮助`。
- **纵深安全加固**（`app/convert.py` + `deploy/homeprint.service.example`）：
  - 文档转换运行在独立子进程中，施加 Linux `RLIMIT_AS / CPU / FSIZE / CORE` 限制；
  - 校验 OpenXML 压缩包防 Zip Bomb、宏（VBA）、ActiveX 与外部链接，LibreOffice 使用隔离 Profile 禁用宏与外链；
  - Systemd 单元启用 `ProtectSystem=strict`、`IPAddressDeny=any`（仅放行打印机 IP + 广播地址）、`NoNewPrivileges=yes`、`PrivateDevices=yes`；
  - Windows 轻量管理端（`app/console.pyw`）通过 **SSH + Ed25519 主机密钥指纹固定** 管理 NAS，不在局域网或公网暴露任何 Web/VNC 端口。

---

## 系统架构

![wx-homeprint 系统架构图](assets/architecture.png)

```mermaid
flowchart LR
    U[家人手机微信<br/>私聊发文件/照片/指令] -->|消息收发| WX

    subgraph NAS["飞牛 NAS / Linux 主机"]
        subgraph DOCKER["Docker 容器：homeprint-wechat (非 root, cap-drop ALL)"]
            WX[Linux 微信 4.x<br/>Xvfb :91] <-->|AT-SPI D-Bus + 剪贴板| CHAT[chat.py + wxui.py]
        end

        BRIDGE[("Bridge 目录<br/>in-*.json / .bin<br/>out-*.json / .ok")]

        subgraph HOST["systemd：homeprint.service (IP 白名单隔离)"]
            SVC[service.py<br/>SQLite WAL 状态机<br/>零延迟多份队列] --> CONV[convert.py<br/>Pillow / LibreOffice / pdfinfo<br/>子进程资源沙箱]
            SVC --> PRN[printer.py<br/>WoL + TCP 9100 唤醒<br/>IPP 1.1 直连与闭环]
        end

        CHAT <-->|原子落盘交换| BRIDGE
        BRIDGE <-->|原子落盘交换| SVC
    end

    PRN -->|UDP 9 / TCP 9100 / IPP 631| HP[HP LaserJet M233dw<br/>局域网打印机]
    PC[Windows 管理端 console.pyw] -.->|SSH + 主机公钥指纹固定| HOST
```

---

### 多份打印零延迟状态机

![零延迟多份打印状态机](assets/multicopy_flow.png)

### NAS 实机运行与 Windows 管理端预览

![NAS 运行状态与管理端预览](assets/nas_console_preview.png)

---

## 目录结构

```text
wx-homeprint/
├── app/
│   ├── service.py          # 持久化队列、SQLite WAL 状态机、零延迟多份打印与回执调度
│   ├── printer.py          # 纯 Python IPP 1.1 客户端、WoL/TCP9100 唤醒、PWG/PCLm 转换与状态映射
│   ├── convert.py          # 独立子进程安全文档/照片转换器（Pillow + LibreOffice + pdfinfo）
│   ├── chat.py             # 微信消息防重放、未读角标容错、顺序回执引擎
│   ├── wxui.py             # 基于 AT-SPI D-Bus 与 xdotool/xclip 的 Linux 微信界面适配器
│   ├── manage.py           # 通过 SSH 调用的只读状态查询、暂存文件取回与登录二维码提取
│   └── console.pyw         # Windows Tkinter 管理控制台（支持主机指纹校验、扫码登录与文件取回）
├── deploy/
│   ├── homeprint.service.example    # 高度加固的 systemd 服务模板
│   ├── install.sh                   # NAS 一键初始化脚本（环境变量驱动）
│   ├── run-wechat.sh                # 无特权微信容器启动脚本
│   ├── wechat-start.sh              # 容器内 Xvfb + AT-SPI + 微信守护脚本
│   ├── rollback.sh                  # 安全回退脚本
│   └── console_config.example.json  # Windows 管理端连接配置模板
├── docs/
│   └── USAGE.md            # 家人使用手册与运维排查指南
├── tests/                  # 61 项自动化单元测试（含模拟 IPP 服务器、状态机与安全用例）
├── config.example.env      # 打印机与路径环境变量配置模板
├── requirements.txt
└── LICENSE
```

---

## 快速开始

### 1. 环境准备（NAS 端）

确保你的 Linux / 飞牛 NAS 已具备：
- Python 3.10+ 与 `Pillow`（`python3-pil`）
- `cups-filters`（提供 `/usr/sbin/cupsfilter`）、`ghostscript`（可选 PCLm 回退）、`poppler-utils`（提供 `pdfinfo`）、`libreoffice`
- Docker 与包含 Linux 微信 + `python3-dbus` + `xdotool` + `xclip` + `xvfb` 的基础镜像

### 2. 配置打印机参数

复制配置模板并根据你的局域网环境修改：

```bash
cp config.example.env /vol1/homeprint/config.env
```

编辑 `/vol1/homeprint/config.env`：

```dotenv
HOMEPRINT_ROOT=/vol1/homeprint
HOMEPRINT_PRINTER_URI=ipp://192.168.1.100/ipp/print
HOMEPRINT_PRINTER_MAC=00:11:22:33:44:55
HOMEPRINT_PRINTER_BROADCAST=192.168.1.255
HOMEPRINT_PRINTER_UUID=urn:uuid:your-printer-uuid-here
```

> 建议在家庭路由器中为打印机配置 **DHCP 静态地址绑定**，并用 `ipptool -tv ipp://<打印机IP>/ipp/print get-printer-attributes.test | grep printer-uuid` 获取设备 UUID 填入 `HOMEPRINT_PRINTER_UUID`。

### 3. 配置并启动 systemd 服务与微信容器

1. 参考 `deploy/homeprint.service.example`，将 `YOUR_NAS_USER` / `YOUR_NAS_GROUP` 以及 `IPAddressAllow` 改为你的实际账户和打印机 IP，安装至 `/etc/systemd/system/homeprint.service`。
2. 参考 `deploy/install.sh` 或手动部署目录结构，启动 `homeprint-wechat` 容器与 `homeprint.service`。
3. （可选）在 Windows 电脑复制 `deploy/console_config.example.json` 为 `app/console_config.json`，填入 NAS IP、用户名和 Ed25519 SSH 指纹，双击运行 `app/console.pyw` 即可远程扫码登录小号并查看队列。

完整日常操作与指令说明见 [docs/USAGE.md](docs/USAGE.md)。

---

## 微信交互指令一览

| 发送给微信小号的内容 | 效果 |
| --- | --- |
| 照片 / PDF / Word / Excel / PPT / TXT | 收到带编号回执，**立即按 1 份启动打印**，完成后回传结果 |
| 数字 `1`–`99`（发在文件后） | 设置最近一份文件的目标总份数：提交前合并为单批 `N` 份，提交后自动补印 `N - 已印份数`；重复发同一数字不重打 |
| `清除补印` | 取消最近一份文件的补印资格并清理缓存原件 |
| `双面` / `单面` | 设置下一份文件为双面长边翻页（10 分钟有效）或恢复单面 |
| `只存` / `取消只存` | 下一份支持的附件只存到 NAS（保留 24 小时，电脑管理端取回），不打印 |
| `状态` / `记录` | 查看当前会话最近 4 条任务状态 |
| `帮助` | 获取实时指令提示 |

---

## 运行测试

本仓库内置 **61 项自动化单元测试**（包含本地模拟 IPP 1.1 服务器、多份打印时序交接、旧版 SQLite 自动迁移、Linux 微信未读角标容错、OpenXML 安全拦截等）：

```bash
python3 -m unittest discover -s tests -v
```

> 在 Windows 上运行会自动跳过 4 项依赖 Linux / `pdfinfo` / LibreOffice 的集成用例；在配置完整的 Linux / NAS 上全部 61 项均会执行并通过。

---

## 安全与免责声明

- 本项目仅适用于家庭/个人自用局域网场景，强烈建议使用**专用微信小号**，并严格限制小号的好友列表（所有私聊好友均具备触发打印权限）。
- 请勿将 NAS SSH 端口或旧版远程桌面端口直接暴露在公网。
- 自动化操作依赖 Linux 微信客户端的无障碍界面树，微信客户端升级或风控策略调整可能导致界面交互失效，请留意更新适配。

---

## License

MIT © 2026 [ha0ran](LICENSE)
