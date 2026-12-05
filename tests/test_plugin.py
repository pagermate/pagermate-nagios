import argparse
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("pagermate_nagios", ROOT / "notify-pagermate.py")
plugin = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = plugin
spec.loader.exec_module(plugin)


def settings(**overrides):
    values = dict(client_key="pmc_" + "a" * 32, client_secret="pms_" + "b" * 64,
                  service_id="c" * 32, instance="nagios-east", critical=False)
    values.update(overrides)
    return plugin.Settings(**values)


def notification(kind="PROBLEM", host="web-01", check="HTTP", state="CRITICAL", output="Connection refused", object_type="service"):
    return plugin.Notification(kind, host, check, state, output, object_type)


class Response:
    status = 200

    def __init__(self, data=None, raw=None):
        self.raw = raw if raw is not None else json.dumps({"success": True, "data": data or {"status": "triggered"}}).encode()

    def read(self, size):
        return self.raw[:size]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class MatchingTests(unittest.TestCase):
    def test_problem_and_recovery_share_identity_despite_state_and_output_changes(self):
        problem = plugin.build_payload(settings(), notification())
        recovery = plugin.build_payload(settings(), notification(kind="RECOVERY", state="OK", output="HTTP 200"))
        self.assertEqual("trigger", problem["action"])
        self.assertEqual("resolve", recovery["action"])
        self.assertEqual(problem["deduplication_key"], recovery["deduplication_key"])
        self.assertNotIn("incident_id", recovery)
        self.assertNotIn("auto_resolve", recovery)

    def test_hosts_services_and_installations_have_distinct_keys(self):
        identities = [
            plugin.deduplication_key(settings(), notification()),
            plugin.deduplication_key(settings(), notification(host="web-02")),
            plugin.deduplication_key(settings(), notification(check="SSH")),
            plugin.deduplication_key(settings(instance="nagios-west"), notification()),
            plugin.deduplication_key(settings(), notification(check="-", state="DOWN", object_type="host")),
            plugin.deduplication_key(settings(), notification(check="-")),
        ]
        self.assertEqual(len(identities), len(set(identities)))

    def test_delimiters_and_long_unicode_names_do_not_collide_or_exceed_api_limits(self):
        a = plugin.deduplication_key(settings(), notification(host="a/b", check="c"))
        b = plugin.deduplication_key(settings(), notification(host="a", check="b/c"))
        self.assertNotEqual(a, b)
        payload = plugin.build_payload(settings(), notification(host="überwacht" * 100, output="x" * 20000))
        self.assertLessEqual(len(payload["title"]), 255)
        self.assertLessEqual(len(payload["body"]), 10000)
        self.assertLessEqual(len(payload["deduplication_key"]), 255)

    def test_host_recovery_reuses_the_host_problem_key(self):
        problem = notification(check="-", state="DOWN", object_type="host")
        recovery = notification(kind="RECOVERY", check="-", state="UP", object_type="host")
        self.assertEqual(plugin.build_payload(settings(), problem)["deduplication_key"],
                         plugin.build_payload(settings(), recovery)["deduplication_key"])

    def test_severity_mapping_and_explicit_critical_override(self):
        for state, object_type, default, critical in [
            ("WARNING", "service", "medium", "medium"), ("UNKNOWN", "service", "high", "high"),
            ("CRITICAL", "service", "high", "critical"), ("DOWN", "host", "high", "critical"),
            ("UNREACHABLE", "host", "high", "high"),
        ]:
            with self.subTest(state=state):
                event = notification(state=state, object_type=object_type)
                self.assertEqual(default, plugin.build_payload(settings(), event)["severity"])
                self.assertEqual(critical, plugin.build_payload(settings(critical=True), event)["severity"])
                self.assertEqual(default, plugin.build_payload(settings(critical=True), event, False)["severity"])


