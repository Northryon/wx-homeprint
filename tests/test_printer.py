import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))

"""只使用本机回环模拟 IPP 和 mock，不连接或唤醒真实设备。"""

from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import socket
import struct
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import printer as ip


class FakeHP(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        data = self.rfile.read(int(self.headers["Content-Length"]))
        _, _, op, rid = struct.unpack_from(">BBHI", data)
        server = self.server
        server.requests.append((op, self.path, data))
        response = struct.pack(">BBHI", 1, 1, 0, rid)
        response += b"\x01" + ip._attr(0x47, "attributes-charset", "utf-8")
        if op == 11:
            response += (b"\x04" + ip._attr(0x41, "printer-make-and-model", server.model)
                         + ip._attr(0x23, "printer-state", 3)
                         + ip._attr(0x22, "printer-is-accepting-jobs", b"\x01")
                         + ip._attr(0x49, "document-format-supported", "application/pdf")
                         + ip._attr(0x49, "", "image/pwg-raster"))
        elif op == 2 and server.drop:
            self.connection.shutdown(socket.SHUT_RDWR)
            return
        elif op in (2, 9):
            response += (b"\x02" + ip._attr(0x21, "job-id", 27)
                         + ip._attr(0x23, "job-state", 9 if op == 9 else 3)
                         + ip._attr(0x44, "job-state-reasons", "none"))
        response += b"\x03"
        self.send_response(200)
        self.send_header("Content-Type", "application/ipp")
        self.send_header("Content-Length", str(len(response)))
        self.end_headers()
        self.wfile.write(response)


class TestPrinter(unittest.TestCase):
    def setUp(self):
        self.server = HTTPServer(("127.0.0.1", 0), FakeHP)
        self.server.model = "HP LaserJet MFP M232-M237"
        self.server.drop = False
        self.server.requests = []
        thread = threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)
        self.p = ip.Printer(f"ipp://127.0.0.1:{self.server.server_port}/ipp/print",
                            broadcast="127.0.0.1")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.pdf = Path(tmp.name) / "样张.pdf"
        self.pdf.write_bytes(b"%PDF-1.7\n%fake\n%%EOF")

    def test_roundtrip(self):
        self.assertEqual(self.p.probe()["formats"], ["application/pdf", "image/pwg-raster"])
        job = self.p.submit(self.pdf, "双面照片", True)
        self.assertEqual(job, 27)
        self.assertEqual(self.p.status(job), ("completed", "打印完成"))
        self.assertEqual([r[0] for r in self.server.requests], [11, 11, 2, 9])
        _, path, data = self.server.requests[2]
        self.assertEqual(path, "/ipp/print")
        self.assertIn("双面照片".encode(), data)
        self.assertIn(b"two-sided-long-edge", data)
        self.assertIn(b"iso_a4_210x297mm", data)
        self.assertTrue(data.endswith(b"\x03" + self.pdf.read_bytes()))
        self.assertNotIn(b"ipp-attribute-fidelity", data)
        self.assertNotIn(b"copies", data)

    def test_native_copies_and_validate(self):
        for count in (10, 9, 99):
            with self.subTest(count=count):
                self.server.requests.clear()
                self.assertEqual(self.p.validate(True, copies=count)["ipp_status"], 0)
                self.assertEqual(self.p.submit(self.pdf, "copies-test", True, copies=count), 27)
                self.assertEqual([r[0] for r in self.server.requests], [11, 4, 11, 2])
                for op, _, data in self.server.requests[1::2]:
                    boundary = data.index(b"\x02" + ip._attr(0x44, "media", "iso_a4_210x297mm"))
                    self.assertIn(ip._attr(0x22, "ipp-attribute-fidelity", b"\x01"), data[:boundary])
                    self.assertIn(b"two-sided-long-edge", data[boundary:])
                    self.assertIn(b"\x21\x00\x06copies\x00\x04" + struct.pack(">i", count),
                                  data[boundary:])
                    self.assertEqual(data.count(b"%PDF"), int(op == 2))

    def test_count_committed_once_after_render_and_open(self):
        info = self.p.probe()
        info["formats"] = ["image/pwg-raster", "application/PCLm"]
        events = []
        original_open = Path.open
        original_request = self.p._request
        streams = []

        def render(cmd, out):
            if cmd[0].endswith("cupsfilter"):
                events.append("pwg-failed")
                raise FileNotFoundError
            out.write(b"%PDF-1.7\n%PCLm" + b"." * 300)
            events.append("converted")

        def observe_open(path, *args, **kwargs):
            stream = original_open(path, *args, **kwargs)
            if path.name == "data" and stream.mode == "rb":
                streams.append(stream)
            return stream

        def reserve():
            self.assertFalse(streams[-1].closed)
            events.append("reserve")
            return 9

        def request(op, attrs, stream=None):
            self.assertIs(stream, streams[-1])
            events.append("send")
            return original_request(op, attrs, stream)

        with patch.object(self.p, "_ready", side_effect=lambda: events.append("awake") or info), \
             patch("printer._render", side_effect=render), patch.object(Path, "open", observe_open), \
             patch.object(self.p, "_request", side_effect=request):
            self.assertEqual(self.p.submit(self.pdf, "extra", copies=reserve), 27)
        self.assertEqual(events, ["awake", "pwg-failed", "converted", "reserve", "send"])
        self.assertIn(ip._attr(0x21, "copies", 9), self.server.requests[-1][2])

    def test_invalid_count_never_sent(self):
        for count in (True, False, None, -1, 0, 100, 10.0, "10"):
            with self.subTest(count=count):
                with self.assertRaises(ip.NotSent):
                    self.p.validate(copies=count)
                with self.assertRaises(ip.NotSent):
                    self.p.submit(self.pdf, "invalid", copies=count)
        self.assertFalse(self.server.requests)
        for callback in (Mock(side_effect=RuntimeError), Mock(return_value=False),
                         Mock(return_value=100), Mock(return_value=0)):
            with self.assertRaises(ip.NotSent):
                self.p.submit(self.pdf, "invalid", copies=callback)
            callback.assert_called_once_with()
        self.assertEqual([r[0] for r in self.server.requests], [11] * 4)

    def test_no_reservation_on_preparation_failure(self):
        reserve = Mock(return_value=10)
        with patch("printer._convert", side_effect=ValueError), self.assertRaises(ip.NotSent):
            self.p.submit(self.pdf, "invalid", copies=reserve)
        with patch("printer._convert", return_value=self.pdf.with_suffix(".missing")), \
             self.assertRaises(ip.NotSent):
            self.p.submit(self.pdf, "missing", copies=reserve)
        reserve.assert_not_called()
        self.assertEqual([r[0] for r in self.server.requests], [11, 11])

    def test_uncertain_count_never_resubmitted(self):
        info = self.p.probe()
        for code, attrs in ((1, {"job-id": [27]}), (2, {"job-id": [27]}),
                            (0, {"job-id": [27], "copies": [1]})):
            reserve = Mock(return_value=10)
            with patch.object(self.p, "_ready", return_value=info), \
                 patch.object(self.p, "_request", return_value=(code, attrs)) as post, \
                 self.assertRaises(ip.Uncertain):
                self.p.submit(self.pdf, "test", copies=reserve)
            reserve.assert_called_once_with()
            post.assert_called_once()
        with patch.object(self.p, "probe", return_value=info), \
             patch.object(self.p, "_request", return_value=(1, {})), self.assertRaises(ip.NotSent):
            self.p.validate(copies=10)
        self.server.drop = True
        reserve = Mock(return_value=10)
        with self.assertRaises(ip.Uncertain):
            self.p.submit(self.pdf, "test", copies=reserve)
        reserve.assert_called_once_with()
        self.assertEqual([r[0] for r in self.server.requests], [11, 11, 2])

    def test_validate_no_submission(self):
        self.server.model = "HP LaserJet MFP M233dw"
        self.assertEqual(self.p.validate()["format"], "application/pdf")
        self.assertEqual([r[0] for r in self.server.requests], [11, 4])
        self.assertNotIn(b"%PDF", self.server.requests[-1][-1])

    def test_wrong_model_never_sent(self):
        for model in ("HP DeskJet M233", "EPSON M233dw", "HP M233dwXX", ""):
            self.server.model = model
            with self.assertRaises(ip.NotSent):
                self.p.submit(self.pdf, "wrong")
        self.assertEqual([r[0] for r in self.server.requests], [11] * 4)

    def test_lost_response_no_resend(self):
        self.server.drop = True
        with self.assertRaises(ip.Uncertain):
            self.p.submit(self.pdf, "send")
        self.assertEqual([r[0] for r in self.server.requests], [11, 2])

    def test_missing_id_and_refusal(self):
        for reply, error in [((0, {}), ip.Uncertain), ((0x040a, {}), ip.NotSent),
                             ((0, {"job-id": [0]}), ip.Uncertain)]:
            with patch.object(self.p, "_ready", return_value=self.p.probe()), \
                 patch.object(self.p, "_request", return_value=reply) as post, \
                 self.assertRaises(error):
                self.p.submit(self.pdf, "send")
            self.assertEqual(post.call_count, 1)

    def test_bad_file_is_not_sent(self):
        self.pdf.write_bytes(b"not pdf")
        with self.assertRaises(ip.NotSent):
            self.p.submit(self.pdf, "bad file")
        self.assertFalse(self.server.requests)

    @patch("printer.time.sleep")
    def test_bounded_offline(self, sleep):
        with patch.object(self.p, "_wake") as wake, \
             patch.object(self.p, "probe", side_effect=TimeoutError) as probe, \
             self.assertRaises(ip.NotSent):
            self.p.submit(self.pdf, "offline")
        self.assertEqual(wake.call_count, 3)
        self.assertEqual(probe.call_count, 15)
        self.assertEqual(sleep.call_count, 14)
        self.assertFalse(self.server.requests)

    @patch("printer.time.sleep")
    def test_wake_then_send_once(self, sleep):
        online = self.p.probe()
        with patch.object(self.p, "_wake") as wake, \
             patch.object(self.p, "probe", side_effect=[TimeoutError, online]):
            self.assertEqual(self.p.submit(self.pdf, "ready"), 27)
        wake.assert_called_once()
        self.assertEqual([r[0] for r in self.server.requests], [11, 2])

    def test_wake_packet_and_empty_tcp(self):
        with patch("printer.socket.socket") as udp, patch("printer.socket.create_connection") as tcp:
            ip.Printer()._wake()
        sent = [c.args for c in udp.return_value.__enter__.return_value.sendto.call_args_list]
        pkt1 = b"\xff" * 6 + bytes.fromhex("001122334455") * 16
        pkt2 = b"\xff" * 6 + bytes.fromhex("001122334455") * 16
        self.assertIn((pkt1, ("192.168.1.255", 9)), sent)
        self.assertIn((pkt1, ("255.255.255.255", 9)), sent)
        self.assertIn((pkt2, ("255.255.255.255", 9)), sent)
        tcp.assert_called_once_with(("192.168.1.100", 9100), timeout=1.5)
        tcp.return_value.__enter__.return_value.sendall.assert_not_called()

    def test_state_mapping(self):
        cases = [(3, "none", "printing"), (4, "none", "printing"), (5, "none", "printing"),
                 (6, "none", "printing"), (7, "job-canceled-by-user", "failed"),
                 (8, "aborted-by-system", "failed"), (9, "job-completed-with-errors", "failed"),
                 (9, "queued-in-device", "unknown"), (9, "job-completed-successfully", "completed"),
                 (9, "job-completed-with-warnings", "completed"), (55, "none", "unknown")]
        for state, reason, expected in cases:
            attrs = {"job-id": [4], "job-state": [state], "job-state-reasons": [reason]}
            with self.subTest(state=state, reason=reason), \
                 patch.object(self.p, "_request", return_value=(0, attrs)):
                self.assertEqual(self.p.status(4)[0], expected)
                self.assertEqual(self.p.status(7)[0], "unknown")
        with patch.object(self.p, "_request", return_value=(0x0406, {})):
            self.assertEqual(self.p.status(4)[0], "unknown")

    def test_unsupported_sides_and_format(self):
        with self.assertRaises(ip.NotSent):
            self.p._formats({"formats": ["image/jpeg"], "sides": []}, False)
        with self.assertRaises(ip.NotSent):
            self.p._formats({"formats": ["application/pdf"], "sides": ["one-sided"]}, True)

    def test_fallback_only_before_sending(self):
        info = self.p.probe()
        info["formats"] = ["application/pclm", "image/pwg-raster"]

        def convert(cmd, out):
            if cmd[0].endswith("cupsfilter"):
                raise FileNotFoundError
            self.assertIn("-sDEVICE=pclm8", cmd)
            out.write(b"%PDF-1.7\n%PCLm" + b"." * 300)

        with patch.object(self.p, "_ready", return_value=info), \
             patch("printer._render", side_effect=convert) as run:
            self.assertEqual(self.p.submit(self.pdf, "fallback"), 27)
        self.assertEqual(run.call_count, 2)
        self.assertIn(b"application/PCLm", self.server.requests[-1][2])
        self.assertEqual([r[0] for r in self.server.requests], [11, 2])

    def test_invalid_conversion_rejected(self):
        info = self.p.probe()
        info["formats"] = ["image/pwg-raster"]
        with patch.object(self.p, "_ready", return_value=info), \
             patch("printer._render", Mock()), self.assertRaises(ip.NotSent):
            self.p.submit(self.pdf, "invalid")
        self.assertEqual([r[0] for r in self.server.requests], [11])

    def test_device_and_job_identity(self):
        self.p.uuid = "urn:uuid:real"
        with self.assertRaises(ip.NotSent):
            self.p.submit(self.pdf, "home-1")
        self.assertEqual([r[0] for r in self.server.requests], [11])
        attrs = {"job-id":[2], "job-name":["home-1"], "job-state":[9]}
        with patch.object(self.p, "_request", return_value=(0,attrs)):
            self.assertEqual(self.p.status(2, "home-2")[0], "unknown")
            self.assertEqual(self.p.status(2, "home-1")[0], "completed")
            del attrs["job-name"]
            self.assertEqual(self.p.status(2, "home-1")[0], "unknown")

    def test_malformed_ipp(self):
        header = struct.pack(">BBHI", 1, 1, 0, 7)
        for data in (header, header + b"\x02\x02\x03", header + b"\x02\x21\x00\x03a",
                     header + b"\x02\x21\x00\x01a\x00\x01x\x03", header + b"\x02"):
            with self.assertRaises(ValueError):
                ip._decode(data, 7, 2)
        with self.assertRaises(ValueError):
            ip._decode(header + b"\x03", 8, 2)


if __name__ == "__main__":
    unittest.main()
