"""Recognize browser steps that need the user and render a grounded handoff."""

import re
from html import unescape
from html.parser import HTMLParser
from urllib.parse import unquote, urlsplit

from hearth_nb.browser.content import safe_browser_url

SIGN_IN = "Sign in on the website."
SIGN_IN_FRAME = "Complete sign-in yourself in your browser window."
PASSWORD = "Enter your password on the website."
OTP = "Complete the two-factor or verification-code step on the website."
CAPTCHA = "Complete the CAPTCHA on the website."
PAYMENT = "Review the payment details and complete checkout on the website."
BOOKING = "Review the booking details and confirm the booking on the website."
SUBMIT = "Review the form and submit it on the website."
ACTION_LINK = "Review and activate the link yourself on the website."

_OTP_PROMPT = (r"\b(?:otp|2fa|totp|mfa|one time (?:code|password)|verification ?code|two factor|passcode|security code|"
               r"code (?:that )?(?:(?:we|i) (?:have )?|you were )?(?:sent|emailed|texted)|pin(?: code| number)?|verify your identity)\b")
_PASSWORD = r"\b(?:password|passwd|pwd)\b"
_PAYMENT_PROMPT = (r"\b(?:card (?:number|details|expiry|expiration)|cvv|cvc|billing details|payment details|"
                   r"payment required|pay now|(?:place|confirm) (?:your |the )?order|complete (?:purchase|checkout|order))\b")
_BOOKING_KIND = r"(?:booking|reservation|appointment)"
_BOOKING_PROMPT = (rf"\b(?:confirm ?(?:(?:your|the) )?{_BOOKING_KIND}|{_BOOKING_KIND} ?(?:(?:action|step) )?confirm(?:ation)?|"
                   rf"confirmation (?:of|for) (?:your |the )?{_BOOKING_KIND})\b")
_BOOKING_QUERY = _BOOKING_PROMPT + r"|^(?=.*\b(?:booking|reservation)\b)(?=.*\bconfirm\b)"
_FINAL_PROMPT = r"\b(?:review (?:and )?submit|final submission)\b"
_SIGN_IN = r"\b(?:login|log in|signin|sign in|oauth2?|authenticate)\b"
_SIGN_IN_SEGMENT = ((rf"^{_SIGN_IN}$", SIGN_IN),)
_SIGN_IN_PROMPT = r"\b(?:sign ?in|log ?in|authentication) (?:is required|required|to continue)\b"
_WALLS = (
    (r"captcha|turnstile", CAPTCHA),
    (_OTP_PROMPT, OTP),
    (_PASSWORD, PASSWORD),
    (_PAYMENT_PROMPT + r"|\b(?:check ?out|payment|pay|(?:credit|debit) card|cc (?:number|name|exp|csc))\b", PAYMENT),
    (_BOOKING_PROMPT + r"|\bbook now\b", BOOKING),
    (_SIGN_IN, SIGN_IN),
    (_FINAL_PROMPT, SUBMIT),
)
_PAGE_WALLS = tuple((pattern, step) for pattern, step in _WALLS if step != SIGN_IN) + ((_SIGN_IN_PROMPT, SIGN_IN),)


def control_barrier(text: str, patterns: tuple[tuple[str, str], ...] = _WALLS) -> str:
    words = re.sub(r"[^a-z0-9]+", " ", unescape(unquote(text)).casefold())
    return next((step for pattern, step in patterns if re.search(pattern, words)), "")


def is_sign_in_path(path: str) -> bool:
    """Recognize a sign-in term occupying a complete URL path segment."""
    return any(control_barrier(segment, _SIGN_IN_SEGMENT) for segment in path.split("/"))


def navigation_barrier(url: str, label: str = "", *, final: bool = True) -> str:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return ""
    booking = control_barrier(f"{parsed.path} {parsed.query}", ((_BOOKING_QUERY, BOOKING),)) if parsed.query else ""
    return booking or control_barrier(f"{parsed.path} {label}") or control_barrier(parsed.query) or (
        SUBMIT if final and re.search(r"\b(?:submit|finalize)\b", f"{unquote(parsed.path)} {unquote(parsed.query)} {label}", re.I) else ""
    )


