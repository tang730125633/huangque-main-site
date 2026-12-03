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

    def test_public_body_uses_complete_redirect_and_only_original_note(self):
        work = "1" * 24
        full = "https://www.xiaohongshu.com/explore/" + work + "?xsec_token=private&source=share"
        short = "https://xhslink.com/a/short"
        text = "第一行\n第二行 #海[话题]#"
        note = {"noteId": work, "desc": text, "title": "标题", "user": {"nickname": "作者"}}
        state = {"note": {"noteDetailMap": {work: {"note": note}}}, "feed": [{**note, "desc": "推荐"}]}

        def fetch(link, dest, *args, **kwargs):
            if link == short:
                self.assertTrue(kwargs["stop_at"](full))
                return full
            self.assertEqual(full, link)
            dest.write_text("<script>window.__INITIAL_STATE__=" + json.dumps(state) + "</script>")
            return full

        with tempfile.TemporaryDirectory() as directory, patch.object(local_store, "root", return_value=Path(directory)), \
             patch.object(content.share_video, "fetch", side_effect=fetch) as read, \
             patch.object(content.share_video, "read_json", side_effect=AssertionError("付费或评论请求")):
            r = content.body_only(short)
            self.assertEqual((text, "标题", "作者", ["海"]), (r["text"], r["title"], r["author"], r["tags"]))
            self.assertEqual(2, read.call_count)
            self.assertNotIn("private", Path(r["json_file"]).read_text())
            self.assertIn(text, Path(r["markdown_file"]).read_text())
            note["noteId"] = "2" * 24
            self.assertEqual("unavailable", content.body_only(full)["delivery"])
            note.update(noteId=work, desc="")
            self.assertEqual("unavailable", content.body_only(full)["delivery"])

    def test_public_login_redirect_returns_redacted_error_without_following(self):
        import subprocess
        from contextlib import redirect_stderr
        from io import StringIO
        from hq_cli import independent
        link = "https://www.xiaohongshu.com/explore/" + "a" * 24 + "?xsec_token=private"
        redirect = b"302\nhttps://www.xiaohongshu.com/login?redirect=private"
        err = StringIO()
        with tempfile.TemporaryDirectory() as directory, patch.object(local_store, "root", return_value=Path(directory)), \
             patch.object(content.share_video.socket, "getaddrinfo", return_value=[(0, 0, 0, "", ("1.1.1.1", 443))]), \
             patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, redirect)) as transport, \
             patch.object(content, "credential", side_effect=AssertionError("不需要付费授权")), redirect_stderr(err):
            self.assertNotEqual(0, independent.main(["collect-content", link, "--body-only"]))
            transport.assert_called_once()
            self.assertEqual(link, transport.call_args.args[0][-1])
            result = json.loads(err.getvalue())["details"]
            self.assertEqual(("unavailable", 0, 0), (result["delivery"], result["provider_requests"], result["comment_requests"]))
            self.assertEqual(302, result["source_receipt"]["http"][0]["http_status"])
            self.assertEqual("/login", result["source_receipt"]["redirect_path"])
            self.assertNotIn("private", err.getvalue())

    def test_web_detail_binds_one_paid_call_and_refuses_another_note(self):
        from hq_cli import local_jobs
        from urllib.parse import parse_qs, urlsplit
        from contextlib import closing
        work = "e" * 24
        link = "https://www.xiaohongshu.com/explore/" + work + "?xsec_token=private"
        card = {"note_id": work, "title": "标题", "desc": "正文\n#原话题", "user": {"nickname": "作者"}}
        item = {"id": work, "note_card": card}

        def transport(url, path, hosts, budget, limit, credential):
            self.assertEqual("key", credential)
            self.assertEqual(content.WEB_DETAIL, urlsplit(url).path)
            self.assertEqual({"note_id": [work], "xsec_token": ["private"]}, parse_qs(urlsplit(url).query))
            budget["requests"] += 1
            path.write_text(json.dumps({"code": 200, "data": {"data": {"items": [item]}}}))

        with tempfile.TemporaryDirectory() as directory, patch.object(local_store, "root", return_value=Path(directory)), \
             patch.object(content, "credential", return_value="key"), \
             patch.object(content.share_video, "fetch", side_effect=transport) as send, \
             closing(local_store.connect()) as db:
            p = {"url": link, "source": "tikhub-web-v3"}
            q = local_jobs.generate(db, "collect-content", p, False, None)
            self.assertEqual(("0.01", 1), (q["maximum_estimate"], q["provider_requests_maximum"]))
            send.assert_not_called()
            for _ in range(2):
                r = local_jobs.generate(db, "collect-content", p, True, q["quote_token"])["result"]
                self.assertEqual((card["desc"], 1, 0), (r["text"], r["provider_requests"], r["comment_requests"]))
                self.assertNotIn("private", str(r))
            send.assert_called_once()
            item["id"] = "b" * 24
            r = content.web_detail(link, "key", Path(directory))
            self.assertEqual("unavailable", r["delivery"])
            self.assertEqual("", r["text"])

    def test_web_detail_error_records_receipt_without_response_secrets(self):
        work = "f" * 24
        link = "https://www.xiaohongshu.com/explore/" + work + "?xsec_token=private"

        def fail(url, path, hosts, budget, limit, credential):
            budget["requests"] += 1
            path.write_text(json.dumps({"detail": {"code": 400, "request_id": "a" * 32,
                "params": {"note_id": work, "xsec_token": "private"}, "message_zh": "本次请求不会被扣费。"}}))
            raise ValueError("api.tikhub.io HTTP 400")

        with tempfile.TemporaryDirectory() as directory, patch.object(local_store, "root", return_value=Path(directory)), \
             patch.object(content.share_video, "fetch", side_effect=fail) as send:
            r = content.web_detail(link, "key", Path(directory))
            send.assert_called_once()
            receipt = r["source_receipt"]
            self.assertEqual((400, True, True, "a"*32), (receipt["provider_code"], receipt["note_id_matches"],
                             receipt["share_token_matches"], receipt["request_id"]))
            self.assertIn("不会被扣费", receipt["provider_billing_statement"])
            self.assertNotIn("private", str(r))

    def test_refuse_wrong_work(self):
        with self.assertRaisesRegex(ValueError, "不匹配"):
            content.document("douyin", "123", {"aweme_detail": {"aweme_id": "124", "desc": "错帖"}})
