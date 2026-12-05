"""Google va Apple orqali kirish: ilova bergan ID tokenni tekshirish.

Ikkala provayder ham RS256 bilan imzolangan JWT beradi; ochiq kalitlar ularning JWKS
manzilidan olinadi (PyJWKClient keshlaydi). `aud` — bizning client ID'larimizdan biri.
"""
import jwt
from django.conf import settings

GOOGLE_JWKS = "https://www.googleapis.com/oauth2/v3/certs"
GOOGLE_ISSUERS = ("https://accounts.google.com", "accounts.google.com")
APPLE_JWKS = "https://appleid.apple.com/auth/keys"
APPLE_ISSUER = "https://appleid.apple.com"

_clients = {}


class SocialAuthError(Exception):
    pass


def _jwks(url):
    if url not in _clients:
        _clients[url] = jwt.PyJWKClient(url, cache_keys=True, lifespan=3600)
    return _clients[url]


def _decode(token, jwks_url, audiences, issuers):
    if not audiences:
        raise SocialAuthError("Bu kirish usuli serverda sozlanmagan")
    try:
        key = _jwks(jwks_url).get_signing_key_from_jwt(token)
        claims = jwt.decode(
            token,
            key.key,
            algorithms=["RS256"],
            audience=list(audiences),
            options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            leeway=60,
        )
    except jwt.PyJWKClientError as exc:
        raise SocialAuthError(f"Kalitlarni olib bo'lmadi: {exc}") from exc
    except jwt.InvalidTokenError as exc:
        raise SocialAuthError(f"Token yaroqsiz: {exc}") from exc
    if claims.get("iss") not in issuers:
        raise SocialAuthError("Token boshqa manbadan")
    return claims


def _verified(value):
    return value is True or value == "true"


def verify(provider, token):
    """{"sub", "email", "email_verified", "first_name", "last_name"} qaytaradi."""
    if not isinstance(token, str) or token.count(".") != 2:
        raise SocialAuthError("id_token yuboring")
    if provider == "google":
        c = _decode(token, GOOGLE_JWKS, settings.GOOGLE_CLIENT_IDS, GOOGLE_ISSUERS)
        return {
            "sub": c["sub"],
            "email": (c.get("email") or "").lower(),
            "email_verified": _verified(c.get("email_verified")),
            "first_name": c.get("given_name", ""),
            "last_name": c.get("family_name", ""),
            "picture": c.get("picture", ""),
        }
    if provider == "apple":
        c = _decode(token, APPLE_JWKS, settings.APPLE_CLIENT_IDS, (APPLE_ISSUER,))
        # Apple ismni tokenda bermaydi — ilova birinchi kirishda alohida yuboradi.
        return {
            "sub": c["sub"],
            "email": (c.get("email") or "").lower(),
            "email_verified": _verified(c.get("email_verified")),
            "first_name": "",
            "last_name": "",
            "picture": "",
        }
    raise SocialAuthError("provider google yoki apple bo'lishi kerak")
