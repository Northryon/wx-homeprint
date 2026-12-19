"""Convert one trusted-sender attachment in a disposable, per-job directory."""

import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import tempfile
from xml.etree import ElementTree
import zipfile


_MIB = 1024 * 1024
_PHOTOS = {".jpg": "JPEG", ".jpeg": "JPEG", ".jfif": "JPEG", ".png": "PNG",
           ".bmp": "BMP", ".webp": "WEBP", ".tiff": "TIFF", ".tif": "TIFF"}
_OPEN_XML = {".docx": "word/document.xml", ".xlsx": "xl/workbook.xml",
             ".pptx": "ppt/presentation.xml"}
SUPPORTED = frozenset({*_PHOTOS, *_OPEN_XML, ".doc", ".xls", ".ppt", ".txt", ".pdf"})
_PROFILE = """<?xml version="1.0" encoding="UTF-8"?>
<oor:items xmlns:oor="http://openoffice.org/2001/registry">
 <item oor:path="/org.openoffice.Office.Common/Security/Scripting">
  <prop oor:name="DisableMacrosExecution" oor:op="fuse"><value>true</value></prop>
  <prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop>
  <prop oor:name="BlockUntrustedRefererLinks" oor:op="fuse"><value>true</value></prop>
  <prop oor:name="DisableActiveContent" oor:op="fuse"><value>true</value></prop>
 </item>
 <item oor:path="/org.openoffice.Office.Writer/Content/Update">
  <prop oor:name="Link" oor:op="fuse"><value>2</value></prop>
  <prop oor:name="Field" oor:op="fuse"><value>false</value></prop>
  <prop oor:name="Chart" oor:op="fuse"><value>false</value></prop>
 </item>
 <item oor:path="/org.openoffice.Office.Calc/Content/Update">
  <prop oor:name="Link" oor:op="fuse"><value>1</value></prop>
 </item>
</oor:items>"""


class _InvalidFile(ValueError):
    pass


def _check_package(source: Path, ext: str):
    with zipfile.ZipFile(source) as archive:
        members = archive.infolist()
        if len(members) > 4096 or sum(item.file_size for item in members) > 128 * _MIB:
            raise _InvalidFile("文档解压后过大，请拆分或转为 PDF。")
        if not {"[Content_Types].xml", _OPEN_XML[ext]} <= set(archive.namelist()):
            raise _InvalidFile("文档内容与扩展名不符。")
        seen = set()
        for item in members:
            name = item.filename.lower()
            if (item.flag_bits & 1 or item.compress_type not in (0, 8) or
                    item.file_size > 64 * _MIB or
                    item.file_size > max(_MIB, item.compress_size * 400)):
                raise _InvalidFile("文档已加密或压缩比例异常。")
            if (name in seen or name.startswith("/") or ".." in name.split("/") or
                    "\\" in name or ":" in name or "vbaproject" in name or
                    "/activex/" in name or "/externallinks/" in name):
                raise _InvalidFile("文档包含宏、外部数据或不安全的压缩内容，请转成 PDF。")
            seen.add(name)
            if name.endswith(".rels") or name == "[content_types].xml":
                if item.file_size > 2 * _MIB:
                    raise _InvalidFile("文档关系表过大。")
                data = archive.read(item)
                if b"\0" in data or b"<!DOCTYPE" in data or b"macroenabled" in data.lower():
                    raise _InvalidFile("文档包含宏或不受支持的 XML。")
                for node in ElementTree.fromstring(data):
                    if (node.get("TargetMode", "").lower() == "external" and
                            not node.get("Type", "").endswith("/hyperlink")):
                        raise _InvalidFile("文档包含外部资源，请先转成 PDF。")


