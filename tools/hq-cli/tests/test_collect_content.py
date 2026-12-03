import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from hq_cli import collect_content as content, local_store


class CollectContentTests(unittest.TestCase):
    def test_two_pages_with_same_post_images_replies_dedup_and_no_signature(self):
        work = "6b114da10000000012038a5e"
        note = {"id": work, "title": "帖", "desc": "第一行\n#海", "comments_count": 8}
        row = {"id": "1", "content": "文字", "user": {"nickname": "名字", "avatar": "ignore"},
               "sub_comments": [{"id": "2", "pictures": [{"url": "signed"}]}]}
        pages = [
            {"data": [{"note_list": [note]}]},
            {"data": {"comments": [row, {"id": "3", "note_id": "other", "content": "错帖"}],
                      "cursor": "next", "index": 1, "has_more": True}},
            {"data": {"comments": [row, {"id": "4", "content": "另一条"}], "has_more": False}},
        ]
        with tempfile.TemporaryDirectory() as directory, patch.object(local_store, "root", return_value=Path(directory)), \
             patch.object(content.share_video, "read_json", side_effect=[{"code": 200, "data": v} for v in pages]) as fetch:
            result = content.collect("https://www.xiaohongshu.com/explore/" + work + "?xsec_token=secret",
                                     "test", Path(directory))
            self.assertEqual((3, 2, 2), (result["count"], result["readable_count"], result["pages"]))
            self.assertEqual("1", result["comments"][1]["parent_id"])
            self.assertEqual("image", result["comments"][1]["kind"])
            self.assertEqual("第一行\n#海", result["text"])
            self.assertIn("cursor=next", fetch.call_args.args[0])
            self.assertNotIn("secret", str(fetch.call_args_list))
            self.assertEqual(result, json.loads(Path(result["json_file"]).read_text()))
            self.assertNotIn("signed", str(result))

    def test_empty_or_failed_comments_preserve_body_as_partial(self):
        work = "7704873793680997603"
        detail = {"code": 200, "data": {"aweme_detail": {"aweme_id": work, "desc": "正\n文"}}}
        for page in ({"code": 200, "data": {"comments": [], "has_more": False}}, ValueError("受限")):
            with tempfile.TemporaryDirectory() as directory, patch.object(local_store, "root", return_value=Path(directory)), \
                 patch.object(content.share_video, "read_json", side_effect=[detail, page]):
                result = content.collect("https://www.douyin.com/video/" + work, "test", Path(directory))
                self.assertEqual((0, "partial", 2), (result["count"], result["delivery"], result["provider_requests"]))
                self.assertIn("正\n文", Path(result["markdown_file"]).read_text())

    def test_reuse_comments_only_bills_one_request_and_checks_identity(self):
        work = "6b114da10000000012038a5e"
        link = "https://www.xiaohongshu.com/explore/" + work + "?xsec_token=secret"
        previous = {"work_id":work, "platform":"xhs", "pages":1, "boundary":"末页", "displayed_count": 1,
                    "comments":[dict(id="1", work_id=work, author="A", text="B", parent_id=None, image_count=0)]}
        with tempfile.TemporaryDirectory() as directory, patch.object(local_store, "root", return_value=Path(directory)), \
             patch.object(content.share_video, "read_json", side_effect=ValueError("HTTP 400")) as read:
            with self.assertRaisesRegex(ValueError, "同一作品"):
                content.collect(link, "key", Path(directory), previous={**previous, "work_id":"other"})
            read.assert_not_called()
            r = content.collect(link, "key", Path(directory), previous=previous)
            self.assertEqual((1, "partial", "unavailable"), (r["provider_requests"], r["delivery"], r["body_status"]))
            self.assertEqual(previous["comments"], r["comments"])
            self.assertEqual(1, read.call_count)
            self.assertNotIn("secret", str(read.call_args_list))

    def test_refuse_wrong_work(self):
        with self.assertRaisesRegex(ValueError, "不匹配"):
            content.document("douyin", "123", {"aweme_detail": {"aweme_id": "124", "desc": "错帖"}})
