import hashlib
import os
from contextlib import closing, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from hq_cli import cli, cosyvoice, independent, local_audio, local_store, mcp_server


class IndependentTests(unittest.TestCase):
    def setUp(self):
        self.work = tempfile.TemporaryDirectory()
        self.addCleanup(self.work.cleanup)
        env = patch.dict(os.environ, {"HQ_CLI_LOCAL_DIR": self.work.name, "DASHSCOPE_API_KEY": "ignore-legacy"}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_entrypoints_never_enter_account_or_network_transport(self):
        with patch("socket.getaddrinfo", side_effect=AssertionError("network")), \
             patch.object(cli, "_credentials", side_effect=AssertionError("site account")), \
             patch.object(cli.client, "load_credentials", side_effect=AssertionError("site account")), \
             patch.object(local_audio, "local_voice", return_value=False):
            for args, code in [([], 0), (["version"], 0), (["doctor"], 0), (["status"], 0), (["channels"], 0),
                               (["capabilities"], 0), (["run", "login", "--open-browser"], 6),
                               (["run", "account"], 6), (["run", "video-generate"], 6), (["run", "tasks"], 0),
                               (["skill", "install", "mcp"], 0)]:
                with self.subTest(args=args), redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                    self.assertEqual(cli.main(args), code)
            with closing(local_store.connect()) as db:
                with self.assertRaisesRegex(ValueError, "独立百炼"):
                    local_audio.generate(db, {"text": "无凭据"}, False, None)
                with self.assertRaisesRegex(ValueError, "私有音色"):
                    local_audio.generate(db, {"text": "测试", "voice": "private"}, False, None)
                self.assertEqual(0, db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0])

    def test_provider_error_cannot_repeat_charge_or_switch_engine(self):
        p = {"text": "测试"}
        with patch.dict(os.environ, {"HQ_CLI_DASHSCOPE_API_KEY": "unit-test-not-a-key",
                                     "HQ_CLI_COSYVOICE_V1_CNY_PER_10K": "1.23"}), \
             patch("shutil.which", return_value="/test/bin"), closing(local_store.connect()) as db, db, \
             patch.object(local_audio.cosyvoice, "synth", side_effect=OSError("offline")) as synth:
            quote = local_audio.generate(db, p, False, None)
            self.assertEqual(quote["estimate"]["max_billable_characters"], 4)
            db.commit()
            with self.assertRaisesRegex(ValueError, "原报价"):
                local_audio.generate(db, {"text": "另一段"}, True, quote["quote_token"])
            with self.assertRaisesRegex(ValueError, "未交付"):
                local_audio.generate(db, p, True, quote["quote_token"])
            with self.assertRaisesRegex(ValueError, "provider_result_unknown"):
                local_audio.generate(db, p, True, quote["quote_token"])
            self.assertEqual(1, synth.call_count)
            self.assertEqual(0, db.execute("SELECT COUNT(*) FROM assets").fetchone()[0])

    def test_revision_and_batch_delete_are_atomic(self):
        with closing(local_store.connect()) as db, db:
            p = local_store.manage(db, "digital-ip-create", {"title": "A"})
            local_store.manage(db, "digital-ip-update", {**p, "title": "B"})
            with self.assertRaisesRegex(ValueError, "版本"):
                local_store.manage(db, "digital-ip-delete", p)
            self.assertEqual("B", local_store.manage(db, "digital-ip-project", p)["title"])
            path = Path(self.work.name) / ("e" * 32 + ".png")
            path.write_bytes(b"test")
            asset = local_store.save_asset(db, "image", path, "image/png", hashlib.sha256(b"test").hexdigest())
            with self.assertRaisesRegex(ValueError, "不存在"):
                local_store.manage(db, "asset-delete", {"kind": "image", "keys": [asset["key"], "missing"]})
            self.assertTrue(path.exists())

    def test_cosyvoice_fragmented_audio_and_ping(self):
        sock = Mock()
        frames = bytes([2, 2]) + b"ab" + bytes([0x89, 1]) + b"p" + bytes([0x80, 2]) + b"cd"
        self.assertEqual(next(cosyvoice._ws_frames(sock, frames)), (2, b"abcd"))
        self.assertEqual(sock.sendall.call_args.args[0][0], 0x8a)

    def test_mcp_advertises_only_working_routes(self):
        tools = {t["name"] for t in mcp_server.list_tools()}
        self.assertEqual({mcp_server.capability_tool_name(i) for i in independent.LOCAL}, tools - mcp_server.CONTROL_TOOLS.keys())
        self.assertNotIn("hq_cli_login", tools)
        self.assertNotIn("hq_video_generate", tools)
