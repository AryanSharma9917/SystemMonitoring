import json

from fastapi.testclient import TestClient

from system_monitoring.main import create_app

CREDENTIALS = {"username": "admin", "password": "test-operator-password"}


def test_normal_and_limit_sized_login_requests_are_accepted(settings):
    encoded = json.dumps(CREDENTIALS, separators=(",", ":")).encode()
    body = encoded + b" " * (2048 - len(encoded))
    application = create_app(settings.model_copy(update={"login_body_limit_bytes": 2048}))
    with TestClient(application) as browser:
        response = browser.post(
            "/api/auth/login", content=body, headers={"Content-Type": "application/json"}
        )
    assert response.status_code == 200


def test_declared_oversized_login_is_rejected_before_authentication(app, monkeypatch):
    def must_not_run(*args, **kwargs):
        raise AssertionError("authentication parsed an oversized request")

    monkeypatch.setattr(app.state.authentication, "login", must_not_run)
    with TestClient(app) as browser:
        response = browser.post(
            "/api/auth/login",
            content=b"x" * 4097,
            headers={"Content-Type": "application/json"},
        )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "request_too_large"
    assert response.json()["request_id"] == response.headers["X-Request-ID"]


def test_streamed_oversized_login_without_content_length_is_rejected(app):
    def chunks():
        yield b'{"username":"admin","password":"'
        yield b"x" * 4096
        yield b'"}'

    with TestClient(app) as browser:
        response = browser.post(
            "/api/auth/login",
            content=chunks(),
            headers={"Content-Type": "application/json"},
        )
    assert response.request.headers.get("content-length") is None
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "request_too_large"


def test_management_request_body_limit_is_enforced(client):
    response = client.post(
        "/api/v1/services",
        content=b"x" * 65537,
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "request_too_large"


def test_malformed_and_unexpected_login_content_is_rejected_without_echo(app):
    with TestClient(app) as browser:
        malformed = browser.post(
            "/api/auth/login",
            content=b'{"username":',
            headers={"Content-Type": "application/json"},
        )
        unexpected = browser.post(
            "/api/auth/login",
            content=b"private-credential-value",
            headers={"Content-Type": "text/plain"},
        )
    assert malformed.status_code == 422
    assert unexpected.status_code == 422
    assert "private-credential-value" not in unexpected.text
