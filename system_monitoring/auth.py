"""Single-administrator password verification and revocable server-side sessions."""

import hashlib
import ipaddress
import logging
import math
import secrets
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from threading import Lock

from fastapi import HTTPException, Request

from system_monitoring.storage import Database

COOKIE = "monitor_session"
ITERATIONS = 600_000
MAX_LOGIN_SOURCES = 4096
logger = logging.getLogger("system_monitoring.authentication")


@dataclass
class LoginSourceState:
    failures: deque[float] = field(default_factory=deque)
    reservations: dict[int, float] = field(default_factory=dict)


class LoginRateLimiter:
    def __init__(
        self, attempt_limit: int, window_seconds: int, max_sources: int = MAX_LOGIN_SOURCES
    ) -> None:
        self.attempt_limit = attempt_limit
        self.window_seconds = window_seconds
        self.max_sources = max_sources
        self.attempts: OrderedDict[str, LoginSourceState] = OrderedDict()
        self.lock = Lock()
        self.next_reservation = 0

    def reserve(self, source: str) -> tuple[int | None, int]:
        now = time.monotonic()
        with self.lock:
            state = self.attempts.get(source)
            if state is not None:
                self._remove_expired(state, now)
                if len(state.failures) + len(state.reservations) >= self.attempt_limit:
                    self.attempts.move_to_end(source)
                    return None, self._retry_after(state, now)
            else:
                if not self._make_room(now):
                    return None, self.window_seconds
                state = LoginSourceState()
                self.attempts[source] = state

            self.next_reservation += 1
            reservation = self.next_reservation
            state.reservations[reservation] = now
            self.attempts.move_to_end(source)
            return reservation, 0

    def failed(self, source: str, reservation: int) -> None:
        now = time.monotonic()
        with self.lock:
            state = self.attempts.get(source)
            if state is None:
                return
            if state.reservations.pop(reservation, None) is None:
                return
            self._remove_expired(state, now)
            state.failures.append(now)
            self.attempts.move_to_end(source)

    def succeeded(self, source: str, reservation: int) -> None:
        with self.lock:
            state = self.attempts.get(source)
            if state is None or state.reservations.pop(reservation, None) is None:
                return
            state.failures.clear()
            self._remove_if_empty(source, state)

    def release(self, source: str, reservation: int) -> None:
        with self.lock:
            state = self.attempts.get(source)
            if state is None or state.reservations.pop(reservation, None) is None:
                return
            self._remove_if_empty(source, state)

    def _remove_expired(self, state: LoginSourceState, now: float) -> None:
        cutoff = now - self.window_seconds
        while state.failures and state.failures[0] <= cutoff:
            state.failures.popleft()

    def _retry_after(self, state: LoginSourceState, now: float) -> int:
        oldest = min((*state.failures, *state.reservations.values()))
        return max(1, math.ceil(oldest + self.window_seconds - now))

    def _make_room(self, now: float) -> bool:
        for source, state in list(self.attempts.items()):
            self._remove_expired(state, now)
            if not state.failures and not state.reservations:
                self.attempts.pop(source)
        if len(self.attempts) < self.max_sources:
            return True

        available = [
            len(state.failures) for state in self.attempts.values() if not state.reservations
        ]
        if not available:
            return False
        fewest_failures = min(available)
        source = next(
            source
            for source, state in self.attempts.items()
            if not state.reservations and len(state.failures) == fewest_failures
        )
        self.attempts.pop(source)
        return True

    def _remove_if_empty(self, source: str, state: LoginSourceState) -> None:
        if not state.failures and not state.reservations:
            self.attempts.pop(source, None)
        else:
            self.attempts.move_to_end(source)


def password_hash(password: str) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), ITERATIONS).hex()
    return f"pbkdf2_sha256${ITERATIONS}${salt}${digest}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        algorithm, iterations, salt, expected = encoded.split("$")
        if algorithm != "pbkdf2_sha256" or int(iterations) != ITERATIONS:
            return False
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), ITERATIONS).hex()
        return secrets.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def normalize_client_source(source: str) -> str:
    try:
        address = ipaddress.ip_address(source)
    except ValueError:
        return source.lower()[:253]
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        return str(address.ipv4_mapped)
    return address.compressed


