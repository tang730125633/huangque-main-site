import tempfile
import unittest
from contextlib import closing
from unittest.mock import patch

from hq_cli import local_projects, local_store, share_video


class IndependentProjectTests(unittest.TestCase):
    def test_atomic_ops_replay_and_stale_version(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict("os.environ", HQ_CLI_LOCAL_DIR=directory),
        ):
            with closing(local_store.connect()) as db, db:
                board = local_projects.run(
                    db, "canvas-create", {"name": "test", "prompt": "first"}
                )["board"]
                ident = board["id"]
                payload = {
                    "board_id": ident,
                    "base_version": 1,
                    "op_id": "hqcli-12345678901",
                    "ops": [
                        {
                            "type": "node.patch",
                            "id": "n1",
                            "fields": {"params": {"text": "second"}},
                        }
                    ],
                }
                result = local_projects.run(db, "canvas-ops", payload)
                self.assertEqual(local_projects.run(db, "canvas-ops", payload), result)
                with self.assertRaises(ValueError):
                    local_projects.run(
                        db, "canvas-ops", {**payload, "op_id": "hqcli-otherrequest"}
                    )
                with self.assertRaises(ValueError):
                    local_projects.run(db, "canvas-ops", {**payload, "base_version": 2})
                with self.assertRaises(ValueError):
                    local_projects.run(
                        db,
                        "canvas-ops",
                        {
                            **payload,
                            "base_version": 2,
                            "op_id": "hqcli-invalidop000",
                            "ops": [
                                *payload["ops"],
                                {"type": "node.delete", "id": "n1"},
                            ],
                        },
                    )
                self.assertEqual(local_projects.get(db, "board", ident)["version"], 2)

    def test_download_target_validation(self):
        for link in (
            "https://127.0.0.1/movie",
            "http://b23.tv/BV123",
            "https://b23.tv@127.0.0.1/",
            "https://b23.tv.example.org/",
            "https://b23.tv:8001/x",
            "https://b23.tv/\ninvalid",
        ):
            with self.assertRaises(ValueError):
                share_video.platform(link)
        self.assertEqual(
            share_video.platform("https://b23.tv/BV1Fb4111732"), "bilibili"
        )

    def test_dns_and_redirect_boundary(self):
        from pathlib import Path
        import time
        from types import SimpleNamespace

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch(
                "socket.getaddrinfo", return_value=[(0, 0, 0, 0, ("127.0.0.1", 443))]
            ),
            patch("subprocess.run") as called,
        ):
            with self.assertRaises(ValueError):
                share_video.fetch(
                    "https://b23.tv/x",
                    Path(tmp) / "r",
                    ("b23.tv",),
                    {"deadline": time.monotonic() + 5, "requests": 0},
                    100,
                )
            called.assert_not_called()
        redirect = SimpleNamespace(
            returncode=0, stdout=b"302\nhttps://other.example/key"
        )
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("socket.getaddrinfo", return_value=[(0, 0, 0, 0, ("1.1.1.1", 443))]),
            patch("subprocess.run", return_value=redirect) as called,
        ):
            with self.assertRaises(ValueError):
                share_video.fetch(
                    "https://api.tikhub.io/test",
                    Path(tmp) / "r",
                    ("api.tikhub.io",),
                    {"deadline": time.monotonic() + 5, "requests": 0},
                    100,
                    credential="fictional",
                )
            self.assertEqual(called.call_count, 1)
            self.assertNotIn("fictional", " ".join(called.call_args.args[0]))

    def test_live_order_and_modal_id(self):
        from hq_cli.live_photos import post_id, resources

        url = "https://www.douyin.com/user/self/search/test?aid=other&modal_id=7704873793680997603"
        self.assertEqual(post_id("douyin", url), "7704873793680997603")
        with self.assertRaises(ValueError):
            post_id("douyin", url + "&modal_id=7704873793680997604")
        rows = [
            {
                "urlDefault": "still1",
                "livePhoto": True,
                "stream": {"h264": [{"masterUrl": "motion1"}]},
            },
            {"urlDefault": "still2"},
            {"urlDefault": "still3", "livePhoto": True},
        ]
        self.assertEqual(
            [resources("xhs", x) for x in rows],
            [
                ("still1", "motion1", True),
                ("still2", None, False),
                ("still3", None, True),
            ],
        )
