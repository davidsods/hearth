"""Credential handling for page-watch text and URLs."""

from __future__ import annotations

import re
from urllib.parse import SplitResult, parse_qsl, unquote, urlsplit

from hearth_nb.secret_redaction import redact_secrets

PAGE_URL = re.compile(r"https?://[^\s<>\"']+", re.I)
_PATH_CREDENTIAL_ASSIGNMENT = re.compile(
    r"(?i)(?:^|/)(?:token|api[_-]?key|key|secret|password|passwd|pwd|auth|sig|signature)=([^/?#]+)"
)
_CREDENTIAL_PARAMS = frozenset(
    "token key apikey apitoken secret secretkey password passwd pwd passphrase auth authorization "
    "accesskey accesstoken refreshtoken idtoken authtoken bearer credential credentials "
    "clientsecret apisecret privatekey sig signature session sessionid sessionkey sessiontoken "
    "sid code authcode authorizationcode awsaccesskeyid "
    "oauthtoken oauthverifier jwt xapikey xauthtoken xcsrftoken csrftoken "
    "xamzcredential xamzsecuritytoken xamzsignature "
    "xgoogcredential xgoogsignature".split()
)


def url_has_credentials(parts: SplitResult) -> bool:
    if parts.username is not None:
        return True
    path = unquote(parts.path)
    if _PATH_CREDENTIAL_ASSIGNMENT.search(path):
        return True
    if redact_secrets(path) != path:
        return True
    # Some servers also accept semicolons as query separators.
    for key, value in parse_qsl(parts.query.replace(";", "&"), keep_blank_values=True):
        name = key.partition("[")[0].strip().casefold().replace("_", "").replace("-", "")
        if name in _CREDENTIAL_PARAMS or redact_secrets(value) != value:
            return True
    return False


def watch_url_label(url: str, *, omit_query: bool = False) -> str:
    """A link safe to show even if it came from a legacy watch row."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return "(invalid page link)"
    netloc = parts.netloc.rsplit("@", 1)[-1]
    query = "" if omit_query or url_has_credentials(parts) else parts.query
    path = unquote(parts.path)
    return parts._replace(
        netloc=netloc, path=parts.path if redact_secrets(path) == path else "", query=query, fragment=""
    ).geturl()


def redact_watch_text(text: str, *, omit_query: bool = False) -> str:
    return redact_secrets(PAGE_URL.sub(lambda match: watch_url_label(match[0], omit_query=omit_query), text))
