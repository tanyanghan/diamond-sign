"""Offline Slack Socket Mode recovery tests."""
import http.client
import json
import logging
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from slack_sdk.errors import SlackApiError
from slack_sdk.web.slack_response import SlackResponse

from chat.slack import (
    SlackAdapter, SocketModeHandler, _log_broken_pipe, _SlackNetworkErrorFilter)


class SlackRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.adapter = SlackAdapter(SimpleNamespace(
            slack_bot_token="xoxb-test", slack_app_token="xapp-test"))

    def test_persistent_failures_replace_only_transport_and_cap_delay(self):
        handlers = []

        def connect(handler):
            if handlers:
                self.assertTrue(handlers[-1].client.closed)
            handlers.append(handler)
            for _ in range(3):
                handler.client._on_error(BrokenPipeError())

        delays = []

        def wait(delay):
            delays.append(delay)
            return len(delays) == 7

        with patch.object(SocketModeHandler, "connect", connect), \
                patch.object(self.adapter._stopped, "wait", wait), \
                self.assertLogs("diamondsign", "WARNING"):
            self.adapter.start(Mock())
        self.assertEqual(delays, [10, 20, 40, 80, 160, 300, 300])
        self.assertTrue(handlers[-1].client.closed)
        self.assertEqual(len(self.adapter._app._listeners), 1)

    @staticmethod
    def _api_failure(code):
        return SlackResponse(
            client=None, http_verb="POST", api_url="https://slack.com/api/apps.connections.open",
            req_args={}, data={"ok": False, "error": code}, headers={}, status_code=200,
        ).validate

    def test_retry_temporary_api_errors_then_connect(self):
        handlers = [Mock() for _ in range(3)]
        handlers[0].connect.side_effect = self._api_failure("internal_error")
        handlers[1].connect.side_effect = self._api_failure("service_unavailable")
        handlers[2].connect.side_effect = self.adapter.stop
        with patch("chat.slack.SocketModeHandler", side_effect=handlers), (
            patch.object(self.adapter._stopped, "wait", return_value=False)
        ) as wait, self.assertLogs("diamondsign", "WARNING"):
            self.adapter._run_socket()
        self.assertEqual([args[0] for args, _ in wait.call_args_list], [10, 20])
        for handler in handlers:
            handler.connect.assert_called_once()
            handler.close.assert_called_once()

    def test_unexpected_connect_and_close_errors_are_retried(self):
        failures = [http.client.IncompleteRead(b""), http.client.BadStatusLine("x"),
                    json.JSONDecodeError("bad", "<html>", 0), self._api_failure("not_json")]
        handlers = [Mock() for _ in range(5)]
        for handler, failure in zip(handlers, failures):
            handler.connect.side_effect = failure
        handlers[0].close.side_effect = OSError("close failed")
        handlers[4].connect.side_effect = self.adapter.stop
        with patch("chat.slack.SocketModeHandler", side_effect=handlers), (
            patch.object(self.adapter._stopped, "wait", return_value=False)
        ) as wait, self.assertLogs("diamondsign", "WARNING") as logs:
            self.adapter._run_socket()
        self.assertEqual([args[0] for args, _ in wait.call_args_list], [10, 20, 40, 80])
        self.assertIn("handler close failed", "\n".join(logs.output))
        handlers[4].connect.assert_called_once()

    def test_broken_pipe_log_names_failing_thread_and_call(self):
        client = Mock()
        client.session_id.return_value = "session-1"

        def read():
            raise BrokenPipeError()

        def receive():
            try:
                read()
            except BrokenPipeError as exc:
                _log_broken_pipe(client, exc)

        with self.assertLogs("diamondsign", "WARNING") as logs:
            thread = threading.Thread(target=receive, name="receiver")
            thread.start()
            thread.join()
        self.assertIn(f"in read on thread receiver (id {thread.native_id}), "
                      "session session-1", logs.output[0])

    def test_broken_pipe_diagnostics_never_raise(self):
        client = Mock()
        client.session_id.side_effect = RuntimeError("boom")
        with self.assertLogs("diamondsign", "ERROR"):
            _log_broken_pipe(client, BrokenPipeError())

    def test_invalid_auth_is_fatal(self):
        handler = Mock()
        handler.connect.side_effect = self._api_failure("invalid_auth")
        with patch("chat.slack.SocketModeHandler", return_value=handler), (
            patch.object(self.adapter._stopped, "wait")
        ) as wait, self.assertRaises(SlackApiError):
            self.adapter._run_socket()
        wait.assert_not_called()
        handler.close.assert_called_once()

    def test_spaced_errors_and_stop(self):
        handler = Mock()
        handler.client.on_error_listeners = []

        def connect():
            callback = handler.client.on_error_listeners[0]
            callback(ValueError())
            for _ in range(3):
                callback(BrokenPipeError())
            self.adapter._errors.put(None)

        handler.connect.side_effect = connect
        with patch("chat.slack.SocketModeHandler", return_value=handler), \
                patch("chat.slack.time", monotonic=Mock(side_effect=[1, 41, 81, 82])), \
                patch.object(self.adapter._stopped, "wait") as wait:
            self.adapter._run_socket()
        wait.assert_not_called()
        handler.close.assert_called_once()

    def test_throttle_only_slack_broken_pipes(self):
        filt = _SlackNetworkErrorFilter()
        record = logging.makeLogRecord(dict(name="slack_bolt.App", msg="BrokenPipeError"))
        with patch("chat.slack.time", monotonic=Mock(side_effect=[0, 11, 60])):
            self.assertTrue(filt.filter(record))
            self.assertFalse(filt.filter(record))
            self.assertTrue(filt.filter(record))
            record.msg = "invalid_auth"
            self.assertTrue(filt.filter(record))

    def test_stop_during_connect(self):
        handler = Mock()
        handler.client.on_error_listeners = []
        handler.connect.side_effect = self.adapter.stop
        with patch("chat.slack.SocketModeHandler", return_value=handler):
            self.adapter._run_socket()
        handler.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
