"""Provider alert adapters (F17).

Maps PagerDuty / Datadog / Sentry / Grafana / Alertmanager webhooks to the normalized
:class:`scf_contracts.incident.IncidentAlert`. Adapters are pure (no network)
and signature-verify over the exact raw request bytes (Alertmanager, which cannot
sign, by a bearer token).
"""

from __future__ import annotations

from scf_contracts.incident import AlertProvider
from scf_integrations.alerts.alertmanager import AlertmanagerAlertAdapter
from scf_integrations.alerts.base import BaseAlertAdapter
from scf_integrations.alerts.datadog import DatadogAlertAdapter
from scf_integrations.alerts.grafana import GrafanaAlertAdapter
from scf_integrations.alerts.pagerduty import PagerDutyAlertAdapter
from scf_integrations.alerts.sentry import SentryAlertAdapter

__all__ = [
    "ALERT_ADAPTERS",
    "AlertmanagerAlertAdapter",
    "BaseAlertAdapter",
    "DatadogAlertAdapter",
    "GrafanaAlertAdapter",
    "PagerDutyAlertAdapter",
    "SentryAlertAdapter",
    "get_alert_adapter",
]

#: Registry of the shipped provider adapters, keyed by provider.
ALERT_ADAPTERS: dict[AlertProvider, BaseAlertAdapter] = {
    AlertProvider.PAGERDUTY: PagerDutyAlertAdapter(),
    AlertProvider.DATADOG: DatadogAlertAdapter(),
    AlertProvider.SENTRY: SentryAlertAdapter(),
    AlertProvider.GRAFANA: GrafanaAlertAdapter(),
    AlertProvider.ALERTMANAGER: AlertmanagerAlertAdapter(),
}


def get_alert_adapter(provider: AlertProvider | str) -> BaseAlertAdapter:
    """Return the adapter for ``provider``; raise ``KeyError`` when unsupported."""
    key = AlertProvider(provider) if not isinstance(provider, AlertProvider) else provider
    return ALERT_ADAPTERS[key]
