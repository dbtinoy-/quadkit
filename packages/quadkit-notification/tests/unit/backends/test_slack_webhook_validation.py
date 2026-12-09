"""Slack notifier webhook validation tests."""

from __future__ import annotations

import pytest

from quadkit.notification.backends.slack.slack_notifier import SlackNotifier


def test_slack_notifier_rejects_invalid_webhook_scheme() -> None:
    with pytest.raises(ValueError, match="absolute http"):
        SlackNotifier(webhook_url="file:///etc/passwd")


def test_slack_notifier_rejects_webhook_without_host() -> None:
    with pytest.raises(ValueError, match="absolute http"):
        SlackNotifier(webhook_url="https://")


def test_slack_notifier_accepts_https_webhook() -> None:
    notifier = SlackNotifier(webhook_url="https://hooks.slack.com/services/T/B/X")
    assert notifier._webhook_url.startswith("https://")
