"""APK для телефона: состав, подпись v2, отсутствие секретов; сервер для локальной сети."""
import hashlib
import io
import json
import shutil
import struct
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "mobile"))

import build_apk  # noqa: E402
import server  # noqa: E402

FAKE_KEY = "sk-or-v1-test-0123456789abcdef"


class ApkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        base = Path(cls.tmp.name)
        (base / "web").mkdir()
        (base / "data").mkdir()
        for name in ("app.html", "icon-192.png", "icon-512.png"):
            shutil.copy(ROOT / "web" / name, base / "web" / name)
        story = {"id": "s1", "title": "Тестовая история", "topic": "Общество", "articles": []}
        (base / "data" / "stories.json").write_text(json.dumps({"meta": {"analyzed_at": "2026-11-28T00:00:00+00:00"},
                                                                "stories": [story]}), encoding="utf-8")
        (base / ".env").write_text(f"OPENROUTER_API_KEY={FAKE_KEY}\n", encoding="utf-8")
        cls.base = base
        cls.patches = [patch.object(build_apk, "ROOT", base), patch.object(build_apk, "KEY_FILE", base / "key.json")]
        for p in cls.patches:
            p.start()
        cls.out = base / "app.apk"
        with patch.object(sys, "argv", ["build_apk.py", "--server", "http://192.168.1.10:8000", "--out", str(cls.out)]):
            build_apk.main()
        cls.apk = cls.out.read_bytes()

    @classmethod
    def tearDownClass(cls):
        for p in cls.patches:
            p.stop()
        cls.tmp.cleanup()

    def test_contents_and_no_secrets(self):
        z = zipfile.ZipFile(self.out)
        names = set(z.namelist())
        self.assertIn("assets/index.html", names)
        self.assertFalse(any(".env" in n or n.endswith(".py") or "stories.json" in n for n in names))
        html = z.read("assets/index.html").decode()
        self.assertIn('"server": "http://192.168.1.10:8000"', html)
        self.assertIn("Тестовая история", html)
        self.assertNotIn("fonts.googleapis.com", html)
        self.assertEqual(z.getinfo("resources.arsc").compress_type, zipfile.ZIP_STORED)
        for blob in [self.apk] + [z.read(n) for n in names]:
            self.assertNotIn(FAKE_KEY.encode(), blob)

    def test_secret_in_data_stops_build(self):
        entries = [("assets/index.html", f"<p>{FAKE_KEY}</p>".encode(), True)]
        with self.assertRaises(SystemExit):
            build_apk.check_apk(b"", entries)

    def test_v2_signature_digest(self):
        apk = self.apk
        eocd = apk.rfind(b"PK\x05\x06")
        cd_size, cd_off = struct.unpack_from("<II", apk, eocd + 12)
        self.assertEqual(apk[cd_off - 16:cd_off], b"APK Sig Block 42")
        size = struct.unpack_from("<Q", apk, cd_off - 24)[0]
        start = cd_off - size - 8
        eocd_b = bytearray(apk[eocd:])
        struct.pack_into("<I", eocd_b, 16, start)
        digest = build_apk._chunked_digest([apk[:start], apk[cd_off:cd_off + cd_size], bytes(eocd_b)])
        self.assertIn(digest, apk[start:cd_off])

    def test_dex_header(self):
        dex = zipfile.ZipFile(self.out).read("classes.dex")
        self.assertEqual(dex[:8], b"dex\n035\x00")
        self.assertEqual(dex[12:32], hashlib.sha1(dex[32:]).digest())
        self.assertIn(b"file:///android_asset/index.html", dex)


class LanServerTests(unittest.TestCase):
    def request(self, path, client="192.168.1.20"):
        raw = f"GET {path} HTTP/1.0\r\nHost: x\r\n\r\n".encode()
        conn = Mock()
        conn.makefile.return_value = io.BytesIO(raw)
        server.Handler(conn, (client, 50000), Mock())
        return b"".join(call.args[0] for call in conn.sendall.call_args_list)

    def test_lan_only(self):
        for ip in ("127.0.0.1", "192.168.137.5", "10.0.0.7", "172.20.1.1", "::1", "::ffff:192.168.1.3"):
            self.assertTrue(server.lan_client(ip), ip)
        for ip in ("8.8.8.8", "95.56.1.1", "not-an-ip"):
            self.assertFalse(server.lan_client(ip), ip)
        self.assertIn(b"403", self.request("/api/health", client="8.8.8.8").split(b"\r\n")[0])

    def test_background_refresh_is_quiet_and_saves_ai_budget(self):
        calls = []

        class FakeProc:
            def __init__(self, cmd, **kw):
                calls.append((cmd, kw))
                self.stdout = iter(["1/4 Сбор\n", "4/4 Готово\n"])

            def wait(self):
                return 0

        with tempfile.TemporaryDirectory() as tmp, patch.object(server.run, "DATA", Path(tmp)), \
                patch.object(server.subprocess, "Popen", FakeProc), patch("builtins.print") as printed:
            server.refresh(use_ai=False, quiet=True).join()
            server.refresh(use_ai=True, quiet=False).join()
            self.assertIn("4/4 Готово", (Path(tmp) / "refresh.log").read_text(encoding="utf-8"))
        (cmd, quiet_kw), (_, loud_kw) = calls
        self.assertTrue(str(cmd[2]).endswith("run.py"))
        self.assertEqual(quiet_kw["env"]["OPENROUTER_MAX_REQUESTS"], "0")
        self.assertEqual(loud_kw["env"].get("OPENROUTER_MAX_REQUESTS"), server.os.environ.get("OPENROUTER_MAX_REQUESTS"))
        quiet_lines = [c.args[0] for c in printed.call_args_list[:1]]
        self.assertTrue(quiet_lines and "Лента обновлена" in quiet_lines[0])
        self.assertFalse(server.STATE["running"])

    def test_network_profile_check_survives_cyrillic_console(self):
        output = "Беспроводная сеть|Public\r\nEthernet|Private\r\n"
        for raw in (output.encode("cp866"), output.encode("utf-8"), b"\x81\xff|Public", None):
            result = Mock(stdout=raw)
            with self.subTest(raw=raw), patch.object(server.os, "name", "nt"), \
                    patch.object(server.subprocess, "run", return_value=result), patch("builtins.print") as printed:
                server.windows_network_warning()
            if raw and raw[:1] != b"\x81":
                self.assertIn("Беспроводная сеть", printed.call_args.args[0])
                self.assertNotIn("Ethernet", printed.call_args.args[0])
        with patch.object(server.os, "name", "nt"), patch.object(server.subprocess, "run", side_effect=OSError):
            server.windows_network_warning()  # без PowerShell — молча пропускаем

    def test_health_for_app(self):
        response = self.request("/api/health")
        head, body = response.split(b"\r\n\r\n", 1)
        self.assertIn(b"200 OK", head)
        self.assertIn(b"Access-Control-Allow-Origin: *", head)
        info = json.loads(body)
        self.assertEqual(info["app"], "qaznews-spectrum")
        self.assertIn("auto_every", info)
        self.assertIn("next_refresh", info)


if __name__ == "__main__":
    unittest.main()
