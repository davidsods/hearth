"""Static checks for the Mail draft lookup and script boundary."""

import ast
import inspect
import re

from hearth_nb.mail import draft_jxa, drafts
from hearth_nb.mail.draft_jxa import SAVE_DRAFT_JXA, assert_draft_jxa_never_transmits


def test_find_message_filters_by_id_with_bounded_fallback():
    lookup = SAVE_DRAFT_JXA.split("function squash(", 1)[0]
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
    assert re.search(r"b < mailboxes\.length && mailboxCount < MAX_MAILBOXES", lookup)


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
