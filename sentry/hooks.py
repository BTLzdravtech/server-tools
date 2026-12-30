# Copyright 2016-2017 Versada <https://versada.eu/>
# License AGPL-3.0 or later (http://www.gnu.org/licenses/agpl).

import logging
# ------------------------ BTL Code Changes - START ------------------------------ #
import re
# ---------------------------------- END ----------------------------------------- #
import warnings
from collections import abc
from configparser import ConfigParser

import odoo.http
from odoo.service.server import server
from odoo.tools import config

from . import const
from .logutils import (
    InvalidGitRepository,
    SanitizeOdooCookiesProcessor,
    fetch_git_sha,
    get_extra_context,
)

_logger = logging.getLogger(__name__)

try:
    from odoo.addons.server_environment import serv_config

    if serv_config.has_section("sentry"):
        sentry_config = serv_config["sentry"]
    else:
        sentry_config = {}
except ImportError:
    sentry_config = {}
    cfg_path = config.get("config")
    if cfg_path:
        cp = ConfigParser(interpolation=None)
        cp.read(cfg_path)
        if cp.has_section("sentry"):
            sentry_config = dict(cp["sentry"])

HAS_SENTRY_SDK = True
_ORIGINAL_APPLICATION_CALL = None
try:
    import sentry_sdk
    from sentry_sdk.integrations import logging as sentry_logging
    from sentry_sdk.integrations.logging import ignore_logger
    from sentry_sdk.integrations.threading import ThreadingIntegration
    from sentry_sdk.integrations.wsgi import SentryWsgiMiddleware
except ImportError:  # pragma: no cover
    HAS_SENTRY_SDK = False  # pragma: no cover
    _logger.debug(
        "Cannot import 'sentry-sdk'.\
                        Please make sure it is installed."
    )  # pragma: no cover


def before_send(event, hint):
    """Prevent the capture of any exceptions in
    the DEFAULT_IGNORED_EXCEPTIONS list
        -- or --
    Add context to event if include_context is True
    and sanitize sensitive data"""

    exc_info = hint.get("exc_info")
    if exc_info is None and "log_record" in hint:
        # Odoo handles UserErrors by logging the raw exception rather
        # than a message string in odoo/http.py
        try:
            module_name = hint["log_record"].msg.__module__
            class_name = hint["log_record"].msg.__class__.__name__
            qualified_name = module_name + "." + class_name
        except AttributeError:
            qualified_name = "not found"

        if qualified_name in const.DEFAULT_IGNORED_EXCEPTIONS:
            return None

    if event.setdefault("tags", {}).get("include_context"):
        cxtest = get_extra_context(odoo.http.request)
        info_request = ["tags", "user", "extra", "request"]

        for item in info_request:
            info_item = event.setdefault(item, {})
            info_item.update(cxtest.setdefault(item, {}))

    raven_processor = SanitizeOdooCookiesProcessor()
    raven_processor.process(event)

    return event


# ------------------------ BTL Code Changes - START ------------------------------ #
def _get_record_ids(params):
    """Return the IDs of the records a call works on, never any values"""
    ids = params.get("ids")
    if ids is None and params.get("args"):
        ids = params["args"][0]
    if isinstance(ids, int):
        ids = [ids]
    if not isinstance(ids, list) or not all(type(item) is int for item in ids):
        return []
    return ids[:20]


def before_send_log(log, hint):
    """Add the user and what he was doing to a Sentry log line.

    Of the data of the call only model, method, record IDs and company IDs are
    added. The query string is left out, because it can contain login tokens.
    The login is left out when it may belong to someone else: for the superuser and
    during an impersonation.
    Lines without a request (cron jobs, server start) stay as they are.
    """
    try:
        request = odoo.http.request
        if not request:
            return log
        attributes = log["attributes"]
        uid = request.env.uid if request.env is not None else request.session.uid
        if uid:
            attributes["user.id"] = str(uid)
        # After "become superuser" or an impersonation, the session has a new user
        # ID, but still the login of the person who signed in
        switched = uid == odoo.SUPERUSER_ID or request.session.get(
            "impersonate_from_uid"
        )
        if uid and request.session.uid == uid and not switched:
            attributes["user.email"] = request.session.login or ""
        attributes["url.path"] = request.httprequest.path

        params = request.params
        model = params.get("model") or params.get("__model__")
        method = params.get("method") or params.get("__method__")
        if isinstance(model, str) and isinstance(method, str):
            attributes["odoo.model"] = model
            attributes["odoo.method"] = method
            record_ids = _get_record_ids(params)
            if record_ids:
                attributes["odoo.record_ids"] = ",".join(map(str, record_ids))
            context = (params.get("kwargs") or params).get("context") or {}
            company_ids = _get_record_ids({"ids": context.get("allowed_company_ids")})
            if company_ids:
                attributes["odoo.company_ids"] = ",".join(map(str, company_ids))
    except Exception:  # pylint: disable=broad-except
        # Logging must never break a request
        return log
    return log


# ---------------------------------- END ----------------------------------------- #


