import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))

import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from PIL import Image

import convert


class Conversion(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    @unittest.skipUnless(shutil.which("pdfinfo"), "pdfinfo not installed")
    def test_photo_oriented_a4(self):
        path = self.root / "photo.JPG"
        exif = Image.Exif()
        exif[274] = 6
        Image.new("RGB", (400, 300), "black").save(path, exif=exif)
        out, pages = convert.convert_file(path, self.root)
        self.assertEqual(pages, 1)
        self.assertIn(self.root.resolve(), out.parents)
        info = subprocess.check_output(["pdfinfo", str(out)])
        self.assertRegex(info, rb"Page size:\s+595\.\d+ x 841\.\d+ pts")

    def test_photo_alpha_white_centered_landscape(self):
        path = self.root / "photo.png"
        pic = Image.new("RGBA", (200, 100))
        pic.paste("black", (50, 0, 150, 100))
        pic.save(path)
        with patch.object(Image.Image, "save", autospec=True) as save:
            convert._photo(path, self.root / "out.pdf", ".png")
        page = save.call_args.args[0]
        self.assertEqual(page.size, (2970, 2100))
        self.assertEqual(page.getpixel((500, 1050)), (255, 255, 255))
        self.assertEqual(page.getpixel((1485, 1050)), (0, 0, 0))
        self.assertEqual(page.getpixel((1485, 250)), (255, 255, 255))

    @unittest.skipUnless(shutil.which("pdfinfo"), "pdfinfo not installed")
    def test_multipage_limit(self):
        path = self.root / "document.pdf"
        image = Image.new("RGB", (100, 100), "red")
        image.save(path, save_all=True, append_images=[image])
        out, pages = convert.convert_file(path, self.root, 2)
        self.assertEqual(pages, 2)
        self.assertEqual(path.read_bytes(), out.read_bytes())
        with self.assertRaisesRegex(ValueError, "限印 1 页"):
            convert.convert_file(path, self.root, 1)

    def test_invalid_inputs(self):
        for ext in ("exe", "docm", "jpg", "pdf", "docx", "xls"):
            path = self.root / ("bad." + ext)
            path.write_bytes(b"invalid")
            with self.subTest(ext=ext), self.assertRaises(ValueError):
                convert.convert_file(path, self.root)
        path = self.root / "big.pdf"
        with path.open("wb") as stream:
            stream.truncate(25 * 1024 ** 2 + 1)
        with self.assertRaisesRegex(ValueError, "25 MiB"):
            convert.convert_file(path, self.root)

    def test_office_rejects_risky_zip(self):
        path = self.root / "test.docx"
        for name, data in [
            ("word/vbaProject.bin", b"demo"),
            ("../bad", b"bad"),
            ("word/large", b"0" * 2_000_000),
            ("word/_rels/document.xml.rels",
             b'<Relationships><Relationship TargetMode="External" Type="image"/></Relationships>'),
        ]:
            with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr("[Content_Types].xml", "<Types/>")
                z.writestr("word/document.xml", "<document/>")
                z.writestr(name, data)
            with self.subTest(name=name), self.assertRaises(ValueError):
                convert._check_package(path, ".docx")

    def test_office_isolated_profile(self):
        path = self.root / "utf8.txt"
        path.write_text("中文打印", encoding="utf-8")
        with patch.object(shutil, "which", return_value="soffice"), \
                patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 1)) as run:
            with self.assertRaisesRegex(ValueError, "文档转换失败"):
                convert._office(path, self.root, ".txt")
        args = run.call_args.args[0]
        self.assertIn("-env:UserInstallation=" + (self.root / "profile").as_uri(), args)
        xcu = (self.root / "profile/user/registrymodifications.xcu").read_text(encoding="utf-8")
        self.assertRegex(xcu, 'DisableMacrosExecution".*<value>true')
        self.assertEqual(len(re.findall(r'oor:name="Link"', xcu)), 2)

    def test_timeout(self):
        source = self.root / "test.pdf"
        source.write_bytes(b"%PDF-1.4")
        with patch.object(subprocess, "Popen") as popen, patch.object(os, "killpg", create=True) as kill:
            child = popen.return_value
            child.communicate.side_effect = subprocess.TimeoutExpired("worker", 90)
            with self.assertRaisesRegex(ValueError, "超时"):
                convert.convert_file(source, self.root)
            (kill if os.name == "posix" else child.kill).assert_called_once()
            child.wait.assert_called_once()

    @unittest.skipUnless(shutil.which("libreoffice") or shutil.which("soffice"),
                         "LibreOffice not installed")
    def test_real_office(self):
        source = self.root / "sample.txt"
        source.write_text("家庭打印测试 HomePrint", encoding="utf-8")
        out, count = convert.convert_file(source, self.root)
        self.assertEqual(count, 1)
        if shutil.which("pdftotext"):
            content = subprocess.check_output(["pdftotext", str(out), "-"]).decode("utf-8")
            self.assertIn("家庭打印测试", "".join(content.split()))


if __name__ == "__main__":
    unittest.main()
