"""Offline checks for the standalone and bundled downloader."""

import io
import ssl
import threading
import unittest
from unittest.mock import MagicMock, call, patch
from urllib.error import HTTPError, URLError

from scripts import install


URL = "https://example.test/file"


def response(*chunks, length="", url=URL):
    stream = MagicMock()
    stream.__enter__.return_value = stream
    stream.geturl.return_value = url
    stream.getheader.return_value = length
    stream.read1.side_effect = [*chunks, b""]
    return stream


class DownloadTests(unittest.TestCase):
    def test_http_error_response_is_closed_before_retry(self):
        body = io.BytesIO(b"unavailable")
        error = HTTPError(URL, 503, "unavailable", {}, body)

        with patch.object(install, "urlopen", side_effect=[error, response(b"ok")]), \
                patch.object(install.time, "sleep", side_effect=lambda _: self.assertTrue(body.closed)), \
                patch("sys.stderr", io.StringIO()):
            self.assertEqual(install.download(URL, 3), b"ok")
        self.assertTrue(body.closed)

    def test_progress_adapts_to_width_and_unknown_size(self):
        wide = install._progress(1024, 2048, 512, 2, 80)
        for field in ("#", "50%", "1.0 KiB/2.0 KiB", "512 B/s", "ETA 2s"):
            self.assertIn(field, wide)
        self.assertEqual(install._progress(1024, 0, 512, 2, 40), "1.0 KiB  512 B/s  2s")
        self.assertEqual(install._progress(1024, 2048, 512, 2, 20), "50%  512 B/s")

    def test_disconnect_retries_from_zero_without_logging_credentials(self):
        replies = [URLError(ConnectionResetError("proxy secret")), response(b"a", length="5"),
                   response(b"ab", b"cde")]
        with patch.object(install, "urlopen", side_effect=replies), patch.object(install.time, "sleep") as sleep, \
                patch("sys.stderr", new_callable=io.StringIO) as log:
            self.assertEqual(install.download(URL, 5, expected=5), b"abcde")
        self.assertEqual(sleep.call_args_list, [call(1), call(3)])
        self.assertNotIn("secret", log.getvalue())
        self.assertNotIn("\r", log.getvalue())
        self.assertIn("Downloaded 5 B", log.getvalue())

    def test_permanent_failures_do_not_retry(self):
        for reply, reason in [(HTTPError(URL, 404, "secret", {}, None), "HTTP 404"),
                              (URLError(ssl.SSLCertVerificationError()), "certificate"),
                              (response(b"1234"), "size limit"),
                              (response(url="http://example.test/"), "HTTPS")]:
            with self.subTest(reason=reason), patch.object(install, "urlopen", side_effect=[reply]) as fetch, \
                    patch("sys.stderr", io.StringIO()):
                with self.assertRaisesRegex((OSError, ValueError), reason):
                    install.download(URL, 3)
                fetch.assert_called_once()
                if isinstance(reply, HTTPError):
                    self.assertTrue(reply.closed)

    def test_stalled_connection_and_body_show_warning_then_stop(self):
        for total, seconds, message in [(None, 10, "Connection timed out"), (5, 15, "No data")]:
            transfer = install._Transfer()
            transfer.state = (0, 0, total)
            with patch.object(transfer.done, "wait", return_value=False), \
                    patch.object(install.time, "monotonic", side_effect=[0, 0, 3, 3, 5, 5, seconds]), \
                    patch("sys.stderr", new_callable=io.StringIO) as log:
                with self.assertRaisesRegex(ConnectionError, message):
                    transfer.wait(120, False)
            self.assertTrue(transfer.done.is_set())
            self.assertEqual(log.getvalue().count("Waiting"), 1)

    def test_silent_check_bounds_blocked_request_without_retry(self):
        with patch.object(install._Transfer, "receive") as receive, \
                patch("sys.stderr", new_callable=io.StringIO) as log:
            with self.assertRaisesRegex(TimeoutError, "timed out"):
                install.download(URL, 10, timeout=0.05, quiet=True, direct=True)
        receive.assert_called_once()
        self.assertEqual(log.getvalue(), "")

    def test_progress_callback_reports_stages_and_suppresses_stderr(self):
        events = []
        replies = [URLError(ConnectionResetError("drop")), response(b"ab", b"cde", length="5")]
        with patch.object(install, "urlopen", side_effect=replies), \
                patch.object(install.time, "sleep"), \
                patch("sys.stderr", new_callable=io.StringIO) as log:
            data = install.download(URL, 5, expected=5, on_progress=events.append)
        self.assertEqual(data, b"abcde")
        self.assertEqual(log.getvalue(), "")
        stages = [event["stage"] for event in events]
        self.assertIn("connecting", stages)
        self.assertIn("retrying", stages)
        self.assertEqual(stages[-1], "downloaded")
        self.assertEqual(events[-1]["downloaded"], 5)
        self.assertEqual(events[-1]["total"], 5)

    def test_cancel_event_stops_blocked_transfer_and_retry_wait(self):
        cancel = threading.Event()
        transfer = install._Transfer()
        transfer.state = (0, 2, 10)
        cancel.set()
        with patch.object(transfer.done, "wait", return_value=False):
            with self.assertRaises(KeyboardInterrupt):
                transfer.wait(120, False, on_progress=lambda _: None, cancel_event=cancel)
        self.assertTrue(transfer.done.is_set())

        cancel_retry = threading.Event()
        cancel_retry.set()
        with patch.object(install, "urlopen", side_effect=[URLError(ConnectionResetError("drop"))]):
            with self.assertRaises(KeyboardInterrupt):
                install.download(URL, 5, on_progress=lambda _: None, cancel_event=cancel_retry)
