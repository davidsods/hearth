"""Recognize browser steps that need the user and render a grounded handoff."""

import re
import unicodedata
from html import unescape
from html.parser import HTMLParser
from urllib.parse import unquote, urlsplit

from hearth_nb.browser.content import safe_browser_url

SIGN_IN = "Sign in on the website."
SIGN_IN_FRAME = "Complete sign-in yourself in your browser window."
PASSWORD = "Enter your password on the website."
OTP = "Complete the two-factor or verification-code step on the website."
CAPTCHA = "Complete the CAPTCHA on the website."
UNCLEAR_STEP = "Complete the unclear step in the browser window."
SIGN_IN_STEPS = frozenset({SIGN_IN, SIGN_IN_FRAME, PASSWORD, OTP, CAPTCHA})
PAYMENT = "Review the payment details and complete checkout on the website."
BOOKING = "Review the booking details and confirm the booking on the website."
SUBMIT = "Review the form and submit it on the website."
ACTION_LINK = "Review and activate the link yourself on the website."
ACCOUNT_CHANGE = "Review and make the account change yourself on the website."
SECRET_REQUEST_HANDOFF = "Enter the required information yourself directly in the browser window. Keep it out of this chat."
# HEA-653: no page is open on an ordinary turn, and a request to pay needs a plain no.
ORDINARY_SECRET_REPLY = (
    "Please don't send me passwords, codes or payment details. Enter them yourself where they're needed. Keep it out of this chat."
)
CANNOT_PAY_REPLY = (
    "I can't pay or enter payment details for you, and I haven't paid for anything. "
    "Please do that yourself on the website. Keep it out of this chat."
)
_WANTS_PAYMENT = re.compile(r"\b(?:pay|buy|purchase|check ?out|place (?:an|the|my|this) order)\b", re.I)
_PAYMENT_REQUEST = re.compile(
    r"^(?:please\s+)?(?:(?:(?:can|could|would|will) you|i want you to)\s+)?(?:please\s+)?"
    r"(?:use (?:your |my |the |a )?browser (?:to|and)\s+)?"
    r"(?:(?:open|visit|go to|navigate to)\s+[^\n]+?(?:[,.]\s+(?:then\s+)?|\s+and\s+(?:then\s+)?))?"
    r"(?:pay(?=$|[.!?]|\s+(?:now|for|it|on|at|by|with|using|online|the|my|this|that)\b)|"
    r"check ?out(?=$|[.!?]|\s+(?:now|for me)\b)|"
    r"buy\b|purchase\b|(?:make|submit|complete) (?:the |this |my )?payment\b|"
    r"(?:complete|finish) (?:the |this |my )?(?:purchase|check ?out)\b|"
    r"place (?:an|the|my|this) order\b|(?:click|tap) [\"'“]?pay now\b)"
)
_PAYMENT_FOLLOW_UP = re.compile(r"(?:yes|ok(?:ay)?|go\s+ahead|do\s+it|proceed)[.!?]?")
CUT_OFF_REPLY = "My reply was cut off before I finished, so I haven't sent it. Please ask me again."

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
# A whole path segment or link label that is itself a step, not an article that mentions one.
_STEP_ADDRESS = (
    (rf"^ ?(?:(?:proceed|continue|go) to )?{_SIGN_IN} ?$", SIGN_IN),
    (r"^ ?(?:(?:proceed|continue|go) to )?(?:check ?out|pay|payment|pay now|(?:place|confirm) (?:your |the )?order|complete (?:purchase|checkout|order)) ?$", PAYMENT),
    (rf"^ ?(?:book now|confirm ?(?:your |the )?{_BOOKING_KIND}|{_BOOKING_KIND} confirm(?:ation)?) ?$", BOOKING),
    (r"^ ?(?:submit|finalize|final submission|review (?:and )?submit) ?$", SUBMIT),
)
_SEARCH_WORDS = re.compile(r"(?:q|query|search|s|k|keywords?|term)=", re.I)
_ACCOUNT_CHANGE = (
    r"\b(?:(?:sign|log) ?(?:out|off)|unsubscribe|delete|remove|revoke|deactivate|"
    r"(?:end|revoke|destroy|terminate) ?session|"
    r"(?:close|disable|update) ?(?:your |the )?(?:account|profile|settings|preferences)|"
    r"(?:cancel|confirm) ?(?:your |the )?(?:subscription|order|booking|reservation|appointment)|"
    r"(?:add|empty|clear) ?(?:to )?(?:cart|basket)|"
    r"(?:account|session|subscription|cart|profile|settings|preferences|orders?|bookings?) "
    r"(?:add|cancel|clear|close|confirm|disable|end|reset|update)|"
    r"(?:action|operation|cmd) (?:add|cancel|clear|close|confirm|disable|reset|update)|"
    r"(?:change|reset) ?password)\b"
)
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

