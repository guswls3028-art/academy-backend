from unittest import TestCase
from unittest.mock import Mock

from scripts.v1.jsw_review.api_runtime import HOST, ORIGIN, application


class ReviewOriginTests(TestCase):
    def setUp(self):
        self.token = "abc123ef" * 8
        self.request = {
            "REMOTE_ADDR": "127.0.0.1",
            "HTTP_HOST": ORIGIN,
            "HTTP_X_JSW_REVIEW_ORIGIN_TOKEN": self.token,
            "HTTP_AUTHORIZATION": "Bearer synthetic",
            "PATH_INFO": "/api/v1/core/me/",
        }

    def test_fixed_host_and_token_consumption(self):
        captured = {}

        def django(environ, respond):
            captured.update(environ)
            respond("200 OK", [])
            return [b"OK"]

        request = {
            **self.request,
            "HTTP_FORWARDED": "ignored",
            "HTTP_X_FORWARDED_PROTO": "http",
            "HTTP_CF_CONNECTING_IP": "invalid",
            "HTTP_X_FORWARDED_HOST": "elsewhere.invalid",
        }
        self.assertEqual(application(django, self.token)(request, Mock()), [b"OK"])
        self.assertEqual((captured["HTTP_HOST"], captured["HTTP_X_FORWARDED_PROTO"]), (HOST, "https"))
        self.assertEqual(captured["HTTP_AUTHORIZATION"], self.request["HTTP_AUTHORIZATION"])
        self.assertNotIn("HTTP_X_JSW_REVIEW_ORIGIN_TOKEN", captured)
        self.assertNotIn("HTTP_FORWARDED", captured)
        self.assertNotIn("HTTP_CF_CONNECTING_IP", captured)
        self.assertNotIn("HTTP_X_FORWARDED_HOST", captured)

    def test_denied_requests_do_not_reach_django(self):
        for different in (
            {"HTTP_X_JSW_REVIEW_ORIGIN_TOKEN": ""},
            {"HTTP_X_JSW_REVIEW_ORIGIN_TOKEN": "0" * 64},
            {"HTTP_HOST": HOST},
            {"REMOTE_ADDR": "10.0.0.2"},
        ):
            upstream, respond = Mock(), Mock()
            application(upstream, self.token)({**self.request, **different}, respond)
            self.assertEqual(respond.call_args.args[0], "403 Forbidden")
            upstream.assert_not_called()
