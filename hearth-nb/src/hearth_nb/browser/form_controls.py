"""Local, native form controls in the inert browser (HEA-426)."""

from __future__ import annotations

import re
from datetime import datetime

from hearth_nb.browser.content import sanitize_browser_text
from hearth_nb.browser.handoff import SUBMIT, control_barrier, navigation_barrier
from hearth_nb.flags import nb_browser_form_controls_enabled
from hearth_nb.secret_redaction import redact_secrets

_TIMEOUT = 1500
CONTINUE = "Continue to the next step on the website."
NEED_YEAR = "What full date should I use? Specify one date with its year for this field."
UNKNOWN_CONTROL = "Which control should I use? I could not identify a unique visible control."
UNKNOWN_OPTION = "Which option should I use? The requested option is unavailable or ambiguous."
UNVERIFIED = "I could not verify that the control kept the requested value."
NEED_VALUE = "Please specify the exact choice or checked state in your request."

_CONTROL_FACTS = """el => {
    const shown = node => !node.closest('[hidden],[aria-hidden="true"]') &&
        node.checkVisibility({checkOpacity: true, checkVisibilityCSS: true});
    const labels = [...(el.labels || [])];
    const button = el.tagName === 'BUTTON' || el.tagName === 'INPUT' &&
        ['button', 'submit', 'image', 'reset'].includes(el.type);
    const caption = button ? (el.tagName === 'INPUT' ? el.value : el.innerText) : '';
    const names = [el.getAttribute('aria-label'), caption, ...labels.filter(shown).map(label => label.innerText)];
    const identity = [el.id, el.name, el.type, el.autocomplete, el.placeholder,
        ...names, ...labels.map(label => label.textContent)].filter(Boolean).join(' ');
    const radioSiblings = el.type === 'radio' && el.name ? [...el.getRootNode().querySelectorAll('input[type="radio"]')]
        .filter(node => node !== el && node.name === el.name && node.form === el.form && shown(node) && !node.matches(':disabled'))
        .flatMap(node => [node.getAttribute('aria-label'), ...[...node.labels].filter(shown).map(label => label.innerText)])
        .filter(Boolean) : [];
    return {shown: shown(el), tag: el.localName, type: el.type, names: names.filter(Boolean),
        identity, button, radioSiblings, disabled: el.matches(':disabled'), form: el.form?.action || '',
        radioGroup: el.type === 'radio' && el.name ? `radio:${[...document.forms].indexOf(el.form)}:${el.name}` : '',
        destination: el.getAttribute('formaction') || '', popover: el.getAttribute('popovertarget'),
        show: !el.hasAttribute('command') && ['show', 'toggle'].includes(el.popoverTargetAction)};
}"""

_OPTIONS = """el => Array.from(el.options, option => ({
    index: option.index, label: option.label, selected: option.selected,
    available: !option.matches(':disabled') && !option.closest('[hidden],[aria-hidden="true"]') &&
        !['hidden', 'collapse'].includes(getComputedStyle(option).visibility) &&
        getComputedStyle(option).display !== 'none'
}))"""

_MONTH_DAY = (
    r"\b(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|"
    r"sep(?:tember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?) \d{1,2}\b"
)
_DATE = rf"(?:\d{{4}}-\d{{2}}-\d{{2}}\b|{_MONTH_DAY}(?:,? \d{{4}}\b)?)"
_DATE_QUALIFIER = (
    r"(?:onwards?|until|through|starting(?: (?:on|from))?|from|since|between|around|about|approximately|"
    r"at the (?:earliest|latest)|(?:(?:on )?or )?(?:after|before)|(?:(?:or|and) )?(?:later|earlier))"
)
_SUMMARY_ESCAPE = str.maketrans({char: f"\\{char}" for char in r"\`*_[\]<>!"})


def _words(text: str) -> str:
    return " ".join(text.casefold().split())


def _mentioned(text: str, phrase: str) -> bool:
    return bool(phrase and re.search(rf"(?<!\w){re.escape(phrase)}(?!\w)", text))


