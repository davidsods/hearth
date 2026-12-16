"""Static checks for the Mail draft lookup and script boundary."""

import ast
import inspect
import re

from hearth_nb.mail import draft_jxa, drafts
from hearth_nb.mail.draft_jxa import SAVE_DRAFT_JXA, assert_draft_jxa_never_transmits

_MESSAGES_PROPERTY = r"""(?:\.messages\b|\[\s*(?:'messages'|"messages")\s*\])"""
_BULK_MESSAGES = re.compile(_MESSAGES_PROPERTY + r"\s*\(\s*\)")
_MESSAGE_READ = re.compile(rf"(?:\bmessages|{_MESSAGES_PROPERTY})\s*\[|\.id\s*\(")
_JS_TOKEN = re.compile(r"""//[^\n]*|/\*[\s\S]*?\*/|'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|[(){}\[\];]""")


def _region_end(script, start, terminators):
    """Return the end of a parenthesized header, block, or single statement."""
    depth = 0
    for match in _JS_TOKEN.finditer(script, start):
        token = match.group()
        if token in ("(", "{", "["):
            depth += 1
        elif token in (")", "}", "]"):
            depth -= 1
        if token in terminators and depth <= 0:
            return match.end() if depth == 0 else match.start()
    return len(script)


def test_find_message_filters_by_id_with_bounded_fallback():
    lookup = SAVE_DRAFT_JXA  # the whole script, so a scan hidden in a later helper is caught
    assert "function findMessage(Mail, targetId)" in lookup
    assert "Number.isSafeInteger(numericId)" in lookup
    assert re.search(r"mailbox\.messages\.whose\(\{\s*id:\s*numericId\s*\}\)\(\)", lookup)
    assert not _BULK_MESSAGES.search(lookup)

    fallback = lookup.split("function lookup(mailbox)", 1)[1].split("var inbox;", 1)[0]
    loops = re.findall(r"\bfor\s*\(([^)]*)\)", fallback)
    assert len(loops) == 1
    assert re.search(r"&&\s*m\s*<\s*MAX_FALLBACK_ID_READS_PER_MAILBOX\b", loops[0])
    assert "var count = messages.length;" in fallback
    assert re.search(r"MAX_FALLBACK_ID_READS_PER_MAILBOX\s*=\s*200;", lookup)
    assert re.search(r"MAX_MAILBOXES\s*=\s*500;", lookup)
    # The application inbox does not use up the account-mailbox budget.
    assert "var mailboxCount = 0;" in lookup
    assert re.search(r"b < mailboxes\.length && mailboxCount < MAX_MAILBOXES", lookup)


def test_every_message_iteration_in_the_script_is_capped():
    """Any loop whose header or body walks messages must carry an explicit cap."""
    script = SAVE_DRAFT_JXA
    assert not _BULK_MESSAGES.search(script)
    do_while_tails = set()
    for match in re.finditer(r"\b(?:(for|while)\s*(?=\()|(do)\b\s*)", script):
        if match.start() in do_while_tails:
            continue
        kind = match.group(1) or match.group(2)
        header_start = match.end()
        body_start = header_start
        if kind != "do":
            body_start = _region_end(script, header_start, ")")
        body_start += re.match(r"\s*", script[body_start:]).end()
        terminators = "}" if script[body_start] == "{" else ";}"
        body_end = _region_end(script, body_start, terminators)
        body = script[body_start:body_end]

        if kind == "do":
            tail = re.match(r"\s*(while)\s*(?=\()", script[body_end:])
            assert tail is not None, body
            do_while_tails.add(body_end + tail.start(1))
            header_start = body_end + tail.end()
        header_end = _region_end(script, header_start, ")") if kind == "do" else body_start
        header = script[header_start:header_end].strip()[1:-1]
        # Editing an existing outgoing draft is outside the mailbox lookup.
        if kind == "for" and header == "var i = 0; i < open.length; i++":
            body = body.replace("String(open[i].id())", "")
        if _MESSAGE_READ.search(header) or _MESSAGE_READ.search(body):
            condition = header.split(";")[1] if kind == "for" else header
            assert re.search(r"<\s*MAX_[A-Z_]+\b", condition), header


def test_inboxes_are_queried_before_other_mailboxes():
    script = SAVE_DRAFT_JXA
    assert script.index("lookup(inbox)") < script.index("Mail.accounts()")
    assert script.index("/^inbox$/i.test(mailbox.name())") < script.index("if (isInbox)")
    inbox_branch = re.search(r"if \(isInbox\) \{\s*original = lookup\(mailbox\);", script)
    assert inbox_branch is not None
    assert inbox_branch.start() < script.index("lookup(remaining[i])")
    assert re.search(r"} else \{\s*remaining\.push\(mailbox\);", script)


def test_draft_script_uses_only_argv_json_and_cannot_transmit():
    module = ast.parse(inspect.getsource(draft_jxa))
    assignment = next(
        node
        for node in module.body
        if isinstance(node, ast.Assign)
        and any(
            isinstance(target, ast.Name) and target.id == "SAVE_DRAFT_JXA"
            for target in node.targets
        )
    )
    assert isinstance(assignment.value, ast.Constant)
    assert "var input = JSON.parse(argv[0]);" in SAVE_DRAFT_JXA
    assert SAVE_DRAFT_JXA.count("argv") == 2
    assert re.search(
        r'-e",\s*script,\s*json\.dumps\(payload,',
        inspect.getsource(drafts._run_jxa),
    )
    assert_draft_jxa_never_transmits()