class PageControls(HTMLParser):
    def __init__(self, html: str) -> None:
        super().__init__()
        self.barrier = ""
        self.targets: list[str] = []
        self._form: set[str] | None = None
        self._label_tag, self._label_text, self._label_submit = "", [], False
        self.feed(html)

    def _note_control(self, text: str, *, submit: bool = False) -> None:
        self.barrier = self.barrier or control_barrier(text, _PAGE_WALLS)
        if self._form is not None and submit and control_barrier(text, ((_SIGN_IN, SIGN_IN),)):
            self._form.add("sign in")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        fields = dict(attrs)
        field_type = (fields.get("type") or "").lower()
        if field_type == "hidden" or "hidden" in fields:
            return
        submit = tag == "button" and field_type in {"", "submit"} or tag == "input" and field_type in {"submit", "image"}
        if not self._label_tag and tag in {"button", "title", "h1", "h2", "h3", "h4", "h5", "h6"}:
            self._label_tag, self._label_submit = tag, submit
        if tag in {"input", "textarea", "select", "button"}:
            identity = " ".join(fields.get(key) or "" for key in
                                ("type", "autocomplete", "name", "id", "placeholder", "aria-label"))
            self._note_control(identity, submit=submit)
            if tag in {"button", "input"}:
                self.barrier = self.barrier or control_barrier(fields.get("formaction") or "")
            if tag == "input" and field_type in {"button", "submit", "image"}:
                self._note_control(fields.get("value") or "", submit=submit)
            elif self._form is not None and tag == "input" and field_type != "reset":
                self._form.add("input")
            if "disabled" not in fields and re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,63}", target := fields.get("id") or ""):
                label = fields.get("aria-label") or fields.get("name") or target
                self.targets.append(f"{tag} {field_type} {label[:80]} (use ID {target})")
        elif tag == "form":
            self._form = set()
            self.barrier = self.barrier or control_barrier(fields.get("action") or "")
        elif tag in {"iframe", "div"}:
            marker = " ".join(fields.get(key) or "" for key in ("id", "class", "src", "title"))
            if any(name in marker.lower() for name in ("captcha", "turnstile")):
                self.barrier = self.barrier or CAPTCHA

    def handle_data(self, data: str) -> None:
        if self._label_tag:
            self._label_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == self._label_tag:
            self._note_control(" ".join(self._label_text), submit=self._label_submit)
            self._label_tag, self._label_text = "", []
        if tag == "form":
            self.barrier = self.barrier or (SIGN_IN if self._form == {"input", "sign in"} else "")
            self._form = None


def page_barrier(url: str, html: str, text: str = "") -> str:
    return navigation_barrier(url) or PageControls(html).barrier or control_barrier(text, (
        (_SIGN_IN_PROMPT, SIGN_IN),
        (r"\b(?:verify (?:that )?you(?: are| re) human|complete the captcha)\b", CAPTCHA),
        (_OTP_PROMPT, OTP), (_PAYMENT_PROMPT, PAYMENT), (_BOOKING_PROMPT, BOOKING), (_FINAL_PROMPT, SUBMIT),
        (r"\b(?:enter|type|provide) (?:your |the )?" + _PASSWORD, PASSWORD),
    ))


def handoff_url(url: str, *, origin_only: bool = False) -> str:
    page = safe_browser_url(url)
    # A fill value can appear in a path, including before a query delimiter.
    return "/".join(page.split("/", 3)[:3]) if origin_only else page


def manual_handoff(url: str, step: str, progress: str = "", prepared: str = "", *, origin_only: bool = False) -> str:
    page = handoff_url(url, origin_only=origin_only)
    intro = f"I stopped at {page}. The temporary browser session closes at the end of this turn."
    edits = f"Re-enter these prepared edits on the website:\n{prepared}" if prepared else ""
    return "\n\n".join(part for part in (intro, progress, edits, f"Manual step: {step}") if part)