_CODE_SIZE = r"(?:\d+|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve) digit"
_RECEIVED_CODE = r"you (?:just )?(?:received|got)"
_MESSAGE_SOURCE = r"(?:by|via|from|in|over|through) (?:a |an |the |your )?(?:text|sms|email)(?: message)?"
_CODE_DELIVERY = (
    rf"(?:that )?(?:(?:(?:we|i) (?:have )?(?:just )?|you were )?(?:sent|emailed|texted)"
    rf"(?: (?:to )?you)?(?: {_MESSAGE_SOURCE})?|"
    rf"{_RECEIVED_CODE} (?:{_MESSAGE_SOURCE}|(?:by|via|from|in) (?:a |the |your )?phone))"
)
_REPLY_SECRET = re.compile(
    r"\b(?:pass words?|passwords|credentials?|passphrases?|"
    rf"(?:recovery|backup|authentication|access|login|confirmation|{_CODE_SIZE}) codes?|"
    rf"(?:one time|verification|texted|sms) (?:codes?|numbers?)|codes? (?:that )?{_RECEIVED_CODE}|"
    rf"(?:{_CODE_SIZE} )?(?:codes?|numbers?|digits) {_CODE_DELIVERY}|"
    rf"{_CODE_SIZE} numbers? (?:(?:shown|displayed|listed|provided) )?{_MESSAGE_SOURCE}|"
    r"code (?:from|on|in) (?:your |the )?(?:authenticator(?: app)?|phone|text(?: message)?|sms(?: message)?|message)|"
    r"(?:log in|login|sign in|signing in) (?:details|info(?:rmation)?|credentials?)|"
    r"(?:credit |debit )?card (?:numbers?|details|info(?:rmation)?|expiry|expiration|security code)|"
    r"(?:credit|debit) cards?|digits (?:of|on|from) (?:your |the )?card|cvv2?|cvc2?|payment details|"
    r"bank (?:details|account numbers?|logins?)|routing numbers?|social security numbers?|ssn|"
    r"secrets?|(?:api|private|access) keys?|(?:access|auth|bearer|session|refresh) tokens?|"
    rf"(?:seed|recovery|mnemonic) phrases?)\b|{_PASSWORD}|{_OTP_PROMPT}"
)
_TRANSFER = (
    r"\b(?:send|reply|respond|message|dm|text|email|share|post|forward|paste|copy|drop|"
    r"disclose|reveal|upload|tell|give|show|read out|hand over|let (?:me|us|hearth) (?:know|have|see))\b"
)
_ENTRY = r"\b(?:enter|type|provide|supply|input|fill in|submit|put|write|key in)\b"
_CONFIRM = r"\b(?:confirm(?:ing)?|verif(?:y|ying)(?! your identity\b))\b"
_MIND_REQUEST = r"(?:can|could|would|will) you (?:please )?mind "
_LOCAL_ACTION = rf"(?:{_ENTRY}|{_CONFIRM}|paste|{_MIND_REQUEST}(?:entering|typing|providing|pasting))\b"
_REQUEST_LEAD = (
    r"(?:(?:manual step|please|kindly) )?"
    r"(?:(?:can|could|would|will) you (?:please )?(?:mind )?|"
    r"you (?:can|should|must|(?:will |ll )?need to|have to) )?"
)
_ASK = re.compile(
    rf"{_TRANSFER}|{_ENTRY}|^{_REQUEST_LEAD}(?:{_LOCAL_ACTION}|"
    rf"{_MIND_REQUEST}(?:sharing|sending|giving|replying|letting)\b)|"
    r"\b(?:i (?:need|require|must have)|i can use|"
    r"(?:i|we) (?:will|ll) need|(?:can|may|could) i (?:have|get)|what (?:is|s|was)|"
    r"(?:awaiting|waiting for) your|(?:goes|belongs) here|(?:is|are) (?:needed|required) here|"
    r"(?:can t|cannot) continue without)\b"
)
_BROWSER_PLACE = (
    r"(?:browser(?: window| tab)?|(?:sign in |log in |login |payment |checkout |verification )"
    r"(?:page|form|field|screen)|web ?site|site)\b"
)
_BROWSER_LOCATION = r"(?:the |your |this )?" + _BROWSER_PLACE
_CHAT_CHANNEL = r"(?:chat(?: box| window| field)?|chatbox|conversation|telegram|messages?|reply|thread)\b"
_CHAT_LOCATION = (
    rf"\b(?:in|into|via|over|on|through|at) (?:this |the |our |your |its )?"
    rf"(?:{_BROWSER_PLACE}(?: s)? )?(?:customer (?:support|service) |support |live )?{_CHAT_CHANNEL}"
)
_CHAT_PLACE = rf"(?:{_CHAT_LOCATION}|\bhere\b(?! (?:are|is|s)\b))"
_CHAT_OPTION = rf"\bor use (?:this |the |our |your )?{_CHAT_CHANNEL}"
_CHAT_DESTINATION = re.compile(
    rf"{_CHAT_PLACE}|{_CHAT_OPTION}|\b(?:(?:to|with|for) (?:me|us|hearth)|(?:give|tell|show|send|message|text|"
    r"email|dm|forward|read) (?:me|us|hearth)|(?:reply|respond) (?:below|above)|(?:below|above) this message)\b"
)
# Asks the user to hand the secret to Hearth, unlike "enter your password in Settings".
_ASKS_FOR_IT = re.compile(
    r"\b(?:(?:reply|respond) (?:back )?with|(?:send|share|dm) (?:over )?(?:your|the)|"
    r"(?:i|we) (?:(?:will|ll) )?(?:need|require|must have) your|i can use|(?:can|may|could) i (?:have|get)|what (?:is|s) your|"
    r"(?:awaiting|waiting for) your|(?:can t|cannot) continue without|let (?:me|us) know|so (?:that )?(?:i|we) can|"
    r"mind (?:sharing|sending|giving|providing|confirming|telling))\b|"
    r"^(?:please |(?:can|could|would|will) you (?:please )?)(?:provide|confirm|share|send|give|tell)\b"
)
_CHAT_FRAGMENT = re.compile(rf"(?:(?:or|specifically) )?{_CHAT_PLACE}|{_CHAT_OPTION}")
_CHAT_OFFER = re.compile(rf"^{_REQUEST_LEAD}do (?:this|it|that) {_CHAT_PLACE}")
_BROWSER_DESTINATION = re.compile(r"\b(?:in|into|on|through|via|at) " + _BROWSER_LOCATION)
_NAVIGATE = rf"{_REQUEST_LEAD}(?:open|visit|go to|navigate to|switch to|i opened) "
_OPEN_BROWSER = re.compile(
    rf"{_NAVIGATE}{_BROWSER_LOCATION}(?: in (?:the |your |this )?browser(?: window| tab)?)?|"
    rf"{_BROWSER_LOCATION} (?:is (?:now )?open|has loaded)"
)
# Asks only how the user's own step went; matched against the whole clause.
_STATUS_REPORT = re.compile(
    r"(?:please )?(?:tell me|let me know) (?:(?:if|whether) (?:it|that|this) (?:works|worked|succeeded|went through)|"
    r"(?:when|once) (?:you (?:are|re|have) )?(?:done|finished|signed in|logged in))"
)
_OTHER_NAVIGATION = re.compile(_NAVIGATE)
_NO_SHARE = re.compile(
    rf"\b(?:please )?(?:do not|don t|never|should not|shouldn t|must not|mustn t|cannot|can t|"
    rf"will not|won t|no need to|avoid|instead of) (?:ever )?(?:{_TRANSFER}|{_ENTRY}|{_CONFIRM})"
)
_REPLY_CLAUSE = re.compile(
    r"(?<=[.!?;,])\s+|\s+[—–]\s+|\n[ \t]*(?=manual step:)|\b(?:but|however|otherwise|and then|then)\b|"
    rf"\band\s+(?={_NAVIGATE}|{_REQUEST_LEAD}(?:{_TRANSFER}|{_LOCAL_ACTION}|{_MIND_REQUEST}|wait\b))",
    re.I,
)
_REFERENT = re.compile(r"\b(?:it|them|that|those|the (?:value|number|code|details))\b")
_BARE_ASK = re.compile(r"^(?:(?:manual step|please|kindly|your|the) )+| (?:please|kindly)$")
_VALUE_PREFIX = r"(?:(?:your|the|a|an) )?(?:(?:current|new|existing|full|required|temporary) )?"
_LOCAL_ENTRY = re.compile(
    rf"^{_REQUEST_LEAD}{_LOCAL_ACTION} (?:directly |manually )?"
    rf"(?:(?:your |the )?(?:user ?name|email(?: address)?) and )?"
    rf"(?:{_VALUE_PREFIX}(?:{_REPLY_SECRET.pattern})|{_REFERENT.pattern})"
    rf"(?: and {_VALUE_PREFIX}(?:{_REPLY_SECRET.pattern}))?"
    r"(?: (?:directly|manually|yourself))*(?: |$)"
)
_THERE = re.compile(r"there\b")


