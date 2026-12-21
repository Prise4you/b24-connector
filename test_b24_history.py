import unittest
from unittest.mock import Mock, patch
import httpx
from connector import _get_chat_messages, extract_group_chat
from b24_client import B24Client, B24Error


class HistoryTests(unittest.TestCase):
    page = [{"id": i} for i in range(51, 1, -1)]

    def test_next_page(self):
        c = Mock()
        c.call.side_effect = [{"messages": self.page}, {"messages": [{"id": "1"}]}]
        self.assertEqual(len(_get_chat_messages(c, 3)), 51)
        self.assertEqual(c.call.call_args.args[1]["LAST_ID"], 2)

    def test_never_publish_truncated_history(self):
        for bad in [B24Error("timeout"), {}, {"messages": self.page}, None]:
            c = Mock()
            c.call.side_effect = [{"id": 3}, {"messages": self.page}, bad]
            with self.assertRaises(B24Error):
                extract_group_chat(c, 3)

    @patch("b24_client.time.sleep")
    def test_retry_same_cursor(self, sleep):
        with patch("b24_client.httpx.Client") as client:
            post = client.return_value.post
            reply = Mock(status_code=200)
            reply.json.return_value = {"result": {"messages": []}}
            post.side_effect = [httpx.ReadTimeout("timeout"), reply]
            self.assertEqual(_get_chat_messages(B24Client("https://example.org"), 3), [])
            self.assertEqual(post.call_count, 2)
            self.assertEqual(post.call_args_list[0], post.call_args_list[1])
