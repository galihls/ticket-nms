"""Integrasi Single Sign-On Microsoft 365 (Entra ID / OIDC + PKCE).

Menggunakan OAuth 2.0 Authorization Code Flow + PKCE (S256) + state + OIDC
nonce dengan scope minimal (`openid profile email` tanpa Microsoft Graph
`User.Read`). Identitas dibaca dari `id_token` yang diterima langsung melalui
koneksi TLS server-to-server ke token endpoint Microsoft Entra ID dan
divalidasi penuh (iss, aud, tid, exp, nonce).
"""

import base64
import hashlib
import json
import logging
import re
import secrets
import time
from urllib.parse import urlencode

import requests
from django.conf import settings
from django.db import transaction
from django.urls import reverse
from django.utils.crypto import constant_time_compare

from .models import User

logger = logging.getLogger(__name__)

MICROSOFT_SCOPES = "openid profile email"
HTTP_TIMEOUT = 15


class SSOError(Exception):
    """Error terkurasi yang aman ditampilkan sebagai pesan ke pengguna."""


def is_microsoft_sso_configured():
    """True jika SSO diaktifkan dan 3 credential utama Entra ID sudah terisi."""
    return bool(
        settings.SSO.get("ENABLED", False)
        and getattr(settings, "SSO_TENANT_ID", "").strip()
        and getattr(settings, "SSO_CLIENT_ID", "").strip()
        and getattr(settings, "SSO_CLIENT_SECRET", "").strip()
    )


def build_redirect_uri(request):
    """Tentukan Redirect URI yang dikirim ke Microsoft Entra ID.

    Prioritas:
    1. SSO_REDIRECT_URI eksplisit di .env (paling aman di balik reverse proxy).
    2. SITE_BASE_URL + path callback (agar tetap https:// saat proxy terminasi SSL).
    3. Fallback ke request.build_absolute_uri untuk lingkungan lokal.
    """
    explicit = getattr(settings, "SSO_REDIRECT_URI", "").strip()
    if explicit:
        return explicit

    callback_path = reverse("accounts:sso_callback")
    site_base = getattr(settings, "SITE_BASE_URL", "").strip().rstrip("/")
    if site_base:
        return f"{site_base}{callback_path}"

    return request.build_absolute_uri(callback_path)


