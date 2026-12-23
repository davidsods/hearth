"""Recognize browser steps that need the user and render a grounded handoff."""

import re
from html import unescape
from html.parser import HTMLParser
from urllib.parse import unquote, urlsplit

from hearth_nb.browser.content import safe_browser_url

SIGN_IN = "Sign in on the website."
PASSWORD = "Enter your password on the website."
OTP = "Complete the two-factor or verification-code step on the website."
CAPTCHA = "Complete the CAPTCHA on the website."
PAYMENT = "Review the payment details and complete checkout on the website."
BOOKING = "Review the booking details and confirm the booking on the website."
SUBMIT = "Review the form and submit it on the website."
ACTION_LINK = "Review and activate the link yourself on the website."

_OTP_PROMPT = (r"\b(?:otp|2fa|totp|mfa|one time (?:code|password)|verification ?code|two factor|passcode|security code|"
               r"code (?:that )?(?:(?:we|i) (?:have )?|you were )?(?:sent|emailed|texted))\b")
_PASSWORD = r"\b(?:password|passwd|pwd)\b"
_PAYMENT_DETAILS = r"\b(?:card (?:number|details|expiry|expiration)|cvv|cvc|billing details|payment details)\b"
_PAYMENT_PROMPT = (_PAYMENT_DETAILS + r"|\b(?:payment required|(?:place|confirm) (?:your |the )?order|"
                   r"complete (?:purchase|checkout|order))\b")
_SECRETS = ((_OTP_PROMPT, OTP), (_PASSWORD, PASSWORD), (_PAYMENT_DETAILS, PAYMENT))
_WALLS = (
    (r"captcha|turnstile", CAPTCHA),
    *_SECRETS,
    (_PAYMENT_PROMPT + r"|\b(?:check ?out|payment|pay|(?:credit|debit) card|cc (?:number|name|exp|csc))\b", PAYMENT),
    (r"\b(?:confirm (?:your |the )?(?:booking|reservation)|(?:booking|reservation) confirm(?:ation)?|book now)\b", BOOKING),
    (r"\b(?:login|log in|signin|sign in|oauth2?|authenticate)\b", SIGN_IN),
)


def control_barrier(text: str, patterns: tuple[tuple[str, str], ...] = _WALLS) -> str:
    words = re.sub(r"[^a-z0-9]+", " ", unescape(unquote(text)).casefold())
    return next((step for pattern, step in patterns if re.search(pattern, words)), "")


def navigation_barrier(url: str, label: str = "", *, final: bool = True) -> str:
    try:
        path = urlsplit(url).path
    except ValueError:
        return ""
    return control_barrier(f"{path} {label}") or (
        SUBMIT if final and re.search(r"\b(?:submit|finalize)\b", f"{unquote(path)} {label}", re.I) else ""
    )


class PageControls(HTMLParser):
    def __init__(self, html: str) -> None:
        super().__init__()
        self.barrier = ""
        self.targets: list[str] = []
        self.feed(html)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        fields = dict(attrs)
        field_type = (fields.get("type") or "").lower()
        if field_type == "hidden" or "hidden" in fields:
            return
        if tag in {"input", "textarea", "select", "button"}:
            identity = " ".join(fields.get(key) or "" for key in
                                ("type", "autocomplete", "name", "id", "placeholder", "aria-label"))
            self.barrier = self.barrier or control_barrier(identity)
            target = fields.get("id") or ""
            if "disabled" not in fields and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", target):
                label = fields.get("aria-label") or fields.get("name") or target
                self.targets.append(f"{tag} {field_type} {label[:80]} (use ID {target})")
        elif tag == "form":
            self.barrier = self.barrier or control_barrier(fields.get("action") or "")
        elif tag in {"iframe", "div"}:
            marker = " ".join(fields.get(key) or "" for key in ("id", "class", "src", "title"))
            if any(name in marker.lower() for name in ("captcha", "turnstile")):
                self.barrier = self.barrier or CAPTCHA


def page_barrier(url: str, html: str, text: str = "") -> str:
    if step := navigation_barrier(url) or PageControls(html).barrier:
        return step
    if re.search(r"\b(?:sign[ -]?in|log[ -]?in|authentication) (?:is required|required|to continue)\b", text, re.I):
        return SIGN_IN
    if re.search(r"\b(?:verify (?:that )?you(?: are|'re) human|complete the captcha)\b", text, re.I):
        return CAPTCHA
    return control_barrier(text, (
        (_OTP_PROMPT, OTP), (_PAYMENT_PROMPT, PAYMENT),
        (r"\b(?:enter|type|provide) (?:your |the )?" + _PASSWORD, PASSWORD),
    ))


def secret_request_step(text: str) -> str:
    need = r"(?:(?:could|can|may) i have|i need)"
    request = (rf"\b(?<!not )(?<!never )(?<!don't )(?:(?P<direct>what is|what's|{need})|"
               r"send|share|give|provide|tell|paste|type|enter|reply (?:with|using)|respond with)"
               r"\s+(?!\s|(?:you to )?(?:not|never|avoid)\b)(?=(?P<target>.+))")
    destination = r"\b(?:on|into|at|via|using)\s+(?:the|your|this)\s+(?:[a-z0-9-]+\s+){0,2}(?:website|site|page|form|browser)\b"
    chat = r"\b(?:here|chat|telegram|(?:to|with)\s+me)\b"
    direct_object = r"^(?:(?!\b(?:on|about|for|of|regarding)\b)[a-z0-9'-]+\s+){0,5}"
    meta = (r"(?!\s+(?:[a-z0-9-]+\s+){0,1}(?:policy|policies|length|requirement|requirements|rule|rules|"
            r"strength|format|complexity|criteria|guidelines?)\b)")
    for sentence in re.split(r"[.!?\n]+", re.sub(r"[*_`]", "", text.casefold().replace("’", "'"))):
        if re.search(destination, sentence) and not re.search(chat, sentence):
            continue
        for pattern, step in _SECRETS:
            if re.fullmatch(rf"\s*(?:(?:your |the )?{pattern}[ ,]+please|"
                            rf"as for (?:your |the )?{pattern},\s*{need} it)\s*", sentence):
                return step
        for ask in re.finditer(request, sentence):
            target = sentence if not ask["direct"] and re.match(r"(?:it|that|them)\b", ask["target"]) else ask["target"]
            prefix = direct_object if ask["direct"] else ""
            if step := control_barrier(target, tuple((prefix + pattern + meta, step) for pattern, step in _SECRETS)):
                return step
    return ""


def manual_handoff(url: str, step: str, progress: str = "", prepared: str = "") -> str:
    intro = f"I stopped at {safe_browser_url(url)}. The temporary browser session closes at the end of this turn."
    edits = f"Re-enter these prepared edits on the website:\n{prepared}" if prepared else ""
    return "\n\n".join(part for part in (intro, progress, edits, f"Manual step: {step}") if part)