class InputTests(unittest.TestCase):
    def args(self, values=None, object_type=None):
        return argparse.Namespace(values=values or [], object_type=object_type)

    def test_environment_macros_preserve_output_without_shell_interpolation(self):
        output = "check failed: 'quoted'; $(command) & <details>"
        event = plugin.read_notification(self.args(object_type="service"), {
            "NAGIOS_NOTIFICATIONTYPE": "PROBLEM", "NAGIOS_HOSTNAME": "web-01",
            "NAGIOS_SERVICEDESC": "Web availability", "NAGIOS_SERVICESTATE": "CRITICAL",
            "NAGIOS_SERVICEOUTPUT": output,
        })
        self.assertEqual(output, event.output)
        self.assertEqual("Web availability", event.check)

    def test_host_environment_uses_host_state_even_when_service_macros_exist(self):
        event = plugin.read_notification(self.args(object_type="host"), {
            "NAGIOS_NOTIFICATIONTYPE": "RECOVERY", "NAGIOS_HOSTNAME": "web-01",
            "NAGIOS_HOSTSTATE": "UP", "NAGIOS_HOSTOUTPUT": "PING OK",
            "NAGIOS_SERVICEDESC": "HTTP", "NAGIOS_SERVICESTATE": "CRITICAL",
        })
        self.assertEqual(("host", "-", "UP"), (event.object_type, event.check, event.state))

    def test_positional_inputs_infer_object_type_and_normalize_states(self):
        event = plugin.read_notification(self.args(["recovery", "web-01", "-", "up", "PING OK"]), {})
        self.assertEqual(("RECOVERY", "host", "UP"), (event.notification_type, event.object_type, event.state))

    def test_inconsistent_states_missing_names_and_wrong_argument_counts_are_rejected(self):
        for values in [
            ["RECOVERY", "web-01", "HTTP", "CRITICAL", "failed"],
            ["PROBLEM", "web-01", "HTTP", "OK", "healthy"],
            ["PROBLEM", "", "HTTP", "WARNING", "failed"],
            ["PROBLEM", "web-01", "-", "CRITICAL", "failed"],
            ["PROBLEM"],
        ]:
            with self.subTest(values=values), self.assertRaises(plugin.PluginError):
                plugin.read_notification(self.args(values), {})

    def test_non_problem_notifications_are_ignored_without_reading_credentials(self):
        with patch.object(plugin, "load_settings") as config, patch.object(plugin, "deliver") as send, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(0, plugin.main([], {"NAGIOS_NOTIFICATIONTYPE": "ACKNOWLEDGEMENT"}))
        config.assert_not_called()
        send.assert_not_called()