def generate_pkce_pair():
    """Buat pasangan (code_verifier, code_challenge) sesuai RFC 7636 (S256)."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def build_authorize_url(request, state, code_challenge, nonce):
    """Susun URL otorisasi Microsoft Entra ID v2.0 (pure OIDC)."""
    tenant_id = settings.SSO_TENANT_ID.strip()
    params = {
        "client_id": settings.SSO_CLIENT_ID.strip(),
        "response_type": "code",
        "redirect_uri": build_redirect_uri(request),
        "response_mode": "query",
        "scope": MICROSOFT_SCOPES,
        "state": state,
        "nonce": nonce,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "prompt": "select_account",
    }
    return f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/authorize?{urlencode(params)}"


def _decode_jwt_payload(jwt_token):
    """Decode bagian payload JWT (base64url) dari response token endpoint TLS."""
    parts = (jwt_token or "").split(".")
    if len(parts) != 3:
        raise SSOError("Invalid identity token format returned by Microsoft.")
    payload_b64 = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        return json.loads(base64.urlsafe_b64decode(payload_b64).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise SSOError("Unable to decode identity token from Microsoft.")


def exchange_code_for_profile(request, code, code_verifier, expected_nonce):
    """Tukar authorization code + PKCE verifier ke token endpoint, lalu validasi id_token."""
    tenant_id = settings.SSO_TENANT_ID.strip()
    client_id = settings.SSO_CLIENT_ID.strip()
    token_url = f"https://login.microsoftonline.com/{tenant_id}/oauth2/v2.0/token"
    payload = {
        "client_id": client_id,
        "client_secret": settings.SSO_CLIENT_SECRET.strip(),
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": build_redirect_uri(request),
        "code_verifier": code_verifier,
        "scope": MICROSOFT_SCOPES,
    }
    try:
        response = requests.post(token_url, data=payload, timeout=HTTP_TIMEOUT)
    except requests.RequestException as exc:
        logger.warning("Microsoft token request failed: %s", exc.__class__.__name__)
        raise SSOError("Unable to reach Microsoft authentication server. Please try again.")

    try:
        body = response.json()
    except ValueError:
        body = {}

    if response.status_code != 200 or not body.get("id_token"):
        err_code = body.get("error", f"HTTP {response.status_code}")
        err_desc = body.get("error_description", "")
        logger.warning("Microsoft token exchange rejected (%s): %s", err_code, err_desc[:200])
        raise SSOError("Microsoft sign-in verification failed. Please try again or contact the administrator.")

    claims = _decode_jwt_payload(body["id_token"])

    # Validasi klaim wajib OIDC (Core Section 3.1.3.7 untuk direct TLS token endpoint)
    expected_issuer = f"https://login.microsoftonline.com/{tenant_id}/v2.0"
    if claims.get("iss") != expected_issuer:
        logger.warning("OIDC issuer mismatch: %s", claims.get("iss"))
        raise SSOError("Microsoft identity issuer verification failed.")

    aud = claims.get("aud")
    aud_ok = aud == client_id or (isinstance(aud, list) and client_id in aud)
    if not aud_ok:
        logger.warning("OIDC audience mismatch")
        raise SSOError("Microsoft identity audience verification failed.")

    if claims.get("tid") and claims.get("tid") != tenant_id:
        logger.warning("OIDC tenant mismatch")
        raise SSOError("Microsoft tenant verification failed.")

    exp = claims.get("exp")
    if not isinstance(exp, (int, float)) or exp <= time.time() - 60:
        raise SSOError("Microsoft identity token has expired. Please try again.")

    returned_nonce = str(claims.get("nonce") or "")
    if not expected_nonce or not constant_time_compare(returned_nonce, expected_nonce):
        raise SSOError("Microsoft sign-in nonce mismatch. Please try again.")

    email = (
        claims.get("email")
        or claims.get("preferred_username")
        or claims.get("upn")
        or ""
    ).strip().lower()
    first_name = (claims.get("given_name") or "").strip()[:150]
    last_name = (claims.get("family_name") or "").strip()[:150]
    display_name = (claims.get("name") or "").strip()

    if not first_name and display_name:
        parts = display_name.split(None, 1)
        first_name = parts[0][:150]
        if len(parts) > 1 and not last_name:
            last_name = parts[1][:150]

    return {
        "email": email,
        "first_name": first_name,
        "last_name": last_name,
    }


def _generate_unique_username(email):
    """Buat username unik dari bagian depan email (maks 150 karakter)."""
    local_part = email.split("@", 1)[0].lower()
    base = re.sub(r"[^a-z0-9._-]+", ".", local_part).strip(".") or "user"
    base = base[:140]
    candidate = base
    suffix = 2
    while User.objects.filter(username__iexact=candidate).exists():
        candidate = f"{base}-{suffix}"
        suffix += 1
    return candidate


@transaction.atomic
def get_or_create_sso_user(profile_data):
    """Cocokkan email Microsoft ke user lokal, atau buat akun Agent baru jika diizinkan."""
    email = profile_data.get("email", "").strip().lower()
    if not email or "@" not in email:
        raise SSOError("Your Microsoft account does not have a valid email address.")

    tenant_domain = (settings.SSO.get("TENANT_DOMAIN") or "").strip().lower()
    if tenant_domain and not email.endswith(f"@{tenant_domain}"):
        raise SSOError(f"Only @{tenant_domain} Microsoft accounts are permitted to sign in.")

    user = User.objects.filter(email__iexact=email).first()
    if user is not None:
        if not user.is_active:
            raise SSOError("Your account has been deactivated. Please contact the administrator.")

        updated_fields = []
        for field in ("first_name", "last_name"):
            val = profile_data.get(field, "")
            if val and not getattr(user, field):
                setattr(user, field, val)
                updated_fields.append(field)
        if updated_fields:
            user.save(update_fields=updated_fields)
        return user, False

    if not settings.SSO.get("AUTO_CREATE_USER", True):
        raise SSOError(
            "Your Microsoft account is not registered in Ticketing NMS yet. "
            "Please contact the administrator."
        )

    user = User(
        username=_generate_unique_username(email),
        email=email,
        first_name=profile_data.get("first_name", ""),
        last_name=profile_data.get("last_name", ""),
        is_active=True,
        is_staff=False,
        is_superuser=False,
    )
    user.set_unusable_password()
    user.save()
    return user, True