def get_odoo_commit(odoo_dir):
    """Attempts to get Odoo git commit from :param:`odoo_dir`."""
    if not odoo_dir:
        return
    try:
        return fetch_git_sha(odoo_dir)
    except InvalidGitRepository:
        _logger.debug("Odoo directory: '%s' not a valid git repository", odoo_dir)


def initialize_sentry(config):  # noqa: C901
    """Setup an instance of :class:`sentry_sdk.Client`.
    :param config: Sentry configuration
    :param client: class used to instantiate the sentry_sdk client.
    """
    enabled = config.get("sentry_enabled", False)
    if not (HAS_SENTRY_SDK and enabled):
        return
    _logger.info("Initializing sentry...")
    if config.get("sentry_odoo_dir") and config.get("sentry_release"):
        _logger.debug(
            "Both sentry_odoo_dir and \
                       sentry_release defined, choosing sentry_release"
        )
    if config.get("sentry_transport"):
        warnings.warn(
            "`sentry_transport` has been deprecated.  "
            "Its not neccesary send it, will use `HttpTranport` by default.",
            DeprecationWarning,
            stacklevel=1,
        )
    options = {}
    for option in const.get_sentry_options():
        value = config.get(f"sentry_{option.key}", option.default)
        if isinstance(option.converter, abc.Callable):
            value = option.converter(value)
        options[option.key] = value

    # ------------------------ BTL Code Changes - START ------------------------------ #
    if options["environment"] is None:
        # `config` is the [sentry] section here, not odoo.tools.config; db_name is a list since 19.0.
        db_names = odoo.tools.config["db_name"]
        regex_match_dev = re.search("^btlnet\\-(.*)\\-[0-9]+$", db_names[0]) if db_names else None
        if regex_match_dev and regex_match_dev.group(1):
            options["environment"] = regex_match_dev.group(1)
        else:
            options["environment"] = "production"
    # ---------------------------------- END ----------------------------------------- #

    # ------------------------ BTL Code Changes - START ------------------------------ #
    # Sentry Logs, off by default. Values are strings when read from odoo.conf.
    logs_enabled = str(config.get("sentry_logs_enabled", "")).strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    options["enable_logs"] = logs_enabled
    if logs_enabled:
        options["logging_level"] = const.get_sentry_logging(
            config.get("sentry_logging_level", const.DEFAULT_LOG_LEVEL),
            config.get("sentry_logs_level", const.DEFAULT_LOG_LEVEL),
        )
        options["before_send_log"] = before_send_log
    # ---------------------------------- END ----------------------------------------- #

    exclude_loggers = const.split_multiple(
        config.get("sentry_exclude_loggers", const.DEFAULT_EXCLUDE_LOGGERS)
    )

    if not options.get("release"):
        options["release"] = config.get(
            "sentry_release", get_odoo_commit(config.get("sentry_odoo_dir"))
        )

    # Change name `ignore_exceptions` (with raven)
    # to `ignore_errors' (sentry_sdk)
    options["ignore_errors"] = options["ignore_exceptions"]
    del options["ignore_exceptions"]

    options["before_send"] = before_send

    options["integrations"] = [
        options["logging_level"],
        ThreadingIntegration(propagate_hub=True),
    ]
    # Remove logging_level, since in sentry_sdk is include in 'integrations'
    del options["logging_level"]

    client = sentry_sdk.init(**options)

    sentry_sdk.set_tag("include_context", config.get("sentry_include_context", True))

    if exclude_loggers:
        for item in exclude_loggers:
            ignore_logger(item)
            # -------------------- BTL Code Changes - START -------------------------- #
            # Newer sentry_sdk versions keep a separate ignore list for logs
            if hasattr(sentry_logging, "ignore_logger_for_sentry_logs"):
                sentry_logging.ignore_logger_for_sentry_logs(item)
            # ------------------------------ END ------------------------------------- #

    global _ORIGINAL_APPLICATION_CALL

    # The server app is already registered so patch it here.
    # this is mostly a defensive fallback
    if server and server.app is not odoo.http.root:
        server.app = SentryWsgiMiddleware(server.app)

    # Patch the actual WSGI entrypoint while keeping
    # odoo.http.Application as a class
    # odoo.http.root as the regular root/application object
    if _ORIGINAL_APPLICATION_CALL is None:
        _ORIGINAL_APPLICATION_CALL = odoo.http.Application.__call__

        def sentry_application_call(self, environ, start_response):
            middleware = getattr(self, "_sentry_wsgi_middleware", None)
            if middleware is None:
                middleware = SentryWsgiMiddleware(
                    _ORIGINAL_APPLICATION_CALL.__get__(self, type(self))
                )
                self._sentry_wsgi_middleware = middleware
            return middleware(environ, start_response)

        odoo.http.Application.__call__ = sentry_application_call

    if config.get("sentry_startup_message", True) not in (False, "False", "false"):
        with sentry_sdk.new_scope() as scope:
            scope.set_extra("debug", False)
            sentry_sdk.capture_message("Starting Odoo Server", "info")

    return client


def post_load():
    initialize_sentry(sentry_config)
