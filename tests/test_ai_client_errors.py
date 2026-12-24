"""AI 客户端错误分类与标准库 HTTP 传输单元测试。

补足 ai_client.call_ai 的异常处理分支：
- HTTP 错误分类：429（限流）/ 401、403（配置错）/ 5xx（瞬时网络）/ 其他 4xx（接口异常）
- URLError / TimeoutError / ConnectionError / SSLError / HTTPException 与泛异常兜底
- 活动模型配置缺失（非 dict / 空 model_id / 无效 api_url / 空 api_key）
- 输出截断 / 内容过滤 / 资源不足 / 空正文
- 标准库 _post_json 真实本地回环 HTTP POST（含 gzip 响应解码与分离超时）
"""

import gzip
import http.client
import http.server
import io
import json
import ssl
import threading
import unittest
import urllib.error
from unittest.mock import patch

from server.ai import ai_client
from server.ai.ai_client import (
    CONFIG_ERROR_MARKER,
    NETWORK_ERROR_MARKER,
    OUTPUT_FILTERED_MARKER,
    OUTPUT_TRUNCATED_MARKER,
    RATE_LIMIT_ERROR_MARKER,
    call_ai,
    is_config_failure,
    is_network_failure,
)


def _http_error(code: int, body: str = "", reason: str = "error") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url="https://example.test/v1",
        code=code,
        msg=reason,
        hdrs={},
        fp=io.BytesIO(body.encode("utf-8")),
    )


class CallAIConfigFailureTests(unittest.TestCase):
    def setUp(self):
        self.model = {
            "name": "test-model",
            "model_id": "test-model-id",
            "api_url": "https://example.test/v1",
            "api_key": "sk-x",
        }

    def test_model_config_not_a_dict_is_config_failure(self):
        response = call_ai("问题", "not-a-dict")
        self.assertFalse(response.success)
        self.assertEqual(CONFIG_ERROR_MARKER, response.text.split(" ")[0])

    def test_missing_model_id_is_config_failure(self):
        model = {**self.model, "model_id": "", "name": ""}
        response = call_ai("问题", model)
        self.assertFalse(response.success)
        self.assertTrue(is_config_failure(response.text))

    def test_invalid_api_url_is_config_failure(self):
        for bad in ("not-a-url", "ftp://host", "https://", "http://"):
            model = {**self.model, "api_url": bad}
            response = call_ai("问题", model)
            self.assertFalse(response.success, f"应判为配置失败: {bad!r}")
            self.assertTrue(is_config_failure(response.text))

    def test_missing_api_key_is_config_failure(self):
        model = {**self.model, "api_key": ""}
        response = call_ai("问题", model)
        self.assertFalse(response.success)
        self.assertTrue(is_config_failure(response.text))

    def test_valid_config_without_network_reports_network_error(self):
        model = {**self.model, "api_url": "https://127.0.0.1:1/never/there"}
        with patch(
            "server.ai.ai_client._post_json",
            side_effect=urllib.error.URLError("conn refused"),
        ):
            response = call_ai("问题", model)
        self.assertFalse(response.success)
        self.assertTrue(is_network_failure(response.text))


