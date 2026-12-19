# wx-homeprint 使用与维护指南

## 家人日常使用

在微信里给家庭打印专用小号发**私聊**即可，无需安装任何额外软件或绑定个人机器人。Windows / Mac 电脑可以完全关机，只需保持 NAS、微信小号与局域网打印机在线。

| 发给小号的内容 | 结果 |
| --- | --- |
| 普通照片、PDF、Word、Excel、PowerPoint、TXT | 收到带编号的接收回执，立即按 1 份开始打印，完成后收到打印结果 |
| 数字 `1`–`99`（发在文件之后） | 设置最近一份文件的目标总份数：首批尚未提交时直接一次打 `N` 份；已提交或已完成第 1 份时自动补印剩余 `N - 已印份数`；重复发相同数字不会多打 |
| `清除补印` | 取消最近一份文件的补印资格并清理原件缓存（已排队的任务仍会执行） |
| `双面` | 等回执后再发文档，下一份使用长边翻页，设置有效 10 分钟 |
| `单面` | 恢复默认单面打印 |
| `只存` | 等回执后再发下一份支持的附件，仅存入 NAS 供电脑取回，24 小时后自动到期清理，不打印 |
| `取消只存` | 取消尚未使用的暂存设置 |
| `状态` 或 `记录` | 查看当前私聊会话最近 4 条任务 |
| `帮助` | 查看操作提示 |

### 格式与限制
- 单文件上限 **25 MiB**，单次打印上限 **30 页**。
- 支持格式：`.pdf`、`.doc/.docx`、`.xls/.xlsx`、`.ppt/.pptx`、`.txt`，以及 JPEG、PNG、WebP、BMP、单页 TIFF（手机 HEIC 照片请先转为 JPEG）。
- Office 文档由 NAS 上的 LibreOffice 隔离沙箱转为 PDF，对版式要求极高时建议直接发 PDF。照片会自动依据 EXIF 摆正、保留安全白边并等比居中缩放至 A4。
- 默认打印模式下，同一会话 2 分钟内重复发送内容完全相同的文件会被去重拦截；如需多份，直接发送目标份数数字即可。

---

## Windows 电脑管理端（`app/console.pyw`）

1. 复制 `deploy/console_config.example.json` 为 `app/console_config.json`，填入你的 NAS 局域网 IP、账号与 SSH Ed25519 公钥 SHA-256 指纹（Base64）。
   获取 NAS SSH 指纹命令（在 NAS 上执行）：
   ```bash
   ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub | awk '{print $2}' | sed 's/^SHA256://'
   ```
2. 安装依赖 `pip install paramiko` 后，运行 `pythonw app/console.pyw`。
3. 输入 NAS 密码（密码仅在内存中用于本次 SSH 认证，不落盘），点击「连接 / 刷新」即可查看微信在线状态、打印队列、任务份数与状态详情。
4. 功能按钮：
   - **微信登录**：当小号掉线时，远程截取登录窗口二维码（不暴露聊天桌面）供手机扫码确认。
   - **取回选中的暂存文件**：将通过「只存」指令传到 NAS 的文件安全拉回本地保存。

---

## NAS 运维检查命令

通过 SSH 登录 NAS 后可执行以下只读巡检命令：

```bash
sudo systemctl status homeprint.service --no-pager
sudo docker inspect homeprint-wechat --format '{{.State.Status}} / {{.State.Health.Status}}'
sudo python3 -B /vol1/homeprint/app/service.py status
sudo cat /vol1/homeprint/bridge/wechat.json
```

### 常见排查
- **没有收到接收回执**：先在私聊发「状态」。若无回复，检查 `wechat.json` 是否为 `online`，确认微信客户端已自动下载文件且未被弹窗遮挡。
- **打印机离线 / 未唤醒**：检查打印机供电、Wi-Fi 连接及路由器 DHCP 静态地址绑定；确认 `config.env` 中的 `HOMEPRINT_PRINTER_URI`、`HOMEPRINT_PRINTER_MAC` 和 `HOMEPRINT_PRINTER_BROADCAST` 正确无误。
- **状态显示「待核对」**：表示任务发送过程中连接中断或打印机返回了不明确状态。为防止反复出纸浪费纸张，程序**不会自动重发**，请先查看实际出纸情况再决定是否重新发送。
- **同名好友或群聊**：系统仅响应唯一匹配的好友私聊，请给同名好友设置不同备注。