def _guard_text(reply: str) -> str:
    # Keep punctuation for clause boundaries while normalizing obfuscated labels and Markdown.
    text = unicodedata.normalize("NFKC", unescape(unquote(reply))).casefold()
    text = "".join(character for character in text if unicodedata.category(character) != "Cf")
    return re.sub(r"(?m)^\s*\d+[.)]\s+", " ", text)


def may_be_soliciting(partial: str) -> bool:
    """True when a cut-off reply already asks for something or names a secret."""
    words = re.sub(r"[^\w]+|_", " ", re.sub(r"[*`~]", "", _guard_text(partial))).strip()
    return bool(_ASK.search(words) or _REPLY_SECRET.search(words))


def wants_payment(request: str) -> bool:
    return bool(_WANTS_PAYMENT.search(request))


def explicit_payment_request(request: str) -> bool:
    return bool(_PAYMENT_REQUEST.match(_guard_text(request).strip()))


def payment_confirmation(request: str) -> bool:
    return bool(_PAYMENT_FOLLOW_UP.fullmatch(_guard_text(request).strip()))


def secret_request_step(reply: str, *, browser_turn: bool = True) -> str:
    """Return the fixed handoff for a sensitive request without a clear local destination.

    Outside a browser turn, only a request to give the secret to Hearth counts (HEA-653).
    """
    text = _guard_text(reply)
    sensitive_context = False
    browser_intro = False
    browser_opened = False
    browser_secret_entry = False
    browser_entry_continues = False
    chat_intro = False
    for clause in _REPLY_CLAUSE.split(text):
        words = re.sub(r"[^\w]+|_", " ", re.sub(r"[*`~]", "", clause)).strip()
        if not words or _STATUS_REPORT.fullmatch(words):
            continue
        request = _NO_SHARE.split(words, maxsplit=1)[0].rstrip()
        # A chat fragment can extend a comma-separated entry. A separate
        # offer must refer back to the requested action to override it.
        chat_offer = _CHAT_OFFER.match(request)
        if (browser_entry_continues and _CHAT_FRAGMENT.match(request)) or (browser_secret_entry and chat_offer):
            return SECRET_REQUEST_HANDOFF if browser_turn else ORDINARY_SECRET_REPLY
        browser_entry_continues = False
        introduced_chat = chat_intro
        chat_intro = bool(chat_offer or (clause.endswith(",") and _CHAT_FRAGMENT.fullmatch(request)))
        introduced_browser = browser_intro
        browser_intro = clause.endswith(",") and bool(_BROWSER_DESTINATION.fullmatch(words))
        # Keep the browser antecedent across intervening steps such as waiting
        # for the page to load, unless a new location takes its place.
        if _OPEN_BROWSER.fullmatch(words) or browser_intro:
            browser_opened = True
        elif _OTHER_NAVIGATION.match(request):
            browser_opened = False
        sensitive = _REPLY_SECRET.search(words)
        if not sensitive and not (sensitive_context and _REFERENT.search(words)):
            continue
        sensitive_context = True
        bare = _BARE_ASK.sub("", request)
        asks = _ASK.search(request) or (
            (bare != request or clause.rstrip().endswith("?")) and _REPLY_SECRET.fullmatch(bare)
        )
        if not asks:
            continue
        if not browser_turn:
            if introduced_chat or _CHAT_DESTINATION.search(request) or _ASKS_FOR_IT.search(request) or (
                _REPLY_SECRET.fullmatch(bare) and clause.rstrip().endswith("?")
            ):
                return ORDINARY_SECRET_REPLY
            # A later "or here" or "you can do this in this chat" turns it into a request.
            browser_secret_entry, browser_entry_continues = True, clause.endswith(",")
            continue
        # A website in a purpose clause cannot supply the destination for the entry.
        entry = _LOCAL_ENTRY.match(request)
        destination = request[entry.end():] if entry else ""
        browser_entry = entry and (
            (introduced_browser and not destination)
            or _BROWSER_DESTINATION.match(destination)
            or (browser_opened and _THERE.match(destination))
        )
        if introduced_chat or _CHAT_DESTINATION.search(request) or not browser_entry:
            return SECRET_REQUEST_HANDOFF
        browser_secret_entry = True
        browser_entry_continues = clause.endswith(",")
    return ""


