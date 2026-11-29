import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from fastapi.testclient import TestClient
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from system_monitoring.auth import (
    COOKIE,
    MAX_LOGIN_SOURCES,
    LoginRateLimiter,
    verify_password,
)
from system_monitoring.main import create_app

CREDENTIALS = {"username": "admin", "password": "test-operator-password"}


def test_inventory_dashboard_and_api_docs_require_sign_in(app):
    with TestClient(app) as anonymous:
        for path in [
            "/api/v1/services",
            "/api/v1/incidents",
            "/api/v1/dashboard",
            "/api/v1/notifications",
            "/docs",
            "/openapi.json",
        ]:
            assert anonymous.get(path).status_code == 401
        assert anonymous.get("/").status_code == 200
        assert anonymous.get("/assets/app.js").status_code == 200
        assert anonymous.get("/ready").status_code == 200


def test_sessions_are_http_only_revocable_and_passwords_are_hashed(app):
    with TestClient(app) as browser:
        response = browser.post("/api/auth/login", json=CREDENTIALS)
        assert response.status_code == 200
        cookie = response.headers["set-cookie"]
        assert "HttpOnly" in cookie and "SameSite=strict" in cookie
        assert COOKIE not in response.json()
        token = browser.cookies[COOKIE]
        with app.state.database.connect() as connection:
            stored = connection.execute("SELECT password_hash FROM administrators").fetchone()[0]
            session = connection.execute("SELECT token_hash FROM sessions").fetchone()[0]
        assert CREDENTIALS["password"] not in stored
        assert token != session
        assert browser.get("/api/auth/session").json()["username"] == "admin"
        assert browser.post("/api/auth/logout").status_code == 403
        csrf = response.json()["csrf_token"]
        assert browser.post("/api/auth/logout", headers={"X-CSRF-Token": csrf}).status_code == 204
        browser.cookies.set(COOKIE, token)
        assert browser.get("/api/v1/services").status_code == 401


def test_csrf_and_origin_validation_prevent_cross_site_changes(client):
    payload = {"name": "Example", "url": "https://example.com"}
    assert (
        client.post("/api/v1/services", json=payload, headers={"X-CSRF-Token": "wrong"}).status_code
        == 403
    )
    assert (
        client.post(
            "/api/v1/services", json=payload, headers={"Origin": "https://other.example"}
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/auth/login", json=CREDENTIALS, headers={"Origin": "https://other.example"}
        ).status_code
        == 403
    )
    assert client.post("/api/v1/services", json=payload).status_code == 201


def test_unexpected_or_malformed_host_cannot_replace_the_server_origin(app):
    with TestClient(app) as browser:
        unexpected = browser.post(
            "/api/auth/login",
            json=CREDENTIALS,
            headers={"Host": "attacker.example", "Origin": "http://testserver"},
        )
        poisoned = browser.post(
            "/api/auth/login",
            json=CREDENTIALS,
            headers={
                "Host": "testserver/forged?path=",
                "Origin": "http://attacker.example",
            },
        )
        fallback = browser.post(
            "/api/auth/login",
            json=CREDENTIALS,
            headers={"Host": "testserver/forged?path=", "Origin": "http://testserver"},
        )
        assert unexpected.status_code == 403
        assert poisoned.status_code == 403
        assert fallback.status_code == 200


def test_expired_session_cannot_read_management_data(client, app):
    with app.state.database.connect() as connection:
        connection.execute("UPDATE sessions SET expires_at=?", (time.time() - 1,))
    assert client.get("/api/v1/services").status_code == 401
    assert client.get("/api/auth/session").status_code == 401


def test_failed_sign_in_attempts_are_limited_per_source_without_global_lockout(app):
    with TestClient(app, client=("203.0.113.10", 4000)) as browser:
        for _ in range(5):
            response = browser.post(
                "/api/auth/login", json={**CREDENTIALS, "password": "incorrect"}
            )
            assert response.status_code == 401
            assert "incorrect" not in response.text
        limited = browser.post("/api/auth/login", json=CREDENTIALS)
        assert limited.status_code == 429
        assert limited.headers["retry-after"] == "60"
        assert browser.get("/health").status_code == 200
        assert browser.get("/ready").status_code == 200

    with app.state.database.connect() as connection:
        connection.execute(
            "UPDATE administrators SET failed_attempts=5, locked_until=? WHERE id=1",
            (time.time() + 60,),
        )

    with TestClient(app, client=("203.0.113.11", 4000)) as administrator:
        assert administrator.post("/api/auth/login", json=CREDENTIALS).status_code == 200

    with app.state.database.connect() as connection:
        administrator = connection.execute(
            "SELECT failed_attempts, locked_until FROM administrators"
        ).fetchone()
    assert tuple(administrator) == (0, 0)


def test_invalid_username_and_password_have_the_same_response(app):
    with TestClient(app) as browser:
        wrong_user = browser.post("/api/auth/login", json={**CREDENTIALS, "username": "unknown"})
        wrong_password = browser.post(
            "/api/auth/login", json={**CREDENTIALS, "password": "incorrect"}
        )
    assert wrong_user.status_code == wrong_password.status_code == 401
    assert wrong_user.json()["error"] == wrong_password.json()["error"]


