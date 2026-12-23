"""Offline Slack Socket Mode recovery tests."""
import http.client
import json
import logging
import threading
import time
import unittest
from queue import Queue
from types import SimpleNamespace
from unittest.mock import Mock, patch

from slack_sdk.errors import SlackApiError
from slack_sdk.web.slack_response import SlackResponse

from chat.slack import (
    SlackAdapter, SocketModeHandler, _log_socket_error, _SlackNetworkErrorFilter)


class SlackRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.adapter = SlackAdapter(SimpleNamespace(
            slack_bot_token="xoxb-test", slack_app_token="xapp-test"))

    def test_persistent_failures_replace_only_transport_and_cap_delay(self):
        handlers = []
        closed_first = []  # asserted later: _run_socket retries any Exception

        def connect(handler):
            if handlers:
                closed_first.append(handlers[-1].client.closed)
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
        self.assertEqual(closed_first, [True] * 6)
        self.assertTrue(handlers[-1].client.closed)
        self.assertEqual(len(self.adapter._app._listeners), 1)

    @staticmethod
    def _api_failure(code, status=200):
        return SlackResponse(
            client=None, http_verb="POST", api_url="https://slack.com/api/apps.connections.open",
            req_args={}, data={"ok": False, "error": code}, headers={}, status_code=status,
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

    def test_socket_error_log_names_failing_thread_and_call(self):
        client = Mock()
        client.session_id.return_value = "session-1"

        def read():
            raise BrokenPipeError()

        def receive():
            try:
                read()
            except BrokenPipeError as exc:
                _log_socket_error(client, exc)

        with self.assertLogs("diamondsign", "WARNING") as logs:
            thread = threading.Thread(target=receive, name="receiver")
            thread.start()
            thread.join()
        self.assertIn(f"BrokenPipeError in read on thread receiver (id {thread.native_id}), "
                      "session session-1", logs.output[0])

    def test_socket_error_diagnostics_never_raise(self):
        client = Mock()
        client.session_id.side_effect = RuntimeError("boom")
        with self.assertLogs("diamondsign", "ERROR"):
            _log_socket_error(client, BrokenPipeError())

    def test_permanent_auth_errors_are_fatal_and_logged(self):
        for code in ("access_denied", "account_inactive", "invalid_auth", "missing_scope",
                     "no_permission", "not_allowed_token_type", "not_authed",
                     "token_expired", "token_revoked"):
            with self.subTest(code):
                handler = Mock()
                handler.connect.side_effect = self._api_failure(code)
                with patch("chat.slack.SocketModeHandler", return_value=handler), \
                        patch.object(self.adapter._stopped, "wait", return_value=True) as wait, \
                        self.assertLogs("diamondsign", "ERROR") as logs, \
                        self.assertRaises(SlackApiError):
                    self.adapter._run_socket()
                self.assertIn(f"adapter stopped, Slack rejected the app token ({code})",
                              logs.output[0])
                wait.assert_not_called()
                handler.close.assert_called_once()

    def test_malformed_and_temporary_http_errors_are_retried(self):
        failures = [self._api_failure({"message": "busy"}, 503), self._api_failure(["x"]),
                    self._api_failure("invalid_auth", 503), self._api_failure("invalid_auth", 429)]
        for failure in failures:
            handler = Mock()
            handler.connect.side_effect = failure
            with patch("chat.slack.SocketModeHandler", return_value=handler), \
                    patch.object(self.adapter._stopped, "wait", return_value=True) as wait, \
                    self.assertLogs("diamondsign", "WARNING"):
                self.adapter._run_socket()
            wait.assert_called_once_with(10)

    def test_handler_construction_failure_is_retried(self):
        handler = Mock()
        handler.connect.side_effect = self.adapter.stop
        with patch("chat.slack.SocketModeHandler",
                   side_effect=[RuntimeError("can't start new thread"), handler]), \
                patch.object(self.adapter._stopped, "wait", return_value=False) as wait, \
                self.assertLogs("diamondsign", "WARNING"):
            self.adapter._run_socket()
        wait.assert_called_once_with(10)
        handler.connect.assert_called_once()

    def _failing_handler(self, error=BrokenPipeError):
        """A handler whose connect() reports three socket errors."""
        handler = Mock()
        handler.client.on_error_listeners = []

        def connect():
            for _ in range(3):
                handler.client.on_error_listeners[0](error())
            self.adapter._errors.put(None)  # ends the loop if no restart triggers

        handler.connect.side_effect = connect
        return handler

    def test_any_socket_error_within_the_window_restarts(self):
        # monotonic() is called once per error, then once when connect() returns.
        for error, times, restarts in (
            (BrokenPipeError, [0, 30, 60, 0], True),
            (BrokenPipeError, [0, 30, 61, 0], False),
            (ConnectionResetError, [0, 1, 2, 0], True),
            (OSError, [0, 1, 2, 0], True),
            (ValueError, [0], False),
        ):
            with self.subTest(error=error, times=times), \
                    patch("chat.slack.SocketModeHandler",
                          return_value=self._failing_handler(error)), \
                    patch("chat.slack.time", monotonic=Mock(side_effect=times)), \
                    patch.object(self.adapter._stopped, "wait", return_value=True) as wait:
                self.adapter._run_socket()
                self.assertEqual(wait.called, restarts)

    def test_backoff_resets_only_after_five_minutes(self):
        last = Mock()
        last.connect.side_effect = self.adapter.stop
        handlers = [self._failing_handler() for _ in range(3)] + [last]
        times = [1, 2, 3, 0, 299, 300, 301, 0, 300, 301, 302, 0, 0]
        with patch("chat.slack.SocketModeHandler", side_effect=handlers), \
                patch("chat.slack.time", monotonic=Mock(side_effect=times)), \
                patch.object(self.adapter._stopped, "wait", return_value=False) as wait:
            self.adapter._run_socket()
        self.assertEqual([args[0] for args, _ in wait.call_args_list], [10, 20, 10])

    def _assert_stop_ends_thread(self, handler, ready):
        with patch("chat.slack.SocketModeHandler", return_value=handler):
            thread = threading.Thread(target=self.adapter._run_socket, daemon=True)
            thread.start()
            self.assertTrue(ready.wait(5))
            time.sleep(0.2)  # let the thread reach its blocking wait
            self.assertTrue(thread.is_alive())
            self.adapter.stop()
            thread.join(5)
        self.assertFalse(thread.is_alive())
        handler.connect.assert_called_once()
        handler.close.assert_called_once()

    def test_stop_while_idle(self):
        handler, ready = Mock(), threading.Event()
        handler.connect.side_effect = ready.set
        self._assert_stop_ends_thread(handler, ready)

    def test_stop_during_backoff(self):
        handler, ready = Mock(), threading.Event()
        handler.connect.side_effect = OSError("offline")
        handler.close.side_effect = ready.set
        self._assert_stop_ends_thread(handler, ready)

    def test_stop_during_queue_swap(self):
        def new_queue():
            self.adapter.stop()  # its wake-up goes to the queue being replaced
            return Queue()

        with patch("chat.slack.Queue", new_queue), \
                patch("chat.slack.SocketModeHandler") as handler:
            self.adapter._run_socket()
        handler.assert_not_called()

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