def same_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if origin and origin.rstrip("/") != str(request.base_url).rstrip("/"):
        raise HTTPException(403, "Cross-origin requests are not allowed")


class Authentication:
    def __init__(self, database: Database, settings):
        self.database, self.settings = database, settings
        self.login_limiter = LoginRateLimiter(
            settings.login_attempt_limit, settings.login_window_seconds
        )

    def bootstrap(self) -> None:
        if not self.settings.admin_password:
            return
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if not connection.execute("SELECT id FROM administrators").fetchone():
                connection.execute(
                    "INSERT INTO administrators(id, username, password_hash) VALUES(1,?,?)",
                    (
                        self.settings.admin_username,
                        password_hash(self.settings.admin_password.get_secret_value()),
                    ),
                )

    def login(self, username: str, password: str, source: str, request_id: str) -> dict:
        denied = False
        reservation, retry_after = self.login_limiter.reserve(source)
        if reservation is None:
            logger.warning(
                "Sign-in rate limit applied",
                extra={
                    "request_id": request_id,
                    "client_source": source,
                    "retry_after": retry_after,
                },
            )
            raise HTTPException(
                429,
                "Too many sign-in attempts; try again later",
                headers={"Retry-After": str(retry_after)},
            )
        try:
            with self.database.connect() as connection:
                admin = connection.execute("SELECT * FROM administrators WHERE id=1").fetchone()
                if admin is None:
                    raise HTTPException(503, "Administrator access has not been configured")
                # Always verify the password, including incorrect usernames.
                valid_password = verify_password(password, admin["password_hash"])
                if not valid_password or not secrets.compare_digest(
                    username.encode(), admin["username"].encode()
                ):
                    denied = True
            if not denied:
                with self.database.connect() as connection:
                    connection.execute("BEGIN IMMEDIATE")
                    current = connection.execute(
                        "SELECT username, password_hash FROM administrators WHERE id=1"
                    ).fetchone()
                    if current is None or current["password_hash"] != admin["password_hash"]:
                        denied = True
                    else:
                        connection.execute(
                            "UPDATE administrators SET failed_attempts=0, locked_until=0"
                        )
                        connection.execute(
                            "DELETE FROM sessions WHERE expires_at<=?", (time.time(),)
                        )
                        # Bound storage even when a valid operator signs in repeatedly.
                        connection.execute(
                            "DELETE FROM sessions WHERE token_hash IN ("
                            "SELECT token_hash FROM sessions "
                            "ORDER BY created_at DESC LIMIT -1 OFFSET 19)"
                        )
                        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
                        expires = time.time() + self.settings.session_seconds
                        connection.execute(
                            "INSERT INTO sessions VALUES (?,?,?,?)",
                            (token_hash(token), csrf, expires, time.time()),
                        )
            if denied:
                self.login_limiter.failed(source, reservation)
                logger.warning(
                    "Sign-in failed",
                    extra={"request_id": request_id, "client_source": source},
                )
        except BaseException:
            self.login_limiter.release(source, reservation)
            raise
        if denied:
            raise HTTPException(401, "Incorrect username or password")
        self.login_limiter.succeeded(source, reservation)
        logger.info(
            "Administrator signed in",
            extra={"request_id": request_id, "client_source": source},
        )
        return {
            "token": token,
            "csrf_token": csrf,
            "expires_at": expires,
            "username": admin["username"],
        }

    def session(self, request: Request) -> dict:
        raw = request.cookies.get(COOKIE, "")
        if not raw:
            raise HTTPException(401, "Sign in to continue")
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT s.*, a.username FROM sessions s CROSS JOIN administrators a "
                "WHERE s.token_hash=? AND s.expires_at>?",
                (token_hash(raw), time.time()),
            ).fetchone()
        if row is None:
            raise HTTPException(401, "Your session has expired; sign in again")
        return dict(row)


def require_admin(request: Request) -> dict:
    session = request.app.state.authentication.session(request)
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        same_origin(request)
        csrf = request.headers.get("X-CSRF-Token", "")
        if not secrets.compare_digest(csrf.encode(), session["csrf_token"].encode()):
            raise HTTPException(403, "Refresh your session before making changes")
    return session