def _photo(source: Path, output: Path, ext: str):
    from PIL import Image, ImageOps

    with Image.open(source, formats=[_PHOTOS[ext]]) as image:
        if image.width * image.height > 64_000_000 or getattr(image, "n_frames", 1) != 1:
            raise _InvalidFile("请发送单张、6400 万像素以内的静态图片。")
        image.draft("RGB", (2100, 2100))
        oriented = ImageOps.exif_transpose(image)
        # 254 dpi gives precisely ten pixels per mm. Keep an 8 mm safe border.
        w, h = (2970, 2100) if oriented.width > oriented.height else (2100, 2970)
        page = Image.new("RGB", (w, h), "white")
        scale = min((w - 160) / oriented.width, (h - 160) / oriented.height)
        size = tuple(max(1, round(side * scale)) for side in oriented.size)
        photo = oriented.convert("RGBA").resize(size, Image.Resampling.LANCZOS)
        page.paste(photo, ((w - photo.width) // 2, (h - photo.height) // 2), photo)
        page.save(output, "PDF", resolution=254.0, quality=94)


def _office(source: Path, work: Path, ext: str):
    args = []
    if ext in _OPEN_XML:
        _check_package(source, ext)
    elif ext == ".txt":
        data = source.read_bytes()
        if len(data) > _MIB or b"\0" in data:
            raise _InvalidFile("文本文件过大或含有二进制内容，请转成 PDF。")
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("gb18030")
        source = work / "text.txt"
        source.write_text(text, encoding="utf-8-sig")
        args = ["--infilter=Text (encoded):UTF8,LF,,"]
    else:
        with source.open("rb") as file:
            if file.read(8) != bytes.fromhex("d0cf11e0a1b11ae1"):
                raise _InvalidFile("旧版 Office 文档格式无效，请转为 PDF。")
    office = shutil.which("libreoffice") or shutil.which("soffice")
    if not office:
        raise _InvalidFile("NAS 缺少 LibreOffice，请发送 PDF。")
    profile = work / "profile"
    (profile / "user").mkdir(parents=True)
    (profile / "user/registrymodifications.xcu").write_text(_PROFILE, encoding="utf-8")
    out = work / "out"
    out.mkdir()
    tool = subprocess.run(
        [office, f"-env:UserInstallation={profile.as_uri()}", "--headless",
         "--norestore", "--nodefault", "--nologo", *args, "--convert-to", "pdf",
         "--outdir", str(out), str(source)],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    pdf = out / (source.stem + ".pdf")
    if tool.returncode or not pdf.is_file() or pdf.is_symlink():
        raise _InvalidFile("文档转换失败，可能已损坏、加密或超出资源限制，请转成 PDF。")
    return pdf


def _pages(pdf: Path, limit: int) -> int:
    with pdf.open("rb") as stream:
        if stream.read(5) != b"%PDF-" or pdf.stat().st_size > 96 * _MIB:
            raise _InvalidFile("PDF 格式无效或转换结果过大。")
    if not shutil.which("pdfinfo"):
        raise _InvalidFile("NAS 缺少 pdfinfo，无法校验 PDF。")
    result = subprocess.run(["pdfinfo", "-f", "1", "-l", str(limit), str(pdf)],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            stdin=subprocess.DEVNULL)
    # Metadata precedes the actual page and encryption fields; use the last values.
    counts = re.findall(rb"^Pages:\s+(\d+)\s*$", result.stdout, re.M)
    encrypted = re.findall(rb"^Encrypted:\s+(\w+)", result.stdout, re.M)
    if result.returncode or not counts or encrypted[-1:] != [b"no"]:
        raise _InvalidFile("无法读取 PDF，请检查文件是否损坏或加密。")
    count = int(counts[-1])
    if not 1 <= count <= limit:
        raise _InvalidFile(f"文件共 {count} 页，每次限印 {limit} 页，请拆分文件。")
    sizes = re.findall(rb"^Page\s+\d+ size:\s+([\d.]+) x ([\d.]+) pts", result.stdout, re.M)
    if len(sizes) != count or any(not 1 <= float(n) <= 2400 for pair in sizes for n in pair):
        raise _InvalidFile("PDF 页面尺寸异常，请转为 A4。")
    return count


def _worker(source: Path, work: Path, limit: int):
    if sys.platform == "linux":
        import resource
        for kind, cap in [(resource.RLIMIT_AS, 2048 * _MIB), (resource.RLIMIT_CPU, 60),
                          (resource.RLIMIT_FSIZE, 96 * _MIB), (resource.RLIMIT_CORE, 0)]:
            hard = resource.getrlimit(kind)[1]
            value = cap if hard == resource.RLIM_INFINITY else min(cap, hard)
            resource.setrlimit(kind, (value, value))
    ext = source.suffix.lower()
    result = work / "print.pdf"
    if ext in _PHOTOS:
        _photo(source, result, ext)
    elif ext == ".pdf":
        shutil.copyfile(source, result)
    else:
        _office(source, work, ext).rename(result)
    return _pages(result, limit)


def convert_file(source: Path, directory: Path, max_pages: int = 30) -> tuple[Path, int]:
    """Return a validated PDF and page count. Caller owns and removes directory."""
    if source.suffix.lower() not in SUPPORTED:
        raise _InvalidFile("暂不支持此格式，请发送 PDF、Office 文档或普通照片。")
    if not isinstance(max_pages, int) or not 1 <= max_pages <= 1000:
        raise _InvalidFile("打印页数上限无效。")
    try:
        if source.is_symlink() or not source.is_file() or not 0 < source.stat().st_size <= 25 * _MIB:
            raise _InvalidFile("文件为空、无法读取或超过 25 MiB。")
        work = Path(tempfile.mkdtemp(dir=directory, prefix="convert-")).resolve()
        # Use a separate process so even a stuck image decoder is subject to the deadline.
        env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR") if key in os.environ}
        env.update(HOME=str(work), TMPDIR=str(work), TEMP=str(work), TMP=str(work),
                   LANG="C.UTF-8", LC_ALL="C.UTF-8", SAL_USE_VCLPLUGIN="svp",
                   MALLOC_ARENA_MAX="2", OMP_NUM_THREADS="1")
        process = subprocess.Popen(
            [sys.executable, "-B", str(Path(__file__).resolve()), str(source.resolve()), str(max_pages)],
            cwd=work, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, start_new_session=os.name == "posix",
        )
        try:
            raw, _ = process.communicate(timeout=90)
        except subprocess.TimeoutExpired:
            if os.name == "posix":
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                process.kill()
            process.wait()
            raise _InvalidFile("文件转换超时，请缩小文件或发送 PDF。") from None
        if process.returncode or not raw:
            raise _InvalidFile("转换进程异常或超出资源限制。")
        reply = json.loads(raw)
        if "error" in reply:
            raise _InvalidFile(reply["error"])
        return work / "print.pdf", reply["pages"]
    except OSError:
        raise _InvalidFile("转换目录或文件无法访问，请检查 NAS 存储空间。") from None


if __name__ == "__main__":
    try:
        pages = _worker(Path(sys.argv[1]), Path.cwd(), int(sys.argv[2]))
        print(json.dumps({"pages": pages}))
    except _InvalidFile as exc:
        print(json.dumps({"error": str(exc)}))
    except Exception:
        print(json.dumps({"error": "文件无法转换，请检查格式、文件完整性或改发 PDF。"}))
