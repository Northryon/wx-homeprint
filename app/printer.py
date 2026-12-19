"""HP M233dw 局域网 IPP 客户端。CUPS 只参与转换，不向队列另行投递。"""

import http.client
import ipaddress
import os
from pathlib import Path
import re
import secrets
import signal
import socket
import struct
import subprocess
import tempfile
import time
from urllib.parse import urlsplit


class NotSent(Exception):
    """尚未提交，或打印机明确拒绝。"""


class Uncertain(Exception):
    """可能已被打印机接受，不应自动重发。"""


_PDF, _PWG, _PCLM = "application/pdf", "image/pwg-raster", "application/PCLm"
_MAX_RESPONSE = 1024 * 1024
_PRINT, _VALIDATE, _GET_JOB, _GET_PRINTER = 2, 4, 9, 11
_MODEL_PATTERN = os.environ.get("HOMEPRINT_PRINTER_MODEL_REGEX", r"\bHP\b.*\b(?:M233dw|M232\s*-\s*M?237)\b")
_MODEL = re.compile(_MODEL_PATTERN, re.I) if _MODEL_PATTERN else None


def _attr(tag, name, value):
    """IPP 1.1 采用大端整数，同一属性的后续值名称长度为 0。"""
    name = name.encode("ascii")
    if isinstance(value, int):
        value = struct.pack(">i", value)
    elif isinstance(value, str):
        value = value.encode("utf-8")
    return (struct.pack(">BH", tag, len(name)) + name
            + struct.pack(">H", len(value)) + value)


def _want(*names):
    return b"".join(_attr(0x44, "" if i else "requested-attributes", name)
                    for i, name in enumerate(names))


def _decode(data, request_id, group):
    """只接收目标属性组，拒绝不完整、错序号或混有其他任务的响应。"""
    if len(data) < 9 or len(data) > _MAX_RESPONSE:
        raise ValueError("IPP 响应长度异常")
    major, _, code, rid = struct.unpack_from(">BBHI", data)
    if major not in (1, 2) or rid != request_id:
        raise ValueError("IPP 响应与请求不匹配")
    pos = 8
    result = {}
    current = name = None
    seen = False

    def field():
        nonlocal pos
        if pos + 2 > len(data):
            raise ValueError("IPP 响应不完整")
        length, = struct.unpack_from(">H", data, pos)
        pos += 2 + length
        if pos > len(data):
            raise ValueError("IPP 响应不完整")
        return data[pos-length:pos]

    while pos < len(data):
        tag = data[pos]
        pos += 1
        if tag == 3:
            return code, result
        if tag < 16:
            current, name = tag, None
            if tag == group:
                if seen:
                    raise ValueError("IPP 返回多个属性组")
                seen = True
            continue
        key, value = field(), field()
        if current != group:
            continue
        name = key.decode("ascii") if key else name
        if not name or tag < 0x20:
            continue
        if tag in (0x21, 0x23):
            if len(value) != 4:
                raise ValueError("IPP 整数长度异常")
            value, = struct.unpack(">i", value)
        elif tag == 0x22:
            value = value == b"\x01"
        else:
            value = value.decode("utf-8", errors="replace")
        result.setdefault(name, []).append(value)
    raise ValueError("IPP 响应缺少结束标记")


def _sides(duplex):
    return "two-sided-long-edge" if duplex else "one-sided"


def _count(value):
    if type(value) is not int or not 1 <= value <= 99:
        raise NotSent("打印份数必须为 1 到 99 的整数")
    return value


