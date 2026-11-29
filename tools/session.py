"""
Browser session / cookie management for each job platform.

Cookies are stored as JSON files under ~/.job-apply-mcp/sessions/<platform>.json
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import select
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from playwright.async_api import BrowserContext, Page, async_playwright

from config import APP_DIR, SESSIONS_DIR, ensure_dirs, get_user_agent

logger = logging.getLogger(__name__)

# LinkedIn is driven through a persistent Firefox profile rather than saved
# cookies (it ties its session to browser fingerprint/local storage, so a
# cookie-only replay gets logged out). Search and apply both launch this
# same profile directory, so the login has to happen inside it.
BROWSER_PROFILES_DIR = APP_DIR / "browser-profiles"
PERSISTENT_PROFILE_PLATFORMS = {"linkedin"}

PLATFORM_LOGIN_URLS: dict[str, str] = {
    "linkedin": "https://www.linkedin.com/login",
    "naukri": "https://www.naukri.com/mnjuser/login",
    "wellfound": "https://wellfound.com/login",
    "indeed": "https://secure.indeed.com/auth",
    "hirist": "https://www.hirist.tech/login",
    "glassdoor": "https://www.glassdoor.co.in/profile/login_input.htm",
    "instahyre": "https://www.instahyre.com/login/",
    "cutshort": "https://cutshort.io/login",
}

SUPPORTED_PLATFORMS = tuple(PLATFORM_LOGIN_URLS.keys())


PLATFORM_HOST_SUFFIXES: dict[str, tuple[str, ...]] = {
    "linkedin": ("linkedin.com",),
    "naukri": ("naukri.com",),
    "wellfound": ("wellfound.com",),
    "indeed": ("indeed.com",),
    "hirist": ("hirist.tech",),
    "glassdoor": ("glassdoor.co.in", "glassdoor.com"),
    "instahyre": ("instahyre.com",),
    "cutshort": ("cutshort.io",),
}
AUTH_PATH_PATTERN = re.compile(
    r"(?:^|[/_.-])(?:login|signin|sign[-_]?in|auth|checkpoint|challenge)"
    r"(?=$|[/_.-])",
    re.IGNORECASE,
)
DEFAULT_LOGIN_CONFIRMATION_TIMEOUT_SECONDS = 300.0
NAUKRI_PROFILE_URL = "https://www.naukri.com/mnjuser/profile"
EMAIL_PATTERN = re.compile(
    r"(?<![A-Z0-9.!#$%&'*+/=?^_`{|}~-])"
    r"[A-Z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"[A-Z0-9](?:[A-Z0-9-]{0,61}[A-Z0-9])?"
    r"(?:\.[A-Z0-9](?:[A-Z0-9-]{0,61}[A-Z0-9])?)+"
    r"(?![A-Z0-9.!#$%&'*+/=?^_`{|}~-])",
    re.IGNORECASE,
)
CancelRequested = Callable[[], Awaitable[bool]]


class LoginCancelledError(RuntimeError):
    """Raised when the user cancels an interactive platform login."""


def _looks_authenticated_url(platform: str, url: str) -> bool:
    """Return whether *url* looks like a post-login page for *platform*.

    The host check is important for OAuth flows: leaving a platform's login
    URL for an identity provider is not proof that login completed.  Path
    markers deliberately exclude the query string because job sites commonly
    keep values such as ``from=login`` after a successful redirect.
    """
    try:
        parsed = urlsplit(url)
    except (TypeError, ValueError):
        return False
    if parsed.scheme not in {"http", "https"}:
        return False
    hostname = (parsed.hostname or "").rstrip(".").lower()
    allowed_suffixes = PLATFORM_HOST_SUFFIXES.get(platform, ())
    if not any(
        hostname == suffix or hostname.endswith(f".{suffix}")
        for suffix in allowed_suffixes
    ):
        return False

    return AUTH_PATH_PATTERN.search(parsed.path.lower()) is None


def _terminal_entered() -> bool:
    """Consume a pending Enter press without blocking the worker event loop."""
    try:
        if sys.stdin is None or not sys.stdin.isatty():
            return False
        readable, _, _ = select.select([sys.stdin], [], [], 0)
        if not readable:
            return False
        sys.stdin.readline()
        return True
    except (AttributeError, OSError, ValueError):
        # Background services and test runners may not expose a selectable
        # stdin. Automatic browser detection remains available in that case.
        return False


def _login_confirmation_timeout_seconds() -> float:
    raw = os.getenv(
        "JOB_APPLY_LOGIN_TIMEOUT_SECONDS",
        str(DEFAULT_LOGIN_CONFIRMATION_TIMEOUT_SECONDS),
    )
    try:
        return max(1.0, float(raw))
    except ValueError:
        logger.warning(
            "Invalid JOB_APPLY_LOGIN_TIMEOUT_SECONDS=%r; using %.0f seconds",
            raw,
            DEFAULT_LOGIN_CONFIRMATION_TIMEOUT_SECONDS,
        )
        return DEFAULT_LOGIN_CONFIRMATION_TIMEOUT_SECONDS


async def _wait_for_login_confirmation(
    platform: str,
    page: Page,
    *,
    timeout_seconds: float | None = None,
    poll_interval: float = 0.5,
    stable_seconds: float = 1.5,
    cancel_requested: CancelRequested | None = None,
) -> str:
    """Wait for a stable post-login URL or a non-blocking Enter fallback.

    Returns ``"detected"`` for browser-side detection and ``"terminal"``
    when the user confirms through stdin.  Requiring the authenticated-looking
    URL to remain stable avoids saving cookies during an intermediate redirect.
    """
    timeout = (
        _login_confirmation_timeout_seconds()
        if timeout_seconds is None
        else max(0.0, float(timeout_seconds))
    )
    prompt = (
        f"\n  Complete the {platform} login in the browser, then return here "
        "and press Enter if it is not detected automatically... "
    )
    if sys.stdin is not None and sys.stdin.isatty():
        print(prompt, end="", flush=True)
    logger.info(
        "Waiting up to %.0f seconds for %s login to complete",
        timeout,
        platform,
    )

    poll = max(0.01, float(poll_interval))
    stable_for = max(0.0, float(stable_seconds))
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    authenticated_since: float | None = None

    while True:
        if cancel_requested is not None and await cancel_requested():
            raise LoginCancelledError(
                f"The {platform} login was cancelled by the user"
            )
        if page.is_closed():
            raise RuntimeError(
                f"The {platform} login window was closed before the session "
                "could be saved"
            )

        now = loop.time()
        current_url = page.url
        if _looks_authenticated_url(platform, current_url):
            authenticated_since = authenticated_since or now
            if now - authenticated_since >= stable_for:
                logger.info("Detected completed %s login at %s", platform, current_url)
                return "detected"
        else:
            authenticated_since = None

        if _terminal_entered():
            logger.info("Terminal confirmation received for %s login", platform)
            return "terminal"

        remaining = deadline - now
        if remaining <= 0:
            raise TimeoutError(
                f"Timed out after {timeout:.0f} seconds waiting for {platform} "
                "login. Start Connect again and finish the login in the "
                "browser window."
            )
        await asyncio.sleep(min(poll, remaining))


def _cookie_path(platform: str) -> Path:
    return SESSIONS_DIR / f"{platform}.json"


def _email_from_text(value: Any) -> str | None:
    """Return one normalized email address from a display value."""
    match = EMAIL_PATTERN.search(str(value or ""))
    return match.group(0).lower()[:255] if match else None


def _naukri_account_from_cookies(cookies: list[dict[str, Any]]) -> str | None:
    """Read Naukri's verified email claim from its authenticated cookie.

    This is a fallback for profile-page rendering failures. JWT signatures
    cannot be verified locally, so the cookie must still be scoped to the
    Naukri domain, unexpired, and explicitly mark the email as verified.
    """
    for cookie in cookies:
        if cookie.get("name") != "nauk_at":
            continue
        domain = str(cookie.get("domain") or "").lstrip(".").lower()
        if domain != "naukri.com" and not domain.endswith(".naukri.com"):
            continue
        parts = str(cookie.get("value") or "").split(".")
        if len(parts) != 3:
            continue
        try:
            payload = parts[1]
            payload += "=" * (-len(payload) % 4)
            claims = json.loads(base64.urlsafe_b64decode(payload))
            expires_at = claims.get("exp")
            if expires_at is not None and float(expires_at) <= time.time():
                continue
            if claims.get("ud_emailVerified") is not True:
                continue
            email = _email_from_text(claims.get("ud_email"))
            if email:
                return email
        except (ValueError, TypeError, json.JSONDecodeError, UnicodeDecodeError):
            continue
    return None


async def _naukri_authenticated_account(
    page: Page,
    context: BrowserContext,
) -> tuple[str | None, str | None]:
    """Identify the account represented by the current Naukri session.

    The authenticated profile is authoritative. The verified email claim in
    the Naukri-scoped session cookie is a fallback when the profile UI fails
    to render or changes its CSS.
    """
    try:
        await page.goto(
            NAUKRI_PROFILE_URL,
            wait_until="domcontentloaded",
            timeout=30_000,
        )
        if _looks_authenticated_url("naukri", page.url):
            values = page.locator("[class*='detail-value-text']")
            await values.first.wait_for(state="visible", timeout=8_000)
            for text in await values.all_inner_texts():
                email = _email_from_text(text)
                if email:
                    return email, "profile_page"
    except Exception as exc:
        logger.warning("Could not read Naukri account from profile page: %s", exc)

    try:
        email = _naukri_account_from_cookies(await context.cookies())
    except Exception as exc:
        logger.warning("Could not read Naukri account from session cookie: %s", exc)
        email = None
    return (email, "session_claim") if email else (None, None)


async def _interactive_login_persistent(
    platform: str,
    url: str,
    *,
    cancel_requested: CancelRequested | None = None,
) -> dict[str, Any]:
    """
    Log in inside the persistent browser profile that search/apply reuse.

    Saving cookies would be useless here: the search and apply flows launch
    this profile directory directly and never load the cookie jar, so the
    login must be performed in the profile itself.
    """
    profile_dir = BROWSER_PROFILES_DIR / platform
    profile_dir.mkdir(parents=True, exist_ok=True)
    BROWSER_PROFILES_DIR.chmod(0o700)
    profile_dir.chmod(0o700)

    async with async_playwright() as pw:
        context = await pw.firefox.launch_persistent_context(
            str(profile_dir), headless=False,
            viewport={"width": 1280, "height": 800},
            locale="en-IN", timezone_id="Asia/Kolkata",
        )
        try:
            page = context.pages[0] if context.pages else await context.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=30_000)
            logger.info(
                "Browser opened for %s. Log in (password or OTP) — the session "
                "is stored in the profile itself.",
                platform,
            )
            confirmation_mode = await _wait_for_login_confirmation(
                platform,
                page,
                cancel_requested=cancel_requested,
            )
            logged_in = _looks_authenticated_url(platform, page.url)
        finally:
            await context.close()

    return {
        "success": True,
        "platform": platform,
        "storage": f"persistent browser profile: {profile_dir}",
        "looks_logged_in": logged_in,
        "confirmation_mode": confirmation_mode,
        "note": (
            "If looks_logged_in is false, re-run and complete the login "
            "before the window closes."
        ),
    }


def has_session(platform: str) -> bool:
    """Return True if saved cookies exist for the platform."""
    return _cookie_path(platform).is_file()


async def load_cookies(context: BrowserContext, platform: str) -> bool:
    """
    Load saved cookies into a Playwright BrowserContext.
    Returns True if cookies were loaded.
    """
    path = _cookie_path(platform)
    if not path.is_file():
        logger.warning("No saved session for %s", platform)
        return False
    cookies = json.loads(path.read_text())
    await context.add_cookies(cookies)
    logger.info("Loaded %d cookies for %s", len(cookies), platform)
    return True


async def save_cookies_from_context(
    context: BrowserContext, platform: str
) -> int:
    """Persist current cookies from a BrowserContext to disk."""
    ensure_dirs()
    cookies = await context.cookies()
    path = _cookie_path(platform)
    path.write_text(json.dumps(cookies, indent=2))
    path.chmod(0o600)
    logger.info("Saved %d cookies for %s", len(cookies), platform)
    return len(cookies)


async def interactive_login(
    platform: str,
    *,
    cancel_requested: CancelRequested | None = None,
) -> dict[str, Any]:
    """
    Open a **visible** browser window so the user can log in manually.
    Save the session when the browser reaches a stable post-login URL, with a
    terminal Enter press available as a manual fallback.

    Returns a status dict.
    """
    platform = platform.lower().strip()
    if platform not in PLATFORM_LOGIN_URLS:
        return {
            "success": False,
            "error": f"Unsupported platform '{platform}'. Choose from: {', '.join(SUPPORTED_PLATFORMS)}",
        }

    url = PLATFORM_LOGIN_URLS[platform]
    ensure_dirs()

    if platform in PERSISTENT_PROFILE_PLATFORMS:
        return await _interactive_login_persistent(
            platform,
            url,
            cancel_requested=cancel_requested,
        )

    async with async_playwright() as pw:
        # Use Firefox — Chromium gets TLS-fingerprint blocked by many job sites
        browser = await pw.firefox.launch(headless=False)
        context = await browser.new_context(
            user_agent=get_user_agent(),
            viewport={"width": 1280, "height": 800},
            locale="en-IN",
            timezone_id="Asia/Kolkata",
        )

        # Load existing cookies if any (lets user resume partial sessions)
        await load_cookies(context, platform)

        try:
            page = await context.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=30_000)

            logger.info("Browser opened for %s login. Please log in manually.", platform)
            confirmation_mode = await _wait_for_login_confirmation(
                platform,
                page,
                cancel_requested=cancel_requested,
            )
            account_label = None
            account_label_source = None
            if platform == "naukri":
                account_label, account_label_source = (
                    await _naukri_authenticated_account(page, context)
                )
            count = await save_cookies_from_context(context, platform)
        finally:
            await browser.close()

    return {
        "success": True,
        "platform": platform,
        "cookies_saved": count,
        "session_path": str(_cookie_path(platform)),
        "confirmation_mode": confirmation_mode,
        "account_label": account_label,
        "account_label_verified": bool(account_label),
        "account_label_source": account_label_source,
    }