def control_barrier(text: str, patterns: tuple[tuple[str, str], ...] = _WALLS) -> str:
    words = re.sub(r"[^a-z0-9]+", " ", unescape(unquote(text)).casefold())
    return next((step for pattern, step in patterns if re.search(pattern, words)), "")


def is_sign_in_path(path: str) -> bool:
    """Recognize a sign-in term occupying a complete URL path segment."""
    return any(control_barrier(segment, _SIGN_IN_SEGMENT) for segment in path.split("/"))


def navigation_barrier(
    url: str, label: str = "", *, final: bool = True, signed_in_profile: bool = False, reading: bool = False,
) -> str:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return ""
    if signed_in_profile and control_barrier(f"{parsed.path} {parsed.query} {label}", ((_ACCOUNT_CHANGE, ACCOUNT_CHANGE),)):
        return ACCOUNT_CHANGE
    booking = control_barrier(f"{parsed.path} {parsed.query}", ((_BOOKING_QUERY, BOOKING),)) if parsed.query else ""
    if reading:
        # HEA-629: "/wiki/Password" is an article, "/login" is a step. The page is checked again once it opens.
        settings = "&".join(pair for pair in parsed.query.split("&") if not _SEARCH_WORDS.match(pair))
        parts = [*parsed.path.split("/"), label]
        return booking or next(filter(None, (control_barrier(part, _STEP_ADDRESS) for part in parts)), "") or (
            control_barrier(settings) or (SUBMIT if final and re.search(r"\b(?:submit|finalize)\b", unquote(settings), re.I) else ""))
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
        self._option: list[str] | None = None
        self._option_selected = False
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
                state = ""
                if tag == "input" and field_type in {"checkbox", "radio"}:
                    state = " checked" if "checked" in fields else " unchecked"
                elif tag == "select":
                    state = " selected:"
                self.targets.append(f"{tag} {field_type} {label[:80]} (use ID {target}){state}")
        elif tag == "option" and self.targets and self.targets[-1].endswith(" selected:"):
            self._option = [] if "selected" in fields else None
            self._option_selected = "selected" in fields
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
        if self._option is not None:
            self._option.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == self._label_tag:
            self._note_control(" ".join(self._label_text), submit=self._label_submit)
            self._label_tag, self._label_text = "", []
        if tag == "option" and self._option is not None:
            chosen = " ".join("".join(self._option).split())[:80]
            self.targets[-1] = self.targets[-1][: -len(" selected:")] + (f" selected: {chosen}" if chosen else "")
            self._option = None
        if tag == "select" and self.targets and self.targets[-1].endswith(" selected:"):
            self.targets[-1] = self.targets[-1][: -len(" selected:")]
        if tag == "form":
            self.barrier = self.barrier or (SIGN_IN if self._form == {"input", "sign in"} else "")
            self._form = None