def test_login_rate_limit_source_state_is_bounded():
    limiter = LoginRateLimiter(attempt_limit=5, window_seconds=60)
    for index in range(MAX_LOGIN_SOURCES + 1):
        source = f"192.0.2.{index}"
        reservation, retry_after = limiter.reserve(source)
        assert reservation is not None
        assert retry_after == 0
        limiter.failed(source, reservation)
    assert len(limiter.attempts) == MAX_LOGIN_SOURCES


def test_login_rate_limit_admission_is_atomic_for_concurrent_attempts(app, monkeypatch):
    barrier = Barrier(5)

    def coordinated_verify(password, encoded):
        barrier.wait(timeout=5)
        return verify_password(password, encoded)

    monkeypatch.setattr("system_monitoring.auth.verify_password", coordinated_verify)
    with TestClient(app, client=("203.0.113.60", 4000)) as browser:
        with ThreadPoolExecutor(max_workers=20) as pool:
            responses = list(
                pool.map(
                    lambda _: browser.post(
                        "/api/auth/login",
                        json={**CREDENTIALS, "password": "incorrect"},
                    ),
                    range(20),
                )
            )
        statuses = [response.status_code for response in responses]
        assert statuses.count(401) == 5
        assert statuses.count(429) == 15
        assert all(
            response.headers.get("retry-after")
            for response in responses
            if response.status_code == 429
        )
        assert browser.get("/health").status_code == 200
    monkeypatch.undo()
    with TestClient(app, client=("203.0.113.61", 4000)) as other_source:
        assert other_source.post("/api/auth/login", json=CREDENTIALS).status_code == 200


def test_login_rate_limit_reservation_is_released_after_authentication_exception(app, monkeypatch):
    def fail_verification(password, encoded):
        raise RuntimeError("verification failed")

    monkeypatch.setattr("system_monitoring.auth.verify_password", fail_verification)
    with TestClient(app, raise_server_exceptions=False) as browser:
        assert browser.post("/api/auth/login", json=CREDENTIALS).status_code == 500
    monkeypatch.setattr("system_monitoring.auth.verify_password", lambda password, encoded: False)
    with TestClient(app) as browser:
        assert (
            browser.post(
                "/api/auth/login", json={**CREDENTIALS, "password": "incorrect"}
            ).status_code
            == 401
        )


def test_success_does_not_clear_other_in_flight_reservations():
    limiter = LoginRateLimiter(attempt_limit=2, window_seconds=60)
    first, _ = limiter.reserve("198.51.100.70")
    second, _ = limiter.reserve("198.51.100.70")
    assert first is not None and second is not None
    limiter.succeeded("198.51.100.70", second)
    third, _ = limiter.reserve("198.51.100.70")
    assert third is not None
    limiter.release("198.51.100.70", first)
    limiter.release("198.51.100.70", third)


def test_login_rate_limit_expires_without_sleeping(app, monkeypatch):
    now = [100.0]
    monkeypatch.setattr("system_monitoring.auth.time.monotonic", lambda: now[0])
    with TestClient(app, client=("203.0.113.20", 4000)) as browser:
        for _ in range(5):
            assert (
                browser.post(
                    "/api/auth/login", json={**CREDENTIALS, "password": "incorrect"}
                ).status_code
                == 401
            )
        assert browser.post("/api/auth/login", json=CREDENTIALS).status_code == 429
        now[0] += 60
        assert browser.post("/api/auth/login", json=CREDENTIALS).status_code == 200


def test_shared_network_clients_share_one_failure_budget(app):
    with TestClient(app, client=("198.51.100.10", 4000)) as first:
        for _ in range(5):
            assert (
                first.post(
                    "/api/auth/login", json={**CREDENTIALS, "password": "incorrect"}
                ).status_code
                == 401
            )
    with TestClient(app, client=("198.51.100.10", 9000)) as second:
        assert second.post("/api/auth/login", json=CREDENTIALS).status_code == 429


def test_equivalent_ipv6_source_addresses_share_one_failure_budget(app):
    expanded = ("2001:0db8:0000:0000:0000:0000:0000:0001", 4000)
    compressed = ("2001:db8::1", 9000)
    with TestClient(app, client=expanded) as first:
        for _ in range(5):
            assert (
                first.post(
                    "/api/auth/login", json={**CREDENTIALS, "password": "incorrect"}
                ).status_code
                == 401
            )
    with TestClient(app, client=compressed) as second:
        assert second.post("/api/auth/login", json=CREDENTIALS).status_code == 429


