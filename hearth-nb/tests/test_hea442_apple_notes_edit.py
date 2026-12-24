import pytest

from hearth_nb.channels.telegram_approvals import approval_gate_for
from hearth_nb.tools import apple_notes as notes
from hearth_nb.tools import apple_notes_edit as edit
from hearth_nb.tools import apple_notes_write as write
from test_hea415_apple_notes_write import chat, settings


@pytest.fixture
def house(settings, monkeypatch):
    monkeypatch.setenv(edit.FLAG, "1")
    home = {"id": "house", "title": "House", "folder": "Home", "body": "House\nWifi: Old\nGuest network"}
    notes.set_apple_notes_fixture_for_tests((
        home, {"id": "packing", "title": "Packing", "folder": "Travel", "body": "Synthetic packing list"},
        {"id": "home-anchor", "title": "Keys", "folder": "Home", "body": "Synthetic keys"},
    ))
    return home


def ask(settings, message, before, after):
    reply = chat(settings, message)
    pending = approval_gate_for(settings).get_pending("notes-chat")
    assert pending is not None, reply
    assert f'Before = "{before}"' in reply
    assert f'After = "{after}"' in reply
    return pending.action_id


@pytest.mark.parametrize(("command", "before", "after", "field", "expected"), [
    ("Change the wifi line in my House note to Wifi: New <&>", "Wifi: Old", "Wifi: New <&>",
     "body", "House\nWifi: New <&>\nGuest network"),
    (r'Edit Apple note "House": "Wifi: Old\nGuest network" -> "Wifi: New\nVisitor info"',
     r"Wifi: Old\nGuest network", r"Wifi: New\nVisitor info", "body", "House\nWifi: New\nVisitor info"),
    ('Rename Apple note "House" to "Trip Plan"', "House", "Trip Plan", "title", "Trip Plan"),
    ('Move Apple note "House" to "Travel"', "Home", "Travel", "folder", "Travel"),
])
def test_approval_cancel_apply_and_undo(settings, house, command, before, after, field, expected):
    original = dict(house)
    approval_id = ask(settings, command, before, after)
    assert house == original
    assert chat(settings, "yes").startswith("I")
    assert house == original
    chat(settings, f"no:{approval_id}")
    assert house == original
    approval_id = ask(settings, command, before, after)
    assert house == original
    outcome = chat(settings, f"yes:{approval_id}")
    assert house[field] == expected
    assert all(house[k] == original[k] for k in original.keys() - {field})
    assert chat(settings, f"yes:{approval_id}") == outcome
    assert "To undo, say Undo Apple Notes change" in outcome
    assert "Specify the Apple note" in chat(settings, f"Undo Apple Notes change {approval_id}", user_id="other")
    undo_id = ask(settings, f"Undo Apple Notes change {approval_id}", after, before)
    assert house[field] == expected
    chat(settings, f"yes:{undo_id}")
    assert all(house[k] == original[k] for k in original)


def test_follow_up_uses_latest_verified_change(settings, house):
    first = ask(settings, "Change the wifi line in my House note to Wifi: New", "Wifi: Old", "Wifi: New")
    chat(settings, f"yes:{first}")
    second = ask(settings, "Rename that note to Trip Plan", "House", "Trip Plan")
    chat(settings, f"yes:{second}")
    third = ask(settings, "Move it to Travel", "Home", "Travel")
    chat(settings, f"yes:{third}")
    assert house["title"] == "Trip Plan"
    assert house["folder"] == "Travel"


@pytest.mark.parametrize(("command", "before", "after"), [
    ('Rename Apple note "Trip to Paris" to "France Plan"', "Trip to Paris", "France Plan"),
    ('Move Apple note "Trip to Paris" in "Home to Base" to "Travel"', "Home to Base", "Travel"),
    ('Change the wifi line in my "Trip to Paris" note to Wifi: New', "Wifi: Old", "Wifi: New"),
])
def test_quoted_title_with_to(settings, house, monkeypatch, command, before, after):
    monkeypatch.setattr("hearth_nb.app._provider", lambda *_: pytest.fail("Apple Notes invoked the model"))
    house.update(title="Trip to Paris", folder="Home to Base")
    original = dict(house)
    ask(settings, command, before, after)
    assert house == original


