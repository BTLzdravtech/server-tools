# Copyright 2016-2017 Versada <https://versada.eu/>
# Copyright 2026 Therp BV <https://therp.nl/>
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).
import inspect
import logging
import sys
from types import SimpleNamespace
from unittest.mock import patch

from sentry_sdk.consts import DEFAULT_OPTIONS
from sentry_sdk.integrations import logging as sentry_logging
from sentry_sdk.integrations.logging import _IGNORED_LOGGERS
from sentry_sdk.integrations.wsgi import SentryWsgiMiddleware
from sentry_sdk.transport import HttpTransport

import odoo.http
from odoo import exceptions
from odoo.http import Session
from odoo.tests import TransactionCase

from .. import hooks as sentry_hooks
from ..const import to_int_if_defined
from ..hooks import before_send, before_send_log, initialize_sentry

GIT_SHA = "d670460b4b4aece5915caf5c68d12f560a9fe3e4"
RELEASE = "test@1.2.3"


def remove_handler_ignore(handler_name):
    """Removes handlers of handlers ignored list."""
    _IGNORED_LOGGERS.discard(handler_name)
    # Newer sentry_sdk versions keep a separate ignore list for logs
    if hasattr(sentry_logging, "unignore_logger_for_sentry_logs"):
        sentry_logging.unignore_logger_for_sentry_logs(handler_name)


class TestException(exceptions.UserError):
    pass


class InMemoryTransport(HttpTransport):
    """A :class:`sentry_sdk.Hub.transport` subclass which simply stores events
    in a list.

    Extended based on the one found in raven-python to avoid additional testing
    dependencies: https://git.io/vyGO3
    """

    def __init__(self, options, *args, **kwargs):
        # sentry_sdk >= 2.23 reads the options of the client's transport
        self.options = {**DEFAULT_OPTIONS, **options}
        self.events = []
        self.envelopes = []

    def capture_envelope(self, envelope, *args, **kwargs):
        self.envelopes.append(envelope)

    def has_event(self, event_level, event_msg):
        for envelope in self.envelopes:
            event = envelope.get_event()
            if (
                event.get("level") == event_level
                and event.get("logentry", {}).get("message") == event_msg
            ):
                return event
        return False

    def logs(self):
        return [
            log
            for envelope in self.envelopes
            for item in envelope.items
            if item.type == "log"
            for log in item.payload.json["items"]
        ]

    def flush(self, *args, **kwargs):
        pass

    def kill(self, *args, **kwargs):
        pass


class NoopHandler(logging.Handler):
    """
    A Handler subclass that does nothing with any given log record.

    Sentry's log patching works by having the integration process things after
    the normal log handlers are run, so we use this handler to do nothing and
    move to Sentry logic ASAP.
    """

    def emit(self, record):
        pass


