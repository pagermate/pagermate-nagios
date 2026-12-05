# PagerMate for Nagios

[![Tests](https://github.com/pagermate/pagermate-nagios/actions/workflows/tests.yml/badge.svg)](https://github.com/pagermate/pagermate-nagios/actions/workflows/tests.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Connect Nagios Core to [PagerMate](https://pagermate.com/) for on-call alerting, escalation, and incident response. Report host and service problems to your team and automatically resolve the matching incident when the check recovers.

**[PagerMate](https://pagermate.com/) · [Documentation](https://docs.pagermate.com/docs/) · [Nagios integration guide](https://docs.pagermate.com/docs/nagios/)**

## Features

- **Automatic recovery:** `PROBLEM` triggers an incident; `RECOVERY` resolves it. No resolve flag or incident ID is required.
- **Stable matching:** Each Nagios installation, host, and check has its own deduplication key. Changing state or check output does not change the key.
- **Host and service notifications:** Supports host availability and individual service checks.
- **Configurable severity:** Use High by default, or map host `DOWN` and service `CRITICAL` to PagerMate Critical.
- **No Python dependencies:** Uses the Python standard library.
- **Protected delivery:** HTTPS certificate verification, redirect protection, bounded retries, and an idempotency key shared by retries of the same request.

## Requirements

- Nagios Core with notification commands enabled.
- Python 3.8 or later and a working system CA trust store.
- Outbound HTTPS access to `api.pagermate.com` on port 443.
- A [PagerMate account](https://web.pagermate.com/), API credentials, and an active destination service.

## 1. Prepare PagerMate

1. In PagerMate, create API credentials under **Settings → API credentials**.
2. Open the destination service and copy its public service ID.
3. Configure the service's escalation policy and responders.
4. Enable **Allow auto resolve** on the service.
5. Configure the service's incident grouping and deduplication window for your notification repeat interval.

Automatic recovery follows the destination service's **Allow auto resolve** setting. When it is disabled, PagerMate records the recovery without closing the incident, and the plugin reports that the incident remains open.

## 2. Install

```bash
git clone https://github.com/pagermate/pagermate-nagios.git
cd pagermate-nagios

sudo install -o root -g nagios -m 0750 notify-pagermate.py /usr/local/nagios/libexec/notify-pagermate.py
```

Adjust the Nagios account and paths for your installation. Edit only the settings at the top of the installed script:

```python
CLIENT_KEY = "YOUR_PAGERMATE_CLIENT_KEY"
CLIENT_SECRET = "YOUR_PAGERMATE_CLIENT_SECRET"
SERVICE_ID = "YOUR_32_CHARACTER_PUBLIC_SERVICE_ID"
INSTANCE = "nagios-production"
CRITICAL_DEFAULT = False
```

Use API credentials and the service ID from PagerMate. Keep `INSTANCE` stable and unique for this Nagios installation. Set `CRITICAL_DEFAULT` to `True` to map host `DOWN` and service `CRITICAL` to Critical by default.

The configured script contains your API secret. Keep it private, outside your checkout, and readable only by root and the Nagios account. Changes take effect on the next invocation.

## 3. Configure Nagios

### Add commands and a contact

Copy [`examples/pagermate.cfg`](examples/pagermate.cfg) into a directory loaded by Nagios, or include it with a `cfg_file` entry in `nagios.cfg`.

The file defines these commands:

```text
define command {
    command_name    notify-service-by-pagermate
    command_line    /usr/bin/python3 /usr/local/nagios/libexec/notify-pagermate.py '$NOTIFICATIONTYPE$' '$HOSTNAME$' '$SERVICEDESC$' '$SERVICESTATE$' '$SERVICEOUTPUT$' --critical false
}

define command {
    command_name    notify-host-by-pagermate
    command_line    /usr/bin/python3 /usr/local/nagios/libexec/notify-pagermate.py '$NOTIFICATIONTYPE$' '$HOSTNAME$' '-' '$HOSTSTATE$' '$HOSTOUTPUT$' --critical false
}
```

Keep Nagios's `illegal_macro_output_chars` filtering enabled, including the apostrophe, and use host and service names without shell metacharacters.

The example also includes `-critical` commands with `--critical true` and a `pagermate-critical` contact. Assign either `pagermate` or `pagermate-critical` to each object, not both.

It defines a `pagermate` contact with problem and recovery notifications enabled. Add that contact to the hosts and services you want to monitor. For an existing `contacts` list, append `pagermate` rather than replacing your other contacts.

Ensure the monitored objects also allow recovery notifications:

| Object | Notification options |
| --- | --- |
| Host | `d,u,r` |
| Service | `w,u,c,r` |

The `r` option is required for Nagios to send recoveries. Notification periods, hard-state rules, dependencies, downtime, and other Nagios notification filters still apply.

Validate the configuration and reload Nagios:

```bash
sudo /usr/local/nagios/bin/nagios -v /usr/local/nagios/etc/nagios.cfg
sudo systemctl reload nagios
```

## How automatic resolution works

For each notification, the plugin hashes a structured identity containing:

```text
Nagios instance + object type + host name + service description
```

Host availability uses its own object identity. The resulting `nagios:` key is sent as `deduplication_key` with both problem and recovery events.

| Nagios event | PagerMate action |
| --- | --- |
| Service problem: `WARNING`, `UNKNOWN`, or `CRITICAL` | `trigger` |
| Host problem: `DOWN` or `UNREACHABLE` | `trigger` |
| Service recovery: `OK` | `resolve`, using the same key |
| Host recovery: `UP` | `resolve`, using the same key |
| Other notification types | Ignored |

The key excludes state, output, severity, and notification type, so a recovery matches the original check even when its output has changed. No local incident-state file is needed. A recovery without a matching incident is treated as a successful no-op.

Keep `instance`, host names, service descriptions, and the destination service consistent between a problem and its recovery. Different Nagios installations should use different instance names. PagerMate's service settings control grouping of repeated problems and reopening of recently resolved incidents.

## Severity mapping

| Nagios state | Default | With `critical = true` |
| --- | --- | --- |
| Service `WARNING` | Medium | Medium |
| Service `UNKNOWN` | High | High |
| Service `CRITICAL` | High | Critical |
| Host `DOWN` | High | Critical |
| Host `UNREACHABLE` | High | High |

Use `--critical true` or `--critical false` on an individual command to override the configuration. Recovery events do not change the stored incident severity.

## Command-line usage

```text
notify-pagermate.py [--config FILE] NOTIFICATION HOST CHECK STATE OUTPUT [--critical true|false]
```

For host notifications, use `-` for `CHECK`. No environment-macro configuration is required.

### Verify problem and recovery delivery

These commands create an incident for `web-01 / HTTP` and then resolve that same check:

```bash
sudo -u nagios /usr/bin/python3 /usr/local/nagios/libexec/notify-pagermate.py \
  PROBLEM web-01 HTTP CRITICAL 'HTTP connection refused'

sudo -u nagios /usr/bin/python3 /usr/local/nagios/libexec/notify-pagermate.py \
  RECOVERY web-01 HTTP OK 'HTTP 200'
```

For multiple destination services, use separately configured script copies and commands pointing to each copy. An optional protected INI file can also be selected with `--config`; see [`config/pagermate.ini.example`](config/pagermate.ini.example).

## Delivery and exit codes

The plugin makes up to three attempts for transient network failures and retryable HTTP errors. Each attempt has a five-second timeout; retries reuse the same idempotency key. A long rate-limit delay is reported rather than blocking a Nagios notification worker.

| Exit code | Meaning |
| --- | --- |
| `0` | Event delivered, unmatched recovery accepted, or notification type intentionally ignored. |
| `2` | Invalid configuration, invalid notification, delivery failure, or recovery accepted without resolving the incident. |

Failures are written to standard error. API secrets and raw API error responses are not logged. HTTP proxy environment variables are ignored, and redirects are not followed.

If recoveries are missing, check the Nagios `r` notification option, the destination service's **Allow auto resolve** setting, and whether the instance, host, and check names match the problem notification.

## Development

Run the test suite with Python's built-in test runner:

```bash
python3 -m unittest discover -s tests -v
```

Tests cover host and service matching, automatic recoveries, severity mapping, configuration permissions, request encoding, retries, rate limits, redirects, and credential-safe error handling. Transport tests use synthetic values and a loopback HTTP server; they do not send events to PagerMate.

## Support and license

For setup and product documentation, visit [PagerMate Docs](https://docs.pagermate.com/docs/). Report plugin defects through [GitHub Issues](https://github.com/pagermate/pagermate-nagios/issues).

Released under the [MIT License](LICENSE).
