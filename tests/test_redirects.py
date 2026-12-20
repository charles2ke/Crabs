"""Configured credential headers must never follow a redirect to another server."""

import unittest
from datetime import date, datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from openclaw.models import Alert, Slot, Watch
from openclaw.notifiers import NtfyNotifier, WebhookNotifier
from openclaw.providers.http_json import HttpJsonProvider


class RecordingHandler(BaseHTTPRequestHandler):
    """Record request headers, then redirect or answer with an empty JSON list."""

    def log_message(self, format, *args):  # noqa: A002 - stdlib signature
        return

    def _handle(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.received.append(  # type: ignore[attr-defined]
            {key.lower(): value for key, value in self.headers.items()}
        )
        location = self.server.redirect_to  # type: ignore[attr-defined]
        body = b"" if location else b"[]"
        self.send_response(302 if location else 200)
        if location:
            self.send_header("Location", location)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = _handle
    do_POST = _handle


class CrossOriginRedirectTests(unittest.TestCase):
    def setUp(self):
        self.target = self._serve(redirect_to=None)
        self.origin = self._serve(
            redirect_to=f"http://127.0.0.1:{self.target.server_port}/elsewhere"
        )
        self.url = f"http://127.0.0.1:{self.origin.server_port}/hook"

    def _serve(self, redirect_to):
        server = ThreadingHTTPServer(("127.0.0.1", 0), RecordingHandler)
        server.redirect_to = redirect_to
        server.received = []
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        return server

    def _alert(self):
        watch = Watch("IE", "FR", "Dublin")
        return Alert(
            watch,
            (Slot(watch, date(2026, 9, 14), "09:20", None, 1),),
            datetime(2026, 9, 1, 12, 0, tzinfo=timezone.utc),
        )

    def _assert_only_origin_received(self, header, value):
        self.assertEqual(self.origin.received[0].get(header), value)
        self.assertEqual(len(self.target.received), 1, "the redirect was not followed")
        self.assertNotIn(header, self.target.received[0])

    def test_webhook_headers_are_not_sent_to_the_redirect_target(self):
        WebhookNotifier(self.url, headers={"X-Webhook-Secret": "hook-secret"}).send(self._alert())
        self._assert_only_origin_received("x-webhook-secret", "hook-secret")

    def test_ntfy_token_is_not_sent_to_the_redirect_target(self):
        server = self.url.rsplit("/", 1)[0]
        NtfyNotifier("topic", server=server, token="tk_secret").send(self._alert())
        scheme_and_token = ["Bearer", "tk_secret"]
        self._assert_only_origin_received("authorization", " ".join(scheme_and_token))

    def test_http_json_headers_are_not_sent_to_the_redirect_target(self):
        payload = HttpJsonProvider()._get_json(self.url, {"X-Api-Key": "api-secret"})
        self.assertEqual(payload, [])
        self._assert_only_origin_received("x-api-key", "api-secret")
        # The default Accept header is not a secret and still follows the redirect.
        self.assertEqual(self.target.received[0].get("accept"), "application/json")

    # Python 3.13+ lets a regular header beat an unredirected one of the same name.
    def test_configured_content_type_replaces_the_webhook_default(self):
        headers = {"content-type": "application/cloudevents+json"}
        WebhookNotifier(self.url, headers=headers).send(self._alert())
        self._assert_only_origin_received("content-type", "application/cloudevents+json")

    def test_configured_accept_replaces_the_http_json_default(self):
        HttpJsonProvider()._get_json(self.url, {"ACCEPT": "application/vnd.portal.v2+json"})
        self._assert_only_origin_received("accept", "application/vnd.portal.v2+json")


if __name__ == "__main__":
    unittest.main()