def _joined_choice(source: str, choice: str) -> bool:
    phrase = rf"(?<!\w){re.escape(choice)}(?!\w)"
    join = r"""[ "'“”‘’,()]*(?:\bor\b|/)[ "'“”‘’,()]*"""
    return bool(choice and re.search(rf"{join}{phrase}|{phrase}{join}", source))


def mentions_yearless_date(source: str) -> bool:
    return bool(re.search(rf"{_MONTH_DAY}(?!,? \d{{4}}\b)", _words(source)))


def _iso_date(value: str) -> str | None:
    for fmt in ("%Y-%m-%d", "%B %d %Y", "%b %d %Y"):
        try:
            return datetime.strptime(value.replace(",", ""), fmt).date().isoformat()
        except ValueError:
            continue
    return None


def requested_date(value: str, source: str, label: str) -> str | None:
    """Require one full date directly assigned to this field in the user's request."""
    field = re.escape(_words(label).removesuffix(" date"))
    # Keep qualifiers and ranges in the capture so neither can parse as a single date.
    dates = re.findall(rf"(?<![\w-]){field}(?: date)?(?: *[:=] *| (?:to |of |on |is )?)"
                       rf"((?:{_DATE_QUALIFIER} )?{_DATE}(?:[, /–-]+(?:or |and |to |through )?{_DATE})*"
                       rf"(?:[ ,:(–—-]+(?:{_DATE_QUALIFIER}|or)\b)?)(?![\w-])", _words(source))
    iso = _iso_date(_words(value))
    return iso if iso and {_iso_date(date) for date in dates} == {iso} else None


def _checked_value(value: str, label: str, source: str, *, radio: bool) -> bool | None:
    if value not in {"checked", "unchecked"}:
        return None
    negative = re.search(rf"(?<!\w)(?:no|without|uncheck|untick|disable) (?:the )?{re.escape(label)}(?!\w)", source)
    if negative:
        return False if value == "unchecked" and not radio else None
    return True if value == "checked" else None


def _summary_text(scope, text: str) -> str:
    clean = redact_secrets(sanitize_browser_text(scope.mask_reply(" ".join(text.split()))))
    return clean[:160].translate(_SUMMARY_ESCAPE)