class ConfigurationTests(unittest.TestCase):
    def test_inline_settings_deliver_positional_problem_and_recovery(self):
        configured = settings()
        constants = {"CLIENT_KEY": configured.client_key, "CLIENT_SECRET": configured.client_secret,
                     "SERVICE_ID": configured.service_id, "INSTANCE": configured.instance,
                     "CRITICAL_DEFAULT": True}
        with patch.multiple(plugin, **constants), patch.object(plugin, "deliver", side_effect=[{}, {"status": "resolved"}]) as send, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(0, plugin.main(["PROBLEM", "web-01", "HTTP check", "CRITICAL", "Unavailable"], {}))
            self.assertEqual(0, plugin.main(["RECOVERY", "web-01", "HTTP check", "OK", "Recovered"], {}))
        problem, recovery = [call.args[0] for call in send.call_args_list]
        self.assertEqual("critical", problem["severity"])
        self.assertEqual("trigger", problem["action"])
        self.assertEqual("resolve", recovery["action"])
        self.assertEqual(problem["deduplication_key"], recovery["deduplication_key"])

    def write_config(self, folder, **overrides):
        values = vars(settings(**overrides))
        path = Path(folder) / "pagermate.ini"
        path.write_text("[pagermate]\n" + "\n".join("{} = {}".format(k, str(v).lower() if isinstance(v, bool) else v) for k, v in values.items()), encoding="utf-8")
        path.chmod(0o640)
        return path

    def test_protected_configuration_loads_without_exposing_secrets_in_repr(self):
        with tempfile.TemporaryDirectory() as folder:
            result = plugin.load_settings(self.write_config(folder))
            self.assertEqual(settings().service_id, result.service_id)
            self.assertNotIn(settings().client_secret, repr(result))

    def test_blank_or_invalid_values_are_rejected_without_disclosing_them(self):
        for field in ["client_key", "client_secret", "service_id", "instance"]:
            with self.subTest(field=field), tempfile.TemporaryDirectory() as folder:
                path = self.write_config(folder, **{field: ""})
                with self.assertRaises(plugin.PluginError):
                    plugin.load_settings(path)

    @unittest.skipUnless(os.name == "posix", "POSIX permission modes")
    def test_world_readable_and_group_writable_configs_are_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            path = self.write_config(folder)
            for mode in [0o644, 0o660, 0o666]:
                path.chmod(mode)
                with self.subTest(mode=mode), self.assertRaises(plugin.PluginError):
                    plugin.load_settings(path)

    def test_malformed_ini_errors_do_not_echo_secret_lines(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "broken.ini"
            path.write_text("[pagermate]\n" + settings().client_secret, encoding="utf-8")
            path.chmod(0o600)
            with self.assertRaises(plugin.PluginError) as error:
                plugin.load_settings(path)
            self.assertNotIn(settings().client_secret, str(error.exception))


class DeliveryTests(unittest.TestCase):
    def payload(self):
        return plugin.build_payload(settings(), notification())

    def test_form_encoding_and_retry_idempotency(self):
        error = urllib.error.HTTPError(plugin.ENDPOINT, 503, "Unavailable", {}, io.BytesIO(b""))
        with patch.object(plugin.urllib.request, "build_opener") as make, patch.object(plugin.time, "sleep"):
            make.return_value.open.side_effect = [error, Response(), Response()]
            self.assertEqual("triggered", plugin.deliver(self.payload())["status"])
            requests = [call.args[0] for call in make.return_value.open.call_args_list]
            self.assertEqual(requests[0].get_header("Idempotency-key"), requests[1].get_header("Idempotency-key"))
            fields = urllib.parse.parse_qs(requests[0].data.decode())
            self.assertEqual(["trigger"], fields["action"])
            self.assertEqual([settings().client_secret], fields["client_secret"])
            self.assertNotIn("?", requests[0].full_url)
            plugin.deliver(self.payload())
            self.assertNotEqual(requests[0].get_header("Idempotency-key"), make.return_value.open.call_args.args[0].get_header("Idempotency-key"))

    def test_auth_failures_are_not_retried_and_do_not_echo_api_response(self):
        raw = settings().client_secret.encode()
        error = urllib.error.HTTPError(plugin.ENDPOINT, 401, "Unauthorized", {}, io.BytesIO(raw))
        with patch.object(plugin.urllib.request, "build_opener") as make:
            make.return_value.open.side_effect = error
            with self.assertRaises(plugin.PluginError) as caught:
                plugin.deliver(self.payload())
            self.assertEqual(1, make.return_value.open.call_count)
            self.assertNotIn(settings().client_secret, str(caught.exception))

    def test_retry_after_is_respected_without_exceeding_notification_timeout(self):
        for seconds, retries in [("1", 2), ("60", 1), ("invalid", 1)]:
            with self.subTest(seconds=seconds), patch.object(plugin.urllib.request, "build_opener") as make, patch.object(plugin.time, "sleep") as sleep:
                error = urllib.error.HTTPError(plugin.ENDPOINT, 429, "Limit", {"Retry-After": seconds}, io.BytesIO(b""))
                make.return_value.open.side_effect = [error, Response()]
                if retries == 2:
                    plugin.deliver(self.payload())
                    sleep.assert_called_once_with(1)
                else:
                    with self.assertRaises(plugin.PluginError):
                        plugin.deliver(self.payload())
                    sleep.assert_not_called()
                self.assertEqual(retries, make.return_value.open.call_count)

    def test_network_retries_are_bounded(self):
        with patch.object(plugin.urllib.request, "build_opener") as make, patch.object(plugin.time, "sleep"):
            make.return_value.open.side_effect = urllib.error.URLError("offline")
            with self.assertRaises(plugin.PluginError):
                plugin.deliver(self.payload())
            self.assertEqual(3, make.return_value.open.call_count)

    def test_certificate_errors_fail_without_disabling_tls_verification(self):
        with patch.object(plugin.urllib.request, "build_opener") as make:
            make.return_value.open.side_effect = urllib.error.URLError(ssl.SSLCertVerificationError("untrusted"))
            with self.assertRaisesRegex(plugin.PluginError, "HTTPS verification failed"):
                plugin.deliver(self.payload())
            self.assertEqual(1, make.return_value.open.call_count)

    def test_invalid_and_oversized_responses_are_rejected(self):
        for raw in [b"not json", b"[]", b'{"success":false}', b'{"success":true,"data":[]}', b"x" * (plugin.MAX_RESPONSE_BYTES + 1)]:
            with self.subTest(raw=raw[:30]), patch.object(plugin.urllib.request, "build_opener") as make:
                make.return_value.open.return_value = Response(raw=raw)
                with self.assertRaises(plugin.PluginError):
                    plugin.deliver(self.payload())

    def test_recovery_results_and_service_auto_resolve_policy(self):
        for status, exit_code, text in [("resolved", 0, "resolved"), ("no_match", 0, "no matching incident"), ("triggered", 2, "Allow auto resolve")]:
            output = io.StringIO()
            with self.subTest(status=status), patch.object(plugin, "load_settings", return_value=settings()), patch.object(plugin, "deliver", return_value={"status": status}), contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
                code = plugin.main(["RECOVERY", "web-01", "HTTP", "OK", "HTTP 200"])
                self.assertEqual(exit_code, code)
                self.assertIn(text, output.getvalue())
                self.assertNotIn(settings().client_secret, output.getvalue())

    def test_redirects_do_not_receive_credentials_and_proxy_environment_is_ignored(self):
        paths = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                paths.append(self.path)
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                self.send_response(302)
                self.send_header("Location", "/credential-receiver")
                self.end_headers()

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            endpoint = "http://127.0.0.1:{}/redirect".format(server.server_port)
            with patch.object(plugin, "ENDPOINT", endpoint), patch.dict(os.environ, {"http_proxy": "http://127.0.0.1:1", "HTTP_PROXY": "http://127.0.0.1:1", "no_proxy": "", "NO_PROXY": ""}):
                with self.assertRaisesRegex(plugin.PluginError, "HTTP 302"):
                    plugin.deliver(self.payload())
            self.assertEqual(["/redirect"], paths)
        finally:
            server.shutdown()
            server.server_close()
            worker.join()


class CommandTests(unittest.TestCase):
    def test_help_and_version_do_not_require_credentials(self):
        for flag, text in [("--help", "--config"), ("--version", "1.0.0")]:
            result = subprocess.run([sys.executable, str(ROOT / "notify-pagermate.py"), flag], text=True, capture_output=True)
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertIn(text, result.stdout)


if __name__ == "__main__":
    unittest.main()