def page_barrier(url: str, html: str, text: str = "") -> str:
    return navigation_barrier(url) or _content_barrier(html, text)


def _content_barrier(html: str, text: str) -> str:
    return PageControls(html).barrier or control_barrier(text, (
        (_SIGN_IN_PROMPT, SIGN_IN),
        (r"\b(?:verify (?:that )?you(?: are| re) human|complete the captcha)\b", CAPTCHA),
        (_OTP_PROMPT, OTP), (_PAYMENT_PROMPT, PAYMENT), (_BOOKING_PROMPT, BOOKING), (_FINAL_PROMPT, SUBMIT),
        (r"\b(?:enter|type|provide) (?:your |the )?" + _PASSWORD, PASSWORD),
    ))


_BOT_CHECK = re.compile(
    r"\b(?:(?:verify(?:ing)?|confirm|prove|make sure|check) (?:that )?you(?: are|['\u2019]re) (?:(?:a )?human|not a (?:ro)?bot)|just a moment|checking your browser|"
    r"are you a robot|i['\u2019]?m not a robot|complete the captcha|unusual traffic)\b", re.I,
)
_BOT_CHECK_MAX_CHARS = 600  # A longer page is content that mentions a check.


def is_bot_check(text: str, html: str = "") -> bool:
    """A page that only asks for a human check. Pass html only for an error page: ordinary pages embed CAPTCHAs."""
    if html and PageControls(html).barrier == CAPTCHA:
        return True
    return len(text) <= _BOT_CHECK_MAX_CHARS and bool(_BOT_CHECK.search(text))