async def perform_form_control(page, scope, kind: str, args: dict) -> str:
    """Return a fixed result or handoff and retain only sanitized, verified progress."""
    target, value = args["target"], args.get("value", "")
    label = target.removeprefix("label:")
    if target.startswith("#"):
        locator = page.locator(target)
    elif kind == "click":
        locator = page.get_by_role("button", name=label, exact=True)
    else:
        locator = page.get_by_label(label, exact=True)
    locator = locator.and_(page.locator(":visible"))
    if await locator.count() != 1:
        return scope.form_problem(target, UNKNOWN_CONTROL)
    facts = await locator.evaluate(_CONTROL_FACTS, timeout=_TIMEOUT)
    if step := control_barrier(facts["identity"]) or navigation_barrier(facts["form"], final=False) or navigation_barrier(facts["destination"]):
        return scope.stop(page.url, step, origin_only=True)
    names = [_words(name) for name in facts["names"] if _words(name)]
    if not facts["shown"] or (not target.startswith("#") and _words(label) not in names):
        return scope.form_problem(target, UNKNOWN_CONTROL)
    if kind == "click":
        if not names or any(name not in {"next", "continue"} for name in names) or facts["type"] in {"submit", "image"}:
            return scope.stop(page.url, SUBMIT)
        if not facts["button"] or facts["type"] != "button" or not facts["show"] or not facts["popover"]:
            return scope.stop(page.url, CONTINUE)
        if facts["disabled"] or scope.form_problems or not scope.permits_form_edit(page.url, advancing=True):
            return "TOOL_ERROR: Resolve the requested edits before advancing."
        # Only a unique, closed, native popover is an attestable, local next step.
        if not await locator.evaluate("""el => {
            const panel = el.popoverTargetElement;
            return panel?.hasAttribute('popover') && !panel.matches(':popover-open') &&
                panel.querySelector('input:not([type="hidden"]),select,textarea,button') !== null &&
                [...document.querySelectorAll('[id]')].filter(node => node.id === panel.id).length === 1;
        }""", timeout=_TIMEOUT) or not nb_browser_form_controls_enabled():
            return scope.stop(page.url, CONTINUE)
        await locator.click(timeout=_TIMEOUT)
        if not await locator.evaluate("el => el.popoverTargetElement?.matches(':popover-open')", timeout=_TIMEOUT):
            return scope.form_problem(target, "I could not verify that the next step opened.")
        scope.completed_actions.append("Advanced to the next form step")
        return "Advanced to the next form step. No form was submitted."

    field_type = facts["type"] if facts["tag"] == "input" else facts["tag"]
    field_label = label if not target.startswith("#") else next(iter(facts["names"]), target[1:])
    named = _words(field_label)
    exclusion = named if field_type == "checkbox" and value == "unchecked" else ""
    if not scope.permits_form_edit(page.url, exclusion=exclusion):
        return scope.form_problem(target, "The current request does not authorize an edit to this form.")
    if facts["disabled"] or not nb_browser_form_controls_enabled():
        return scope.form_problem(target, UNKNOWN_CONTROL)
    source = _words(scope.form_source)
    if not _mentioned(source, named.removesuffix(" date") if field_type == "date" else named):
        return scope.form_problem(target, "Which field should I set? Include its visible label in your request.")
    safe_label = _summary_text(scope, field_label)
    field = facts.get("radioGroup", "") or target

    def problem(message, *, uncertain=False):
        return scope.form_problem(target, f"{safe_label}: {message}" if safe_label else message,
                                  uncertain=uncertain, field=field)

    if field_type == "select" and facts["type"] == "select-one":
        choice = _words(value)
        options = await locator.evaluate(_OPTIONS, timeout=_TIMEOUT)
        available = {_words(option["label"]) for option in options if option["available"]}
        if _joined_choice(source, choice) or sum(_mentioned(source, name) for name in available) > 1:
            return problem(UNKNOWN_OPTION)
        if not _mentioned(source, choice) or any(_mentioned(source, f"{word} {choice}") for word in ("no", "without")):
            return problem(NEED_VALUE)
        matches = [option for option in options if _words(option["label"]) == choice]
        if len(matches) != 1 or not matches[0]["available"]:
            return problem(UNKNOWN_OPTION)
        await locator.select_option(index=matches[0]["index"], timeout=_TIMEOUT)
        options = await locator.evaluate(_OPTIONS, timeout=_TIMEOUT)
        selected = next((option for option in options if option["selected"]), {})
        actual = selected.get("label", "")
        verified = selected.get("index") == matches[0]["index"] and _words(actual) == choice
    elif field_type in {"checkbox", "radio"}:
        if field_type == "radio" and (_joined_choice(source, named) or any(
            _mentioned(source, _words(name)) for name in facts["radioSiblings"]
        )):
            return problem(UNKNOWN_OPTION)
        state = _checked_value(value, _words(field_label), source, radio=field_type == "radio")
        if state is None:
            return problem(NEED_VALUE)
        if field_type == "radio":
            await locator.check(timeout=_TIMEOUT)
        else:
            await locator.set_checked(state, timeout=_TIMEOUT)
        checked = await locator.is_checked(timeout=_TIMEOUT)
        actual, verified = ("checked" if checked else "unchecked"), checked == state
    elif field_type == "date":
        iso = requested_date(value, source, named)
        if not iso:
            return problem(NEED_YEAR)
        if not await locator.evaluate("""(el, value) => {
            const copy = el.cloneNode();
            copy.value = value;
            return !el.readOnly && copy.value === value && copy.validity.valid;
        }""", iso, timeout=_TIMEOUT):
            return problem("That date is outside the field's allowed dates.")
        await locator.fill(iso, timeout=_TIMEOUT)
        actual = await locator.input_value(timeout=_TIMEOUT)
        verified = actual == iso
    else:
        return scope.form_problem(target, "This field does not support a native form-control edit.")
    if not verified:
        return problem(UNVERIFIED, uncertain=True)
    scope.note_form_value(target, safe_label, _summary_text(scope, actual), field=field, exclusion=exclusion)
    return "The form control was set and verified. No form was submitted."
