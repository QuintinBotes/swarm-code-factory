"""The Temporal test server every test suite's time-skipping environment starts (#290)."""

from datetime import timedelta

#: Pinned, because the SDK's ``"default"`` follows the newest release: with sdk-java
#: v1.41.0 the engine parity test never returns. Upgrade it as its own change.
TEST_SERVER_VERSION = "v1.40.0"

#: The SDK gives the server 5 seconds, which a busy machine doesn't keep to; a test whose
#: server doesn't start is skipped (#907).
TEST_SERVER_STARTUP_TIMEOUT = timedelta(seconds=60)
