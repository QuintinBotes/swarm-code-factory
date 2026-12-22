"""Prometheus Alertmanager adapter (#790)."""

from __future__ import annotations

from scf_contracts.incident import AlertProvider
from scf_integrations.alerts.grafana import GrafanaAlertAdapter

__all__ = ["AlertmanagerAlertAdapter"]


class AlertmanagerAlertAdapter(GrafanaAlertAdapter):
    """Alertmanager's webhook, whose body Grafana's follows.

    It cannot sign a body, so the delivery carries the secret as a bearer token.
    """

    provider = AlertProvider.ALERTMANAGER
    signature_header = "Authorization"

    def sign(self, secret: str, body: bytes) -> str:
        return f"Bearer {secret}"
