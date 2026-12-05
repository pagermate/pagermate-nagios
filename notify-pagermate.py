#!/usr/bin/env python3
"""Send Nagios host and service notifications to PagerMate."""

import argparse
import configparser
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import ssl
import stat
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass

VERSION = "1.0.0"
ENDPOINT = "https://api.pagermate.com/v1/incident"
CLIENT_KEY = ""
CLIENT_SECRET = ""
SERVICE_ID = ""
INSTANCE = "nagios-production"
CRITICAL_DEFAULT = False
MAX_RESPONSE_BYTES = 65536
RETRYABLE_STATUSES = {408, 429, 500, 502, 503, 504}


class PluginError(Exception):
    """An actionable configuration, input, or delivery failure."""


@dataclass(frozen=True, repr=False)
class Settings:
    client_key: str
    client_secret: str
    service_id: str
    instance: str
    critical: bool = False


@dataclass(frozen=True)
class Notification:
    notification_type: str
    host: str
    check: str
    state: str
    output: str
    object_type: str


class NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def load_settings(filename=None):
    parser = configparser.ConfigParser(interpolation=None)
    if filename is None:
        parser.read_dict({"pagermate": {
            "client_key": CLIENT_KEY, "client_secret": CLIENT_SECRET,
            "service_id": SERVICE_ID, "instance": INSTANCE,
            "critical": str(CRITICAL_DEFAULT),
        }})
    else:
        try:
            with Path(filename).open(encoding="utf-8") as handle:
                mode = stat.S_IMODE(os.fstat(handle.fileno()).st_mode)
                if os.name == "posix" and mode & 0o027:
                    raise PluginError("Configuration must not be group-writable or accessible to other users; use mode 0640 or 0600.")
                parser.read_file(handle)
        except (OSError, UnicodeError, configparser.Error):
            raise PluginError("Cannot read configuration. Check the INI file and its permissions.") from None
    if not parser.has_section("pagermate"):
        raise PluginError("Configuration requires a [pagermate] section.")
    section = parser["pagermate"]
    values = {key: section.get(key, "").strip() for key in ("client_key", "client_secret", "service_id", "instance")}
    if not re.fullmatch(r"(?:pmc_)?[a-f0-9]{32}", values["client_key"]):
        raise PluginError("Configure a valid PagerMate client_key.")
    if not re.fullmatch(r"(?:[a-f0-9]{32}|pms_[a-f0-9]{32}|pms_[a-f0-9]{64})", values["client_secret"]):
        raise PluginError("Configure a valid PagerMate client_secret.")
    if not re.fullmatch(r"[a-f0-9]{32}", values["service_id"]):
        raise PluginError("Configure the destination service's 32-character public service_id.")
    if not values["instance"] or len(values["instance"]) > 80 or any(ord(char) < 32 for char in values["instance"]):
        raise PluginError("Configure a stable instance name containing 1–80 printable characters.")
    try:
        critical = section.getboolean("critical", fallback=False)
    except ValueError:
        raise PluginError("critical must be true or false.") from None
    return Settings(**values, critical=critical)


def read_notification(args, environment):
    if args.values:
        if len(args.values) != 5:
            raise PluginError("Provide NOTIFICATION HOST CHECK STATE OUTPUT, or use Nagios environment macros.")
        kind, host, check, state, output = args.values
        object_type = "host" if check == "-" else "service"
        if args.object_type and args.object_type != object_type:
            raise PluginError("The object type does not match CHECK; use '-' for host notifications.")
    else:
        object_type = args.object_type or ("service" if environment.get("NAGIOS_SERVICEDESC") else "host")
        prefix = "NAGIOS_SERVICE" if object_type == "service" else "NAGIOS_HOST"
        kind = environment.get("NAGIOS_NOTIFICATIONTYPE", "")
        host = environment.get("NAGIOS_HOSTNAME", "")
        check = environment.get("NAGIOS_SERVICEDESC", "") if object_type == "service" else "-"
        state = environment.get(prefix + "STATE", "")
        output = environment.get(prefix + "OUTPUT", "")
    kind, state = kind.strip().upper(), state.strip().upper()
    if not kind:
        raise PluginError("Notification type is missing. Provide NOTIFICATION HOST CHECK STATE OUTPUT.")
    if kind not in {"PROBLEM", "RECOVERY"}:
        return None
    if not host or not check:
        raise PluginError("Host and check names must not be empty.")
    allowed = {"UP", "DOWN", "UNREACHABLE"} if object_type == "host" else {"OK", "WARNING", "CRITICAL", "UNKNOWN"}
    healthy = "UP" if object_type == "host" else "OK"
    if state not in allowed or (kind == "RECOVERY") != (state == healthy):
        raise PluginError("Notification type and state do not describe a valid Nagios problem or recovery.")
    return Notification(kind, host, check, state, output, object_type)


