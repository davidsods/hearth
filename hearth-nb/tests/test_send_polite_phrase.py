from hearth_nb.send.routing import parse_user_send_phrase, user_message_requests_nb_send


def test_polite_send_message_saying_parses_deterministically():
    req = parse_user_send_phrase("Please send a message to Bob saying hello from me")
    assert req is not None
    assert req.recipient == "Bob"
    assert req.text == "hello from me"
    assert req.channel == "telegram_contact"


def test_send_email_that_says():
    req = parse_user_send_phrase("send an email to Ann that says see you at 5.")
    assert req is not None and req.channel == "email" and req.text == "see you at 5"
    assert user_message_requests_nb_send("send an email to Ann that says hi")
