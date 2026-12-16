"""Static JXA that saves a Mail.app reply draft (HEA-99). It has no way to transmit mail."""

from __future__ import annotations

import re

# draft_id null: build a reply to message_id. Otherwise: edit that same outgoing draft.
# Arguments arrive as argv[0] JSON; never interpolate user text here.
SAVE_DRAFT_JXA = r"""
function findMessage(Mail, targetId) {
  var accounts = Mail.accounts();
  for (var a = 0; a < accounts.length; a++) {
    var mailboxes = accounts[a].mailboxes();
    for (var b = 0; b < mailboxes.length; b++) {
      var msgs = mailboxes[b].messages();
      for (var m = 0; m < msgs.length; m++) {
        if (String(msgs[m].id()) === targetId) {
          return msgs[m];
        }
      }
    }
  }
  return null;
}
function squash(text) {
  return String(text).replace(/\s+/g, ' ').trim();
}
function run(argv) {
  var input = JSON.parse(argv[0]);
  var Mail = Application('Mail');
  var draft = null;
  if (input.draft_id !== null) {
    var open = Mail.outgoingMessages();
    for (var i = 0; i < open.length; i++) {
      if (String(open[i].id()) === input.draft_id) {
        draft = open[i];
      }
    }
    if (!draft) {
      return JSON.stringify({ error: 'draft_gone' });
    }
    if (input.body === undefined) {
      var body = draft.content();
      return JSON.stringify({
        body: body == null ? null : String(body), subject: draft.subject(),
        to: draft.toRecipients().map(function(r) { return r.address(); }),
        cc: draft.ccRecipients().map(function(r) { return r.address(); }),
        bcc: draft.bccRecipients().map(function(r) { return r.address(); })
      });
    }
  } else {
    var original = findMessage(Mail, String(input.message_id));
    if (!original) {
      return JSON.stringify({ error: 'message_not_found' });
    }
    draft = Mail.reply(original, { openingWindow: false, replyToAll: false });
  }
  draft.content = input.body;
  if (squash(draft.content()).indexOf(squash(input.body)) === -1) {
    return JSON.stringify({ error: 'content_not_set' });
  }
  draft.save();
  return JSON.stringify({ draft_id: String(draft.id()) });
}
"""

_TRANSMIT = re.compile(r"\bsend\b|\bredirect\b|\bforward\b|\bkeystroke\b|System Events", re.IGNORECASE)


def assert_draft_jxa_never_transmits() -> None:
    if _TRANSMIT.search(SAVE_DRAFT_JXA):
        raise RuntimeError("mail draft JXA script contains a forbidden verb")
