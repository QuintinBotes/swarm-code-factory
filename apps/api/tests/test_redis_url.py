"""The Redis URL forge builds from the chart's parts (#405).

The chart gives ``FORGE_REDIS_URL`` without credentials and ``FORGE_REDIS_PASSWORD``
from the operator's secret. A generated password may hold any URL-reserved
character, so it must be escaped into the URL and come back out unchanged in
redis-py, kombu (the Celery broker) and the Celery result backend.
"""

from __future__ import annotations

import ssl
import uuid
from urllib.parse import urlsplit

import pytest
import redis
from celery import Celery
from kombu import Connection

from scf_api.settings import Settings, redis_url_from_env, with_redis_password

#: Every character that breaks a URL's authority, plus the ones unquote treats specially.
PASSWORD = "p@ss/w:rd#?%2F+ &x"


def test_the_password_is_escaped_into_a_url_without_one() -> None:
    url = with_redis_password("redis://cache.example.com:6379/0", PASSWORD)
    assert urlsplit(url).hostname == "cache.example.com"
    assert urlsplit(url).port == 6379
    assert redis.ConnectionPool.from_url(url).connection_kwargs["password"] == PASSWORD
    assert Connection(url).password == PASSWORD


def test_a_url_that_carries_a_password_wins() -> None:
    url = "redis://:from-the-url@cache.example.com:6379/0"
    assert with_redis_password(url, PASSWORD) == url


def test_no_password_leaves_the_url_alone() -> None:
    assert with_redis_password("redis://cache.example.com:6379/0", "") == (
        "redis://cache.example.com:6379/0"
    )


def test_every_reader_sees_the_password(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORGE_REDIS_URL", "redis://cache.example.com:6379/0")
    monkeypatch.setenv("FORGE_REDIS_PASSWORD", PASSWORD)
    assert redis_url_from_env() == Settings().redis_url
    assert urlsplit(redis_url_from_env()).password is not None


def test_a_tls_url_names_the_certificate_requirement_celery_and_redis_py_need() -> None:
    """The URL the chart renders with ``externalRedis.tls.enabled``."""
    url = with_redis_password("rediss://cache.example.com:6380/0?ssl_cert_reqs=required", PASSWORD)
    pool = redis.ConnectionPool.from_url(url)
    assert pool.connection_class is redis.SSLConnection
    assert pool.connection_kwargs["ssl_cert_reqs"] == "required"
    assert pool.connection_kwargs["password"] == PASSWORD
    # Celery refuses a rediss:// result backend without ssl_cert_reqs; this builds.
    backend = Celery(broker=url, backend=url).backend
    assert backend.connparams["ssl_cert_reqs"] == ssl.CERT_REQUIRED
    assert backend.connparams["password"] == PASSWORD


def test_a_password_with_reserved_characters_connects(redis_url: str) -> None:
    """A real Redis user whose password holds every reserved character."""
    admin = redis.Redis.from_url(redis_url)
    user = f"forge-405-{uuid.uuid4().hex[:8]}"
    admin.acl_setuser(
        user,
        enabled=True,
        passwords=[f"+{PASSWORD}"],
        commands=["+@all"],
        keys=["*"],
        channels=["*"],
    )
    try:
        base = urlsplit(redis_url)
        url = with_redis_password(base._replace(netloc=f"{user}@{base.netloc}").geturl(), PASSWORD)
        assert redis.Redis.from_url(url).ping()
        app = Celery(broker=url, backend=url)
        assert app.backend.client.ping()
        with app.connection_for_write() as conn:
            conn.ensure_connection(max_retries=1)
    finally:
        admin.acl_deluser(user)
        admin.close()