def deduplication_key(settings, notification):
    identity = [settings.instance, notification.object_type, notification.host,
                notification.check if notification.object_type == "service" else None]
    encoded = json.dumps(identity, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return "nagios:" + hashlib.sha256(encoded).hexdigest()


def build_payload(settings, notification, critical=None):
    critical = settings.critical if critical is None else critical
    severity = "medium" if notification.state == "WARNING" else "high"
    if critical and notification.state in {"CRITICAL", "DOWN"}:
        severity = "critical"
    title = notification.host if notification.object_type == "host" else notification.host + " / " + notification.check
    body = "Nagios instance: {}\nHost: {}\nCheck: {}\nState: {}\n\n{}".format(
        settings.instance, notification.host, notification.check, notification.state, notification.output)
    return {
        "client_key": settings.client_key,
        "client_secret": settings.client_secret,
        "service_id": settings.service_id,
        "action": "resolve" if notification.notification_type == "RECOVERY" else "trigger",
        "title": title[:255],
        "body": body[:10000],
        "severity": severity,
        "source": "Nagios: " + settings.instance,
        "deduplication_key": deduplication_key(settings, notification),
    }


def deliver(payload):
    body = urllib.parse.urlencode(payload).encode("utf-8")
    idempotency_key = "nagios-" + uuid.uuid4().hex
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirects(),
                                        urllib.request.HTTPSHandler(context=ssl.create_default_context()))
    for attempt in range(3):
        request = urllib.request.Request(ENDPOINT, data=body, method="POST", headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
            "Idempotency-Key": idempotency_key,
            "User-Agent": "PagerMate-Nagios/" + VERSION,
        })
        try:
            with opener.open(request, timeout=5) as response:
                if response.status not in {200, 201}:
                    raise PluginError("PagerMate returned an unexpected HTTP status.")
                raw = response.read(MAX_RESPONSE_BYTES + 1)
            if len(raw) > MAX_RESPONSE_BYTES:
                raise PluginError("PagerMate response exceeded the size limit.")
            try:
                result = json.loads(raw)
            except (ValueError, UnicodeError):
                raise PluginError("PagerMate returned an invalid response.") from None
            if not isinstance(result, dict) or result.get("success") is not True or not isinstance(result.get("data"), dict):
                raise PluginError("PagerMate did not confirm the event.")
            return result["data"]
        except urllib.error.HTTPError as error:
            status = error.code
            retry_after = error.headers.get("Retry-After", "") if error.headers else ""
            error.close()
            if status not in RETRYABLE_STATUSES or attempt == 2:
                raise PluginError("PagerMate rejected the event (HTTP {}). Check credentials, service settings, and API availability.".format(status)) from None
            if status == 429:
                if not retry_after.isdigit() or int(retry_after) > 2:
                    raise PluginError("PagerMate rate limit reached. Retry after the server's rate-limit window.") from None
                delay = int(retry_after)
            else:
                delay = attempt + 1
        except (urllib.error.URLError, OSError, socket.timeout) as error:
            reason = getattr(error, "reason", error)
            if isinstance(reason, ssl.SSLError):
                raise PluginError("HTTPS verification failed. Check the system CA trust store and clock.") from None
            if attempt == 2:
                raise PluginError("Cannot reach PagerMate over HTTPS after three attempts.") from None
            delay = attempt + 1
        time.sleep(delay)


def main(argv=None, environment=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("values", nargs="*", metavar="NOTIFICATION HOST CHECK STATE OUTPUT")
    parser.add_argument("--config", help="optional INI configuration instead of settings at the top of the script")
    parser.add_argument("--object-type", choices=("host", "service"), help="object whose Nagios environment macros to read")
    parser.add_argument("--critical", choices=("true", "false"), help="map CRITICAL and DOWN to Critical severity")
    parser.add_argument("--version", action="version", version="%(prog)s " + VERSION)
    args = parser.parse_args(argv)
    try:
        notification = read_notification(args, os.environ if environment is None else environment)
        if notification is None:
            print("PAGERMATE OK - Notification type ignored.")
            return 0
        settings = load_settings(args.config)
        critical = None if args.critical is None else args.critical == "true"
        payload = build_payload(settings, notification, critical)
        result = deliver(payload)
        if payload["action"] == "resolve":
            if result.get("status") == "no_match":
                print("PAGERMATE OK - Recovery received; no matching incident.")
            elif result.get("status") == "resolved":
                print("PAGERMATE OK - Matching incident resolved.")
            else:
                raise PluginError("Recovery recorded, but the incident remains open. Enable Allow auto resolve on the PagerMate service.")
        else:
            print("PAGERMATE OK - Problem delivered.")
        return 0
    except PluginError as error:
        print("PAGERMATE ERROR - " + str(error), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
