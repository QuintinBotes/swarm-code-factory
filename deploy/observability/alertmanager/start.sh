#!/bin/sh
# Start Alertmanager with the receivers the operator has configured (#942,
# docs/self-hosting/observability.md): alertmanager.yml ends at `receivers:`, and this
# adds the two its routes name. A receiver with no settings sends nothing.
#   external  external.yml, the operator's email, Slack, PagerDuty or webhook settings
#   scf       SCF's own alert webhook, when webhook-url exists
set -eu

config=/etc/alertmanager
operator=/run/secrets/alertmanager
out=/alertmanager/alertmanager.yml

receiver() {
	echo "  - name: $1"
	if [ -n "$2" ]; then
		sed 's/^/    /' "$2"
		echo
	fi
}

external=
if grep -qs '_configs:' "$operator/external.yml"; then
	external=$operator/external.yml
else
	echo "WARNING: deploy/secrets/alertmanager/external.yml is missing, empty or unreadable: no alert leaves SCF, so nobody hears when SCF itself is down. See docs/self-hosting/observability.md#where-alerts-go" >&2
fi
scf=
if [ -e "$operator/webhook-url" ]; then scf=$config/scf-receiver.yml; fi

cp "$config/alertmanager.yml" "$out"
receiver external "$external" >>"$out"
receiver scf "$scf" >>"$out"

amtool check-config "$out"
exec alertmanager --config.file="$out" --storage.path=/alertmanager "$@"