@pytest.mark.parametrize("replace_after_preview", [False, True])
def test_move_undo_rejects_recreated_folder(settings, house, replace_after_preview):
    home = notes._TEST_NOTES_ROWS[2]
    house["folder_id"] = home["folder_id"] = "original-home"
    first = ask(settings, "Move Apple note House to Travel", "Home", "Travel")
    assert "To undo" in chat(settings, f"yes:{first}")
    moved = dict(house)
    command = f"Undo Apple Notes change {first}"
    if replace_after_preview:
        undo_id = ask(settings, command, "Travel", "Home")
    home["folder_id"] = "replacement-home"
    if replace_after_preview:
        assert "target changed" in chat(settings, f"yes:{undo_id}")
    else:
        assert "couldn't find" in chat(settings, command)
        assert approval_gate_for(settings).get_pending("notes-chat") is None
    assert house == moved


def test_move_undo_previews_current_path_for_original_folder_id(settings, house):
    home = notes._TEST_NOTES_ROWS[2]
    house["folder_id"] = home["folder_id"] = "original-home"
    first = ask(settings, "Move Apple note House to Travel", "Home", "Travel")
    chat(settings, f"yes:{first}")
    home["folder"] = "New Home"
    undo_id = ask(settings, f"Undo Apple Notes change {first}", "Travel", "New Home")
    assert house["folder"] == "Travel"
    chat(settings, f"yes:{undo_id}")
    assert (house["folder"], house["folder_id"]) == ("New Home", "original-home")


@pytest.mark.parametrize("change_after_preview", [False, True])
def test_edit_undo_restores_only_the_edited_duplicate_line(settings, house, change_after_preview):
    house["body"] = "House\nGuest\n🌐\nWifi: Old\nGuest"
    original = house["body"]
    first = ask(settings, "Change the wifi line in my House note to Guest", "Wifi: Old", "Guest")
    assert "To undo" in chat(settings, f"yes:{first}")
    edited = "House\nGuest\n🌐\nGuest\nGuest"
    assert house["body"] == edited
    undo_id = ask(settings, f"Undo Apple Notes change {first}", "Guest", "Wifi: Old")
    chat(settings, "yes")
    assert house["body"] == edited
    if change_after_preview:
        house["body"] += "\nA manual edit"
        assert "target changed" in chat(settings, f"yes:{undo_id}")
        assert house["body"] == edited + "\nA manual edit"
    else:
        assert "Changed the Apple note" in chat(settings, f"yes:{undo_id}")
        assert house["body"] == original


def test_edit_without_verified_inverse_does_not_offer_undo(settings, house, monkeypatch):
    bridge = write._bridge

    def normalized_html(args):
        result = bridge(args)
        if args.get("apply"):
            result["undoable"] = False
        return result

    monkeypatch.setattr(write, "_bridge", normalized_html)
    first = ask(settings, "Change the wifi line in my House note to Guest", "Wifi: Old", "Guest")
    assert "Undo is unavailable" in chat(settings, f"yes:{first}")
    assert "Undo is unavailable" in chat(settings, f"Undo Apple Notes change {first}")
    assert house["body"] == "House\nGuest\nGuest network"
    assert approval_gate_for(settings).get_pending("notes-chat") is None


def test_edit_whose_inverse_preview_is_too_long_still_offers_shortened_undo(settings, house, monkeypatch):
    # HEA-478: this used to fail closed ("Undo is unavailable"); the undo preview is now shortened instead.
    monkeypatch.setenv("HEARTH_NB_CONFIRM_BUTTONS_ENABLED", "0")
    house["folder"] = "Synthetic Home"
    original_body = house["body"]
    replacement = "x" * 3752
    first = ask(settings, f"Change the wifi line in my House note to {replacement}", "Wifi: Old", replacement)
    outcome = chat(settings, f"yes:{first}")
    assert house["body"] == f"House\n{replacement}\nGuest network"
    assert "To undo, say Undo Apple Notes change" in outcome
    prompt = chat(settings, f"Undo Apple Notes change {first}")
    assert len(prompt) <= 4000 and "more characters" in prompt and '"House"' in prompt
    pending = approval_gate_for(settings).get_pending("notes-chat")
    assert pending is not None and house["body"] == f"House\n{replacement}\nGuest network"
    chat(settings, f"yes:{pending.action_id}")
    assert house["body"] == original_body


def test_formatted_line_cannot_match_duplicate_phrase_inside_another_line(settings, house, monkeypatch):
    house["body"] = "House\nWifi: Old\nPrefix Wifi: Old suffix"
    original = dict(house)
    bridge = write._bridge

    def formatted_note(args):
        assert not args.get("apply"), "An unverified HTML span reached the write bridge"
        result = bridge(args)
        result["rows"][0]["html"] = (
            "<div>House</div><div>Wifi: <b>Old</b></div>"
            "<div>Prefix <span>Wifi: Old</span> suffix</div>"
        )
        return result

    monkeypatch.setattr(write, "_bridge", formatted_note)
    assert "formatting" in chat(settings, "Change the wifi line in my House note to Wifi: New")
    assert approval_gate_for(settings).get_pending("notes-chat") is None
    assert house == original


