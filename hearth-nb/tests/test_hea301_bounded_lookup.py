"""Static checks for the Mail draft lookup and script boundary."""

import ast
import inspect
import re

from hearth_nb.mail import draft_jxa, drafts
from hearth_nb.mail.draft_jxa import SAVE_DRAFT_JXA, assert_draft_jxa_never_transmits


def test_find_message_filters_by_id_with_bounded_fallback():
    lookup = SAVE_DRAFT_JXA  # the whole script, so a scan hidden in a later helper is caught
    assert "function findMessage(Mail, targetId)" in lookup
    assert "Number.isSafeInteger(numericId)" in lookup
    assert re.search(r"mailbox\.messages\.whose\(\{\s*id:\s*numericId\s*\}\)\(\)", lookup)
    assert not re.search(r"\.messages\s*\(\s*\)", lookup)

    fallback = lookup.split("function lookup(mailbox)", 1)[1].split("var inbox;", 1)[0]
    loops = re.findall(r"\bfor\s*\(([^)]*)\)", fallback)
    assert len(loops) == 1
    assert re.search(r"&&\s*m\s*<\s*MAX_MESSAGES_PER_MAILBOX\b", loops[0])
    assert "var count = messages.length;" in fallback
    assert re.search(r"MAX_MESSAGES_PER_MAILBOX\s*=\s*[1-9]\d*;", lookup)
    assert re.search(r"MAX_MAILBOXES\s*=\s*[1-9]\d*;", lookup)
    assert re.search(r"&&\s*fallbackReads\s*<\s*MAX_FALLBACK_ID_READS\b", loops[0])
    assert re.search(r"MAX_FALLBACK_ID_READS\s*=\s*[1-9]\d*;", lookup)
    # The application inbox does not use up the account-mailbox budget.
    assert "var mailboxCount = 0;" in lookup
    assert re.search(r"b < mailboxes\.length && mailboxCount < MAX_MAILBOXES", lookup)


def test_every_message_iteration_in_the_script_is_capped():
    """Any for-loop whose header or body walks messages must carry an explicit cap."""
    script = SAVE_DRAFT_JXA
    assert not re.search(r"\.messages\s*\(\s*\)", script)
    for match in re.finditer(r"\bfor\s*\(([^)]*)\)\s*\{", script):
        header = match.group(1)
        depth, i = 1, match.end()
        while i < len(script) and depth:
            depth += {"{": 1, "}": -1}.get(script[i], 0)
            i += 1
        body = script[match.end():i]
        walks_messages = re.search(r"\bmessages\s*\[|\.id\s*\(\s*\)", body) and "open[" not in body
        if walks_messages:
            assert re.search(r"<\s*MAX_[A-Z_]+", header), header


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