# HEA-628: a request to do any of these still gets the hand-off.
WALL_REQUEST = re.compile(
    r"\b(?:(?:sign|log)(?:ging|ing)? ?(?:(?:me|us) )?(?:in|on|up)|authenticate|check(?:ing)? ?out|pay|purchase|"
    r"complete|finish|finali[sz]e|confirm|verify|apply|subscribe|download|upload|solve)\b", re.I,
)
_WALL_PAGE_MAX_CHARS = 600  # A longer page has content of its own besides the wall.


def reading_barrier(url: str, html: str, text: str, *, reading: bool) -> tuple[str, str]:
    """HEA-628: (the step that stops the turn, a note for a page that can still be read).

    Clicks, fills and submits check page_barrier again themselves, so a page read this way stays read-only.
    """
    if not reading:
        return page_barrier(url, html, text), ""
    if step := navigation_barrier(url, reading=True):
        return step, ""
    step = _content_barrier(html, text)
    if not step or len(" ".join((text or "").split())) <= _WALL_PAGE_MAX_CHARS:
        return step, ""
    more = " and that signing in might" if step in {SIGN_IN, PASSWORD} else ""
    return "", (
        f"This page also has a step only the user can do: {step} Answer from the text above. "
        f"If the answer isn't there, say the page doesn't show it{more}. Never ask for passwords, codes or card details."
    )


def handoff_url(url: str, *, origin_only: bool = False) -> str:
    page = safe_browser_url(url)
    # A fill value can appear in a path, including before a query delimiter.
    return "/".join(page.split("/", 3)[:3]) if origin_only else page


def manual_handoff(
    url: str, step: str, progress: str = "", prepared: str = "", *,
    origin_only: bool = False, signed_in_profile: bool = False,
) -> str:
    page = handoff_url(url, origin_only=origin_only)
    if signed_in_profile and step in SIGN_IN_STEPS:
        page = handoff_url(url, origin_only=True)
        instructions = (
            f"I stopped at {page}. Open the Hearth sign-in window on your Mac "
            "with `python -m hearth_nb.browser.sign_in` in the Hearth environment. "
            "Sign in there, quit Chromium with Command-Q, then ask me again. "
            "Keep passwords and verification codes out of this chat."
        )
        return "\n\n".join(part for part in (instructions, progress) if part)
    intro = f"I stopped at {page}. The temporary browser session closes at the end of this turn."
    edits = f"Re-enter these prepared edits on the website:\n{prepared}" if prepared else ""
    return "\n\n".join(part for part in (intro, progress, edits, f"Manual step: {step}") if part)