@pytest.mark.parametrize("command", [
    pytest.param(
        r'Edit Apple note "House": "Wifi: Old\nGuest network\nVisitor info" '
        r'-> "Wifi: New\nGuest access\nVisitor details"',
        id="mixed-separators",
    ),
    pytest.param(
        r'Edit Apple note "House": "Guest network\nVisitor info" -> "Guest access"',
        id="shortened-across-block-boundary",
    ),
])
def test_edit_refuses_unsafe_html_boundaries_before_approval(settings, house, monkeypatch, command):
    house["body"] += "\nVisitor info\nKeep this line"
    original = dict(house)
    bridge = write._bridge

    def mixed_boundaries(args):
        assert not args.get("apply")
        result = bridge(args)
        result["rows"][0]["html"] = (
            '<div style="color: red">House<br>Wifi: Old<br>Guest network</div>'
            "<div>Visitor info<br>Keep this line</div>"
        )
        return result

    monkeypatch.setattr(write, "_bridge", mixed_boundaries)
    reply = chat(settings, command)
    assert approval_gate_for(settings).get_pending("notes-chat") is None
    assert "without changing the note's formatting" in reply
    assert house == original


def test_ambiguity_and_no_delete_route(settings, house):
    notes._TEST_NOTES_ROWS[1]["title"] = "House"
    reply = chat(settings, "Rename Apple note House to Trip Plan")
    assert all(fragment in reply for fragment in ("Which note?", "Home", "Travel", "house", "packing"))
    assert approval_gate_for(settings).get_pending("notes-chat") is None
    assert write.notes_write_request("Delete Apple note House") is None
    assert write.notes_write_request("Pin Apple note House") is None
    ask(settings, 'Rename Apple note ID "house" to Trip Plan', "House", "Trip Plan")
    assert house["title"] == "House"


def test_refuses_ambiguous_or_title_text_and_missing_folder(settings, house):
    house["body"] += "\nWifi: Also here"
    assert "unique line" in chat(settings, "Change the wifi line in my House note to Wifi: New")
    assert "Use Rename" in chat(settings, 'Edit Apple note House: "House" -> "Trip Plan"')
    assert "couldn't find" in chat(settings, "Move Apple note House to Missing")
    assert approval_gate_for(settings).get_pending("notes-chat") is None


def test_stale_approval_and_stale_undo(settings, house):
    first = ask(settings, "Rename Apple note House to Trip Plan", "House", "Trip Plan")
    house["body"] += "\nA manual edit"
    assert "target changed" in chat(settings, f"yes:{first}")
    assert house["title"] == "House"
    second = ask(settings, "Rename Apple note House to Trip Plan", "House", "Trip Plan")
    chat(settings, f"yes:{second}")
    house["body"] += "\nAnother manual edit"
    assert "target changed" in chat(settings, f"Undo Apple Notes change {second}")
    assert house["title"] == "Trip Plan"


@pytest.mark.parametrize("flag", [edit.FLAG, write.FLAG])
def test_both_flags_required_at_preview_and_confirmation(settings, house, monkeypatch, flag):
    monkeypatch.delenv(flag)
    assert write.notes_write_request("Move Apple note House to Travel") is None
    monkeypatch.setenv(flag, "1")
    first = ask(settings, "Move Apple note House to Travel", "Home", "Travel")
    monkeypatch.delenv(flag)
    assert "unavailable" in chat(settings, f"yes:{first}")
    assert house["folder"] == "Home"


def test_live_patch_preserves_surrounding_html():
    body = ("<div><h1>House</h1></div><div>Wifi: Old &amp; guest</div>"
            "<div>Prefix <b>Wifi: Old &amp; guest</b> suffix</div>")
    text = "House\nWifi: Old & guest\nPrefix Wifi: Old & guest suffix"
    assert edit._patch(body, text, len("House\n"), "Wifi: Old & guest", "Wifi: New <&>") == (
        body.index("Wifi"), "Wifi: Old &amp; guest", "Wifi: New &lt;&amp;&gt;",
    )
    with pytest.raises(notes.NotesError, match="formatting"):
        edit._patch(body, text, len("House\n"), "Wifi: Old", "Wifi: New")