class TestClientSetup(TransactionCase):
    def setUp(self):
        super().setUp()
        self.dsn = "http://public:secret@example.com/1"
        self.patch_config(
            {
                "sentry_enabled": True,
                "sentry_dsn": self.dsn,
                "sentry_logging_level": "error",
            }
        )
        self.client = initialize_sentry(sentry_hooks.sentry_config)._client
        self.client.transport = InMemoryTransport({"dsn": self.dsn})

        # Setup our own logger so we don't flood stderr with error logs
        self.logger = logging.getLogger("odoo.sentry.test.logger")
        # Do not mutate list while iterating it
        handlers = [handler for handler in self.logger.handlers]
        for handler in handlers:
            self.logger.removeHandler(handler)
        self.logger.addHandler(NoopHandler())
        self.logger.propagate = False

    def patch_config(self, options: dict):
        """
        Patch sentry_config with the given `options`, ensuring that the patch
        is undone when the test completes.
        """
        _config_patcher = patch.dict(
            in_dict=sentry_hooks.sentry_config,
            values=options,
        )
        _config_patcher.start()
        self.addCleanup(_config_patcher.stop)

    def log(self, level, msg, exc_info=None):
        self.logger.log(level, msg, exc_info=exc_info)

    def assertEventCaptured(self, client, event_level, event_msg):
        self.assertTrue(
            client.transport.has_event(event_level, event_msg),
            msg=f"Event: {event_msg} was not captured",
        )

    def assertEventNotCaptured(self, client, event_level, event_msg):
        self.assertFalse(
            client.transport.has_event(event_level, event_msg),
            msg=f"Event: {event_msg} was captured",
        )

    def test_initialize_raven_sets_dsn(self):
        self.assertEqual(self.client.dsn, self.dsn)

    def test_ignore_low_level_event(self):
        level, msg = logging.WARNING, "Test event, can be ignored"
        self.log(level, msg)
        level = "warning"
        self.assertEventNotCaptured(self.client, level, msg)

    def test_capture_event(self):
        level, msg = logging.ERROR, "Test event, should be captured"
        self.log(level, msg)
        level = "error"
        self.assertEventCaptured(self.client, level, msg)

    def test_capture_event_exc(self):
        level, msg = logging.ERROR, "Test event, can be ignored exception"
        try:
            raise TestException(msg)
        except TestException:
            exc_info = sys.exc_info()
        self.log(level, msg, exc_info)
        level = "error"
        self.assertEventCaptured(self.client, level, msg)

    def test_capture_events_no_tags(self):
        """Our 'before_send' can handle events without tags"""
        level, msg = logging.ERROR, "Test event, can be ignored exception"
        try:
            raise TestException(msg)
        except TestException:
            exc_info = sys.exc_info()
        self.log(level, msg, exc_info)
        level = "error"
        event = self.client.transport.has_event(level, msg)
        self.assertTrue(event)
        # Offer an event without tags to the before_send hook
        if "tags" in event:
            del event["tags"]
        self.assertTrue(before_send(event, {}))

    def test_ignore_exceptions(self):
        self.patch_config(
            {
                "sentry_ignore_exceptions": "odoo.exceptions.UserError",
            }
        )
        client = initialize_sentry(sentry_hooks.sentry_config)._client
        client.transport = InMemoryTransport({"dsn": self.dsn})
        level, msg = logging.ERROR, "Test exception"
        try:
            raise exceptions.UserError(msg)
        except exceptions.UserError:
            exc_info = sys.exc_info()
        self.log(level, msg, exc_info)
        level = "error"
        self.assertEventNotCaptured(client, level, msg)

    def test_capture_exceptions_with_no_exc_info(self):
        """A UserError that isn't in the DEFAULT_IGNORED_EXCEPTIONS list is captured
        (there is no exc_info in the ValidationError exception)."""
        client = initialize_sentry(sentry_hooks.sentry_config)._client
        client.transport = InMemoryTransport({"dsn": self.dsn})
        level, msg = logging.ERROR, "Test exception"

        # Odoo handles UserErrors by logging the exception
        with patch("odoo.addons.sentry.const.DEFAULT_IGNORED_EXCEPTIONS", new=[]):
            self.log(level, exceptions.ValidationError(msg))

        level = "error"
        self.assertEventCaptured(client, level, msg)

    def test_ignore_exceptions_with_no_exc_info(self):
        """A UserError that is in the DEFAULT_IGNORED_EXCEPTIONS is not captured
        (there is no exc_info in the ValidationError exception)."""
        client = initialize_sentry(sentry_hooks.sentry_config)._client
        client.transport = InMemoryTransport({"dsn": self.dsn})
        level, msg = logging.ERROR, "Test exception"

        # Odoo handles UserErrors by logging the exception
        self.log(level, exceptions.ValidationError(msg))

        level = "error"
        self.assertEventNotCaptured(client, level, msg)

    def test_exclude_logger(self):
        self.patch_config(
            {
                "sentry_enabled": True,
                "sentry_exclude_loggers": self.logger.name,
            }
        )
        client = initialize_sentry(sentry_hooks.sentry_config)._client
        client.transport = InMemoryTransport({"dsn": self.dsn})
        level, msg = logging.ERROR, f"Test exclude logger {__name__}"
        self.log(level, msg)
        level = "error"
        # Revert ignored logger so it doesn't affect other tests
        remove_handler_ignore(self.logger.name)
        self.assertEventNotCaptured(client, level, msg)

    def test_invalid_logging_level(self):
        self.patch_config(
            {
                "sentry_logging_level": "foo_bar",
            }
        )
        client = initialize_sentry(sentry_hooks.sentry_config)._client
        client.transport = InMemoryTransport({"dsn": self.dsn})
        level, msg = logging.WARNING, "Test we use the default"
        self.log(level, msg)
        level = "warning"
        self.assertEventCaptured(client, level, msg)

    def _logs_for(self, options):
        self.patch_config(options)
        client = initialize_sentry(sentry_hooks.sentry_config)._client
        client.transport = InMemoryTransport({"dsn": self.dsn})
        self.log(logging.INFO, "info")
        self.log(logging.WARNING, exceptions.UserError("user message"))
        self.log(logging.ERROR, "error")
        client.flush()
        self.sent_logs = client.transport.logs()
        return [log["body"] for log in self.sent_logs]

    def test_logs_disabled_by_default(self):
        self.assertEqual(self._logs_for({}), [])

    def test_logs_disabled_by_string(self):
        self.assertEqual(self._logs_for({"sentry_logs_enabled": "False"}), [])

    def test_logs_enabled(self):
        """Logs contain messages for users, which are ignored as events"""
        logs = self._logs_for({"sentry_logs_enabled": "true"})
        self.assertEqual(logs, ["user message", "error"])

    def test_logs_exclude_logger(self):
        logs = self._logs_for(
            {
                "sentry_logs_enabled": "true",
                "sentry_exclude_loggers": self.logger.name,
            }
        )
        remove_handler_ignore(self.logger.name)
        self.assertEqual(logs, [])

    def _attributes_for(self, params=None, **values):
        request = SimpleNamespace(
            env=SimpleNamespace(uid=7),
            session=Session({"uid": 7, "login": "user@example.com"}, "sid"),
            params=params or {},
            httprequest=SimpleNamespace(
                path="/web/dataset", url="http://example.com/web?token=secret"
            ),
        )
        request.__dict__.update(values)
        return self._send_log(request)

    def _send_log(self, request):
        with patch("odoo.http.request", new=request):
            log = before_send_log({"body": "message", "attributes": {}}, {})
        self.assertEqual(log["body"], "message")
        self.assertNotIn("secret", str(log))
        return log["attributes"]

    def test_logs_request_attributes(self):
        basic = {
            "user.id": "7",
            "user.email": "user@example.com",
            "url.path": "/web/dataset",
        }
        self.assertEqual(self._attributes_for(), basic)
        # Before the environment exists, the user of the session is used
        self.assertEqual(self._attributes_for(env=None), basic)

    def test_logs_api_user(self):
        """With an API key there is a user, but no login in the session"""
        session = Session({"uid": None, "login": None}, "sid")
        self.assertEqual(
            self._attributes_for(session=session),
            {"user.id": "7", "url.path": "/web/dataset"},
        )

    def test_logs_switched_user(self):
        """The login of the session belongs to the person who signed in"""
        for uid, extra in ((1, {}), (7, {"impersonate_from_uid": 2})):
            session = Session({"uid": uid, "login": "a@example.com", **extra}, "sid")
            attributes = self._attributes_for(
                env=SimpleNamespace(uid=uid), session=session
            )
            self.assertEqual(attributes["user.id"], str(uid))
            self.assertNotIn("user.email", attributes)

    def test_logs_no_values_as_company_ids(self):
        for value in ("secret", ["secret"], [{"name": "secret"}]):
            context = {"allowed_company_ids": value}
            attributes = self._attributes_for(
                {"model": "x", "method": "y", "kwargs": {"context": context}}
            )
            self.assertNotIn("odoo.company_ids", attributes)

    def test_logs_call_attributes(self):
        attributes = self._attributes_for(
            {
                "model": "sale.order",
                "method": "web_save",
                "args": [[12, 15], {"note": "secret"}],
                "kwargs": {"context": {"allowed_company_ids": [8, 1]}},
            }
        )
        self.assertEqual(attributes["odoo.model"], "sale.order")
        self.assertEqual(attributes["odoo.method"], "web_save")
        self.assertEqual(attributes["odoo.record_ids"], "12,15")
        self.assertEqual(attributes["odoo.company_ids"], "8,1")

    def test_logs_json2_attributes(self):
        attributes = self._attributes_for(
            {
                "__model__": "sale.order",
                "__method__": "action_confirm",
                "ids": [12],
                "context": {"allowed_company_ids": [8]},
                "note": "secret",
            }
        )
        self.assertEqual(attributes["odoo.model"], "sale.order")
        self.assertEqual(attributes["odoo.method"], "action_confirm")
        self.assertEqual(attributes["odoo.record_ids"], "12")
        self.assertEqual(attributes["odoo.company_ids"], "8")

    def test_logs_no_values_as_record_ids(self):
        for first in (
            [{"name": "secret"}],
            [["name", "=", "secret"]],
            "secret",
            [],
            [False],
        ):
            attributes = self._attributes_for(
                {"model": "res.partner", "method": "x", "args": [first], "kwargs": {}}
            )
            self.assertNotIn("odoo.record_ids", attributes)
        attributes = self._attributes_for(
            {"model": "res.partner", "method": "x", "args": [list(range(100))]}
        )
        self.assertEqual(len(attributes["odoo.record_ids"].split(",")), 20)

    def test_logs_without_request(self):
        self.assertEqual(self._send_log(None), {})

    def test_logs_broken_request(self):
        """The log line is still sent when the request cannot be read"""
        self.assertEqual(self._send_log(SimpleNamespace()), {})

    def test_logs_request_attributes_are_sent(self):
        with patch("odoo.addons.sentry.hooks.before_send_log") as hook:
            hook.side_effect = lambda log, hint: (
                log["attributes"].update({"user.id": "7"}) or log
            )
            self._logs_for({"sentry_logs_enabled": "true"})
        self.assertEqual(
            [log["attributes"]["user.id"]["value"] for log in self.sent_logs],
            ["7", "7"],
        )

    def test_logs_level(self):
        logs = self._logs_for(
            {"sentry_logs_enabled": "true", "sentry_logs_level": "error"}
        )
        self.assertEqual(logs, ["error"])

    def test_undefined_to_int(self):
        self.assertIsNone(to_int_if_defined(""))

    @patch("odoo.addons.sentry.hooks.get_odoo_commit", return_value=GIT_SHA)
    def test_config_odoo_dir(self, get_odoo_commit):
        self.patch_config({"sentry_odoo_dir": "/opt/odoo/core"})
        client = initialize_sentry(sentry_hooks.sentry_config)._client

        self.assertEqual(
            client.options["release"],
            GIT_SHA,
            "Failed to use 'sentry_odoo_dir' parameter appropriately",
        )

    @patch("odoo.addons.sentry.hooks.get_odoo_commit", return_value=GIT_SHA)
    def test_config_release(self, get_odoo_commit):
        self.patch_config(
            {
                "sentry_odoo_dir": "/opt/odoo/core",
                "sentry_release": RELEASE,
            }
        )
        client = initialize_sentry(sentry_hooks.sentry_config)._client

        self.assertEqual(
            client.options["release"],
            RELEASE,
            "Failed to use 'sentry_release' parameter appropriately",
        )

    @patch("odoo.addons.sentry.hooks.sentry_sdk.capture_message")
    def test_sentry_startup_message_toggle(self, capture_message):
        self.patch_config({"sentry_startup_message": False})
        initialize_sentry(sentry_hooks.sentry_config)
        capture_message.assert_not_called()

        capture_message.reset_mock()
        self.patch_config({"sentry_startup_message": True})
        initialize_sentry(sentry_hooks.sentry_config)
        capture_message.assert_called_once_with("Starting Odoo Server", "info")

    def test_initialize_sentry_patches_application_call_when_server_missing(self):
        original_root = odoo.http.root
        original_application = odoo.http.Application

        class DummyRoot:
            def __init__(self):
                self.session_store = object()

        class DummyApplication:
            def __call__(self, environ, start_response):
                return "ok"

        try:
            dummy_root = DummyRoot()
            original_call = DummyApplication.__call__
            odoo.http.root = dummy_root
            odoo.http.Application = DummyApplication
            with (
                patch("odoo.addons.sentry.hooks.server", new=None),
                patch("odoo.addons.sentry.hooks._ORIGINAL_APPLICATION_CALL", new=None),
            ):
                initialize_sentry(sentry_hooks.sentry_config)
            self.assertTrue(inspect.isclass(odoo.http.Application))
            self.assertIs(odoo.http.root, dummy_root)
            self.assertTrue(hasattr(odoo.http.root, "session_store"))
            self.assertIs(odoo.http.root.session_store, dummy_root.session_store)
            self.assertIsNot(odoo.http.Application.__call__, original_call)
        finally:
            odoo.http.root = original_root
            odoo.http.Application = original_application

    def test_initialize_sentry_wraps_server_app_and_patches_application_call(self):
        original_root = odoo.http.root
        original_application = odoo.http.Application

        class DummyRoot:
            def __init__(self):
                self.session_store = object()

        class DummyApplication:
            def __call__(self, environ, start_response):
                return "ok"

        class DummyServer:
            def __init__(self):
                self.app = lambda environ, start_response: "server-ok"

        dummy_server = DummyServer()
        try:
            dummy_root = DummyRoot()
            original_call = DummyApplication.__call__
            odoo.http.root = dummy_root
            odoo.http.Application = DummyApplication
            with (
                patch("odoo.addons.sentry.hooks.server", new=dummy_server),
                patch("odoo.addons.sentry.hooks._ORIGINAL_APPLICATION_CALL", new=None),
            ):
                initialize_sentry(sentry_hooks.sentry_config)
            self.assertIsInstance(dummy_server.app, SentryWsgiMiddleware)
            self.assertTrue(inspect.isclass(odoo.http.Application))
            self.assertIs(odoo.http.root, dummy_root)
            self.assertTrue(hasattr(odoo.http.root, "session_store"))
            self.assertIs(odoo.http.root.session_store, dummy_root.session_store)
            self.assertIsNot(odoo.http.Application.__call__, original_call)
        finally:
            odoo.http.root = original_root
            odoo.http.Application = original_application