def test_forwarding_headers_cannot_rotate_a_direct_clients_identity(app):
    with TestClient(app, client=("198.51.100.20", 4000)) as browser:
        for index in range(5):
            response = browser.post(
                "/api/auth/login",
                json={**CREDENTIALS, "password": "incorrect"},
                headers={
                    "X-Forwarded-For": f"192.0.2.{index + 1}",
                    "X-Real-IP": f"192.0.2.{index + 10}",
                    "Forwarded": f"for=192.0.2.{index + 20}",
                },
            )
            assert response.status_code == 401
        assert (
            browser.post(
                "/api/auth/login",
                json=CREDENTIALS,
                headers={"X-Forwarded-For": "192.0.2.200"},
            ).status_code
            == 429
        )


def test_trusted_proxy_uses_sanitized_forwarded_client_identity(app):
    proxied = ProxyHeadersMiddleware(app, trusted_hosts="10.0.0.0/8")
    with TestClient(proxied, client=("10.0.0.2", 4000)) as browser:
        for _ in range(5):
            assert (
                browser.post(
                    "/api/auth/login",
                    json={**CREDENTIALS, "password": "incorrect"},
                    headers={"X-Forwarded-For": "198.51.100.30"},
                ).status_code
                == 401
            )
        assert (
            browser.post(
                "/api/auth/login",
                json=CREDENTIALS,
                headers={"X-Forwarded-For": "198.51.100.31"},
            ).status_code
            == 200
        )


def test_only_trusted_proxy_can_supply_https_scheme(app):
    proxied = ProxyHeadersMiddleware(app, trusted_hosts="10.0.0.0/8")
    headers = {
        "Host": "monitor.example.com",
        "Origin": "https://monitor.example.com",
        "X-Forwarded-For": "198.51.100.40",
        "X-Forwarded-Proto": "https",
    }
    with TestClient(proxied, client=("10.0.0.2", 4000)) as trusted:
        assert trusted.post("/api/auth/login", json=CREDENTIALS, headers=headers).status_code == 200
    with TestClient(proxied, client=("203.0.113.40", 4000)) as direct:
        assert direct.post("/api/auth/login", json=CREDENTIALS, headers=headers).status_code == 403


def test_login_rate_limit_state_resets_on_application_restart(settings):
    source = ("203.0.113.50", 4000)
    with TestClient(create_app(settings), client=source) as first:
        for _ in range(5):
            assert (
                first.post(
                    "/api/auth/login", json={**CREDENTIALS, "password": "incorrect"}
                ).status_code
                == 401
            )
        assert first.post("/api/auth/login", json=CREDENTIALS).status_code == 429
    restarted = create_app(settings.model_copy(update={"admin_password": None}))
    with TestClient(restarted, client=source) as second:
        assert second.post("/api/auth/login", json=CREDENTIALS).status_code == 200


def test_initial_password_does_not_overwrite_an_existing_account(settings):
    with TestClient(create_app(settings)) as first:
        assert first.post("/api/auth/login", json=CREDENTIALS).status_code == 200
    changed = settings.model_copy(update={"admin_password": None})
    with TestClient(create_app(changed)) as restarted:
        assert restarted.post("/api/auth/login", json=CREDENTIALS).status_code == 200


def test_secure_cookie_flag_and_public_interface_security_headers(settings):
    application = create_app(settings.model_copy(update={"secure_cookies": True}))
    with TestClient(application, base_url="https://testserver") as browser:
        login = browser.post("/api/auth/login", json=CREDENTIALS)
        assert "Secure" in login.headers["set-cookie"]
        response = browser.get("/")
        assert "script-src 'self'" in response.headers["content-security-policy"]
        assert response.headers["cache-control"] == "no-store"
        assert browser.get("/api/v1/services").status_code == 200


def test_unconfigured_administrator_has_no_default_credentials(settings):
    with TestClient(create_app(settings.model_copy(update={"admin_password": None}))) as browser:
        assert browser.post("/api/auth/login", json=CREDENTIALS).status_code == 503
        assert browser.get("/api/v1/services").status_code == 401


def test_password_recovery_revokes_sessions_and_updates_the_account(
    client, app, settings, monkeypatch
):
    import sys

    from system_monitoring.admin import main

    monkeypatch.setenv("MONITOR_DATABASE_PATH", str(settings.database_path))
    monkeypatch.setattr(sys, "argv", ["admin", "--reset-password"])
    monkeypatch.setattr("getpass.getpass", lambda prompt: "replacement-password-for-testing")
    main()
    assert client.get("/api/v1/services").status_code == 401
    assert client.post("/api/auth/login", json=CREDENTIALS).status_code == 401
    assert (
        client.post(
            "/api/auth/login", json={**CREDENTIALS, "password": "replacement-password-for-testing"}
        ).status_code
        == 200
    )


def test_session_remains_valid_after_application_restart(settings):
    with TestClient(create_app(settings)) as first:
        assert first.post("/api/auth/login", json=CREDENTIALS).status_code == 200
        token = first.cookies[COOKIE]
    with TestClient(create_app(settings.model_copy(update={"admin_password": None}))) as restarted:
        restarted.cookies.set(COOKIE, token)
        assert restarted.get("/api/auth/session").json()["username"] == "admin"
        assert restarted.get("/api/v1/services").status_code == 200