def _render(cmd, out):
    if os.name != 'posix':
        return subprocess.run(cmd, check=True, timeout=120, stdout=out,
                              stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
    proc = subprocess.Popen(cmd, start_new_session=True, stdout=out,
                            stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
    try:
        rc = proc.wait(timeout=120)
        if rc:
            raise subprocess.CalledProcessError(rc, cmd)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()
        raise


def _convert(pdf, fmt, duplex, target):
    """转换由本机完成。文件经标准输出写入私有临时目录，不打印。"""
    if fmt == _PDF:
        return pdf
    if fmt == _PWG:
        cmd = ["/usr/sbin/cupsfilter", "-i", _PDF, "-m", _PWG,
               "-o", "media=iso_a4_210x297mm", "-o", "PageSize=A4",
               "-o", "print-color-mode=monochrome", "-o", "printer-resolution=600dpi",
               "-o", "sides=" + _sides(duplex), "-o", "fit-to-page", str(pdf)]
        signature = b"RaS2"
    elif fmt == _PCLM:
        cmd = ["/usr/bin/gs", "-q", "-dSAFER", "-dBATCH", "-dNOPAUSE", "-dPDFSTOPONERROR",
               "-sDEVICE=pclm8", "-r600", "-sPAPERSIZE=a4", "-dFIXEDMEDIA", "-dPDFFitPage",
               "-dDuplex=" + str(duplex).lower(), "-dTumble=false", "-sOutputFile=-",
               "-f", str(pdf)]
        signature = b"%PDF-"
    else:
        raise NotSent("不支持的打印格式")
    with target.open("wb") as out:
        _render(cmd, out)
    with target.open("rb") as stream:
        header = stream.read(1800)
        if not header.startswith(signature) or not 100 <= target.stat().st_size <= 512*1024*1024:
            raise ValueError("格式转换输出异常")
        if fmt == _PWG:
            # Bare "media=A4" may silently produce US Letter on Debian.
            expected = (4961, 7016, 0, 8, 8, 4961, 0, 18)
            if (len(header) < 1800 or struct.unpack_from(">II", header, 280) != (600,600)
                    or struct.unpack_from(">8I", header, 376) != expected):
                raise ValueError("PWG 输出不是 A4 600 dpi 灰度图")
    return target


class Printer:
    def __init__(self, uri="ipp://192.168.1.100/ipp/print", mac="00:11:22:33:44:55",
                 broadcast="192.168.1.255", uuid=None):
        self.uuid = uuid
        u = urlsplit(uri)
        ip = ipaddress.IPv4Address(u.hostname)
        if (u.scheme != "ipp" or u.username is not None or u.query or u.fragment
                or u.path != "/ipp/print" or not (ip.is_private or ip.is_link_local)
                or ip.is_unspecified or ip.is_reserved):
            raise ValueError("需配置局域网 IPP 地址，路径为 /ipp/print")
        self.uri, self.host, self.port, self.path = uri, str(ip), u.port or 631, u.path
        raw_macs = [m.strip() for m in (mac.split(",") if isinstance(mac, str) else mac) if m.strip()]
        self.macs = [bytes.fromhex(m.replace(":", "").replace("-", "")) for m in raw_macs]
        if not self.macs or any(len(m) != 6 for m in self.macs):
            raise ValueError("打印机 MAC 地址无效")
        self.mac = self.macs[0]
        self.broadcast = str(ipaddress.IPv4Address(broadcast))

    def _request(self, op, attrs, stream=None):
        rid = secrets.randbelow(0x7fffffff) + 1
        body = (struct.pack(">BBHIB", 1, 1, op, rid, 1)
                + _attr(0x47, "attributes-charset", "utf-8")
                + _attr(0x48, "attributes-natural-language", "en")
                + _attr(0x45, "printer-uri", self.uri) + attrs + b"\x03")
        size = len(body) + (os.fstat(stream.fileno()).st_size if stream else 0)
        conn = http.client.HTTPConnection(self.host, self.port, timeout=4)
        try:
            # 在发送任何请求头之前区分无法连接，发送之后绝不重试 Print-Job。
            try:
                conn.connect()
            except OSError as exc:
                if op == _PRINT:
                    raise NotSent("无法连接打印机，文件未发送") from exc
                raise
            if stream:
                conn.sock.settimeout(90)
            conn.request("POST", self.path, body=body,
                         headers={"Content-Type": "application/ipp", "Connection": "close",
                                  "Content-Length": str(size)})
            if stream:
                conn.send(stream)
            response = conn.getresponse()
            if response.status != 200 or response.headers.get_content_type() != "application/ipp":
                raise OSError("打印机未返回有效的 IPP 响应")
            return _decode(response.read(_MAX_RESPONSE + 1), rid, 4 if op == _GET_PRINTER else 2)
        finally:
            conn.close()

    def probe(self):
        code, attrs = self._request(_GET_PRINTER, _want(
            "printer-make-and-model", "printer-uuid", "printer-state", "printer-state-reasons",
            "printer-is-accepting-jobs", "document-format-supported", "sides-supported"))
        if code >= 0x100:
            raise OSError(f"打印机查询出错（IPP {code:04x}）")
        model = attrs.get("printer-make-and-model", [""])[0]
        if _MODEL and not _MODEL.search(model):
            raise NotSent("设备型号与配置的打印机不符，已停止发送")
        device = attrs.get("printer-uuid", [""])[0]
        if self.uuid and device != self.uuid:
            raise NotSent("打印机设备编号不符，已停止发送")
        return {"model": model, "uuid": device, "state": attrs.get("printer-state", [None])[0],
                "reasons": attrs.get("printer-state-reasons", []),
                "accepting": attrs.get("printer-is-accepting-jobs", [True])[0],
                "formats": attrs.get("document-format-supported", []),
                "sides": attrs.get("sides-supported", [])}

    def _wake(self):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as udp:
                udp.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                targets = []
                for addr in (self.broadcast, "255.255.255.255", self.host):
                    if addr not in targets:
                        targets.append(addr)
                for mac in self.macs:
                    packet = b"\xff" * 6 + mac * 16
                    for addr in targets:
                        for port in (9, 7):
                            try:
                                udp.sendto(packet, (addr, port))
                            except OSError:
                                pass
        except OSError:
            pass
        for port in (9100, self.port, 80):
            try:
                with socket.create_connection((self.host, port), timeout=1.5):
                    break
            except OSError:
                pass

    def _ready(self):
        for attempt in range(15):
            try:
                info = self.probe()
                if not info["accepting"] or info["state"] == 5:
                    raise NotSent("打印机已暂停或拒收任务，请检查纸张和面板")
                return info
            except (OSError, http.client.HTTPException, ValueError):
                if attempt in (0, 4, 9):
                    self._wake()
                if attempt < 14:
                    time.sleep(2)
        raise NotSent("打印机离线或未能唤醒，文件未发送")

    @staticmethod
    def _formats(info, duplex):
        if info["sides"] and _sides(duplex) not in info["sides"]:
            raise NotSent("打印机不支持所选单双面设置")
        offered = {fmt.lower() for fmt in info["formats"]}
        formats = [f for f in (_PDF, _PWG, _PCLM) if f.lower() in offered]
        if not formats:
            raise NotSent("打印机未声明支持 PDF、PWG Raster 或 PCLm")
        return formats

    @staticmethod
    def _options(title, fmt, duplex, copies=1):
        # fidelity 属于操作属性。copies 属于任务属性，按 IPP integer 编码。
        fidelity = _attr(0x22, "ipp-attribute-fidelity", b"\x01") if copies > 1 else b""
        count = _attr(0x21, "copies", copies) if copies > 1 else b""
        return (_attr(0x42, "requesting-user-name", "homeprint")
                + _attr(0x42, "job-name", title[:63] or "homeprint")
                + _attr(0x49, "document-format", fmt) + fidelity
                + b"\x02" + _attr(0x44, "media", "iso_a4_210x297mm")
                + _attr(0x44, "sides", _sides(duplex)) + count)

    def validate(self, duplex=False, copies=1):
        """仅发 Validate-Job，不发送文件、不创建任务。"""
        copies = _count(copies)
        fmt = self._formats(self.probe(), duplex)[0]
        code, _ = self._request(_VALIDATE, self._options("check", fmt, duplex, copies))
        if code >= 0x100 or (copies > 1 and code != 0):
            raise NotSent(f"打印参数校验失败（IPP {code:04x}）")
        return {"format": fmt, "ipp_status": code}

    def submit(self, pdf: Path, title: str, duplex: bool = False, copies=1) -> int:
        """copies 可为整数或无参函数。文件准备完毕后才调用函数，锁定本次提交的份数。"""
        sent = False
        try:
            if not callable(copies):
                _count(copies)
            pdf = Path(pdf).resolve(strict=True)
            with pdf.open("rb") as src:
                if src.read(5) != b"%PDF-":
                    raise NotSent("文件不是有效的 PDF")
            formats = self._formats(self._ready(), duplex)
            with tempfile.TemporaryDirectory(prefix="homeprint-") as tmp:
                for fmt in formats:
                    try:
                        path = _convert(pdf, fmt, duplex, Path(tmp) / "data")
                        break
                    except (OSError, ValueError, subprocess.SubprocessError):
                        continue  # 仅在本地转换阶段可尝试另一种格式
                else:
                    raise NotSent("打印格式转换失败，文件未发送")
                with path.open("rb") as stream:
                    # 不在格式回退循环中调用。此处之后不再唤醒、转换或重试。
                    count = _count(copies()) if callable(copies) else copies
                    attrs = self._options(title, fmt, duplex, count)
                    sent = True
                    code, attrs = self._request(_PRINT, attrs, stream)
                if 0x400 <= code < 0x600:
                    raise NotSent(f"打印机拒绝任务（IPP {code:04x}）")
                if count > 1 and (code != 0 or attrs.get("copies", [count]) != [count]):
                    raise Uncertain("打印机未确认指定份数，请核对出纸情况，未自动重发")
                ids = attrs.get("job-id", [])
                if code >= 0x100 or len(ids) != 1 or type(ids[0]) is not int or ids[0] <= 0:
                    raise Uncertain("未收到有效任务编号，请检查打印机，未自动重发")
                return ids[0]
        except (NotSent, Uncertain):
            raise
        except Exception as exc:
            if sent:
                raise Uncertain("发送中断，请检查打印机，未自动重发") from exc
            raise NotSent("文件读取或打印准备失败") from exc

    def status(self, job_id: int, title=None):
        code, attrs = self._request(_GET_JOB, _attr(0x21, "job-id", job_id)
                                    + _attr(0x42, "requesting-user-name", "homeprint")
                                    + _want("job-id", "job-name", "job-state", "job-state-reasons"))
        if code >= 0x100 or attrs.get("job-id") != [job_id]:
            return "unknown", "打印机未返回该任务的状态"
        if title and attrs.get("job-name") != [title]:
            return "unknown", "任务名称未能核对，未自动重发"
        states = attrs.get("job-state", [])
        state = states[0] if len(states) == 1 else None
        reasons = set(attrs.get("job-state-reasons", []))
        if state == 7:
            return "failed", "打印任务已取消"
        if state == 8:
            return "failed", "打印任务已中止"
        if state == 9:
            if any(re.search(r"error|aborted|canceled|failure", r) for r in reasons):
                return "failed", "打印机报告任务出错，请核对出纸情况"
            if reasons - {"none", "job-completed-successfully", "job-restartable",
                          "job-completed-with-warnings"}:
                return "unknown", "打印机未确认实际完成，请核对出纸情况"
            if "job-completed-with-warnings" in reasons:
                return "completed", "打印完成，打印机有警告，请核对出纸情况"
            return "completed", "打印完成"
        if state in (3, 4, 5, 6):
            return "printing", {3: "等待打印", 4: "任务暂挂", 5: "打印中",
                                6: "打印暂停，请查看打印机面板"}[state]
        return "unknown", "无法确认任务状态"