class HTTPErrorClassificationTests(unittest.TestCase):
    def setUp(self):
        self.model = {
            "name": "m",
            "model_id": "m",
            "api_url": "https://example.test/v1",
            "api_key": "sk-x",
        }
        self.ok_choices = {
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
            "usage": {},
        }

    @patch("server.ai.ai_client._post_json")
    def test_429_is_rate_limit_and_closes_http_error(self, post):
        closed = []
        err = _http_error(429, "rate limited")
        orig_close = err.close

        def _track_close():
            closed.append(True)
            orig_close()

        err.close = _track_close
        post.side_effect = err
        response = call_ai("问题", self.model)
        self.assertFalse(response.success)
        self.assertIn(RATE_LIMIT_ERROR_MARKER, response.text)
        self.assertTrue(closed)

    @patch("server.ai.ai_client._post_json")
    def test_401_403_are_config_failure(self, post):
        for code in (401, 403):
            post.side_effect = _http_error(code, "forbidden")
            response = call_ai("问题", self.model)
            self.assertFalse(response.success)
            self.assertTrue(is_config_failure(response.text), f"status {code}")

    @patch("server.ai.ai_client._post_json")
    def test_5xx_is_network_failure(self, post):
        for code in (500, 503, 502):
            post.side_effect = _http_error(code, "internal")
            response = call_ai("问题", self.model)
            self.assertFalse(response.success)
            self.assertTrue(is_network_failure(response.text), f"status {code}")

    @patch("server.ai.ai_client._post_json")
    def test_other_4xx_is_interface_error(self, post):
        post.side_effect = _http_error(400, "bad request")
        response = call_ai("问题", self.model)
        self.assertFalse(response.success)
        self.assertNotIn(NETWORK_ERROR_MARKER, response.text)
        self.assertIn("接口异常", response.text)
        self.assertIn("bad request", response.text)

    @patch("server.ai.ai_client._post_json")
    def test_redirect_loop_http_error_is_interface_error(self, post):
        post.side_effect = _http_error(302, "", "redirect loop")
        response = call_ai("问题", self.model)
        self.assertFalse(response.success)
        self.assertIn("接口异常", response.text)

    @patch("server.ai.ai_client._post_json")
    def test_timeout_ssl_and_remote_disconnect_are_network_failures(self, post):
        for exc in (
            TimeoutError("read timed out"),
            ConnectionResetError("reset"),
            ssl.SSLError("tls drop"),
            http.client.RemoteDisconnected("closed"),
        ):
            post.side_effect = exc
            response = call_ai("问题", self.model)
            self.assertFalse(response.success)
            self.assertTrue(is_network_failure(response.text), repr(exc))

    @patch("server.ai.ai_client._post_json")
    def test_unexpected_exception_is_interface_error(self, post):
        post.side_effect = RuntimeError("weird")
        response = call_ai("问题", self.model)
        self.assertFalse(response.success)
        self.assertIn("接口异常", response.text)

    @patch("server.ai.ai_client._post_json")
    def test_insufficient_system_resource_is_network_failure(self, post):
        post.return_value = self.ok_choices | {
            "choices": [
                {
                    "message": {"role": "assistant", "content": ""},
                    "finish_reason": "insufficient_system_resource",
                }
            ]
        }
        response = call_ai("问题", self.model)
        self.assertFalse(response.success)
        self.assertTrue(is_network_failure(response.text))

    @patch("server.ai.ai_client._post_json")
    def test_content_filter_marker(self, post):
        post.return_value = self.ok_choices | {
            "choices": [
                {
                    "message": {"role": "assistant", "content": "部分"},
                    "finish_reason": "content_filter",
                }
            ]
        }
        response = call_ai("问题", self.model)
        self.assertFalse(response.success)
        self.assertIn(OUTPUT_FILTERED_MARKER, response.text)

    @patch("server.ai.ai_client._post_json")
    def test_truncated_marker(self, post):
        post.return_value = self.ok_choices | {
            "choices": [
                {
                    "message": {"role": "assistant", "content": "{"},
                    "finish_reason": "length",
                }
            ]
        }
        response = call_ai("问题", self.model)
        self.assertFalse(response.success)
        self.assertIn(OUTPUT_TRUNCATED_MARKER, response.text)

    @patch("server.ai.ai_client._post_json")
    def test_reasoning_effort_uniformly_controlled_by_model_config(self, post):
        post.return_value = self.ok_choices
        model = {**self.model, "reasoning_effort": "high"}

        call_ai("问题", model)
        self.assertEqual("high", post.call_args.kwargs["payload"]["reasoning_effort"])

        ds = {
            **model,
            "api_url": "https://api.deepseek.com/chat/completions",
            "temperature": 0.5,
        }
        call_ai("问题", ds)
        ds_payload = post.call_args.kwargs["payload"]
        self.assertEqual({"type": "enabled"}, ds_payload["thinking"])
        self.assertEqual("high", ds_payload["reasoning_effort"])
        self.assertNotIn("temperature", ds_payload)

        call_ai("问题", model, thinking=False)
        self.assertNotIn("reasoning_effort", post.call_args.kwargs["payload"])

        call_ai("问题", {**self.model, "reasoning_effort": ""})
        self.assertNotIn("reasoning_effort", post.call_args.kwargs["payload"])

    @patch("server.ai.ai_client._post_json")
    def test_timeout_scales_for_thinking_and_reports(self, post):
        post.return_value = self.ok_choices
        call_ai("总结", self.model, max_tokens=16384)
        self.assertEqual((15, 300), post.call_args.kwargs["timeout"])

        call_ai("周报", self.model, max_tokens=65536)
        self.assertEqual((15, 600), post.call_args.kwargs["timeout"])


class TransientHttpHelperTests(unittest.TestCase):
    def test_transient_http_status_true_for_5xx_and_429_408(self):
        for code in (408, 429, 500, 503):
            self.assertTrue(
                ai_client._transient_http_status(code),
                f"应视为瞬时: {code}",
            )

    def test_transient_http_status_false_for_stable_4xx_or_none(self):
        for code in (None, 400, 401, 403, 404):
            self.assertFalse(ai_client._transient_http_status(code))


class StdlibPostJsonLoopbackTests(unittest.TestCase):
    """通过真实本地 HTTP 回环服务验证标准库 _post_json（UTF-8、gzip、User-Agent 与错误码）。"""

    def test_post_json_roundtrip_and_gzip_and_error(self):
        received: dict = {}

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # noqa: A002
                pass

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                received["body"] = json.loads(self.rfile.read(length).decode("utf-8"))
                received["ua"] = self.headers.get("User-Agent")
                received["auth"] = self.headers.get("Authorization")
                if self.path == "/gzip":
                    payload = gzip.compress(
                        json.dumps({"choices": [{"message": {"content": "压缩回答"}}]}).encode("utf-8")
                    )
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                elif self.path == "/err":
                    body = b"bad-payload"
                    self.send_response(400)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    body = json.dumps({"choices": [{"message": {"content": "正常回答"}}]}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            model = {
                "name": "local",
                "model_id": "m1",
                "api_url": f"http://127.0.0.1:{port}/ok",
                "api_key": "sk-local",
            }
            resp = call_ai("你好", model, timeout=(5, 10))
            self.assertTrue(resp.success)
            self.assertEqual("正常回答", resp.text)
            self.assertEqual("MyRecord/1.0", received["ua"])
            self.assertEqual("Bearer sk-local", received["auth"])
            self.assertEqual("m1", received["body"]["model"])

            resp_gz = call_ai("你好", {**model, "api_url": f"http://127.0.0.1:{port}/gzip"}, timeout=(5, 10))
            self.assertTrue(resp_gz.success)
            self.assertEqual("压缩回答", resp_gz.text)

            resp_err = call_ai("你好", {**model, "api_url": f"http://127.0.0.1:{port}/err"}, timeout=(5, 10))
            self.assertFalse(resp_err.success)
            self.assertIn("bad-payload", resp_err.text)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
