"""Static JXA that saves a Mail.app reply draft (HEA-99). It has no way to transmit mail."""

from __future__ import annotations

import re

# draft_id null: build a reply to message_id. Otherwise: edit that same outgoing draft.
# Arguments arrive as argv[0] JSON; never interpolate user text here.
SAVE_DRAFT_JXA = r"""
function findMessage(Mail, targetId) {
  // Hard caps: a whose-by-id filter is one indexed Apple Event per mailbox, so the
  // mailbox cap only guards against pathological mailbox counts. The per-message
  // fallback runs only where the filter itself fails.
  var MAX_MAILBOXES = 500;
  // Each mailbox gets its own share. At most (MAX_MAILBOXES + 1) times this
  // many fallback id() reads are possible, including the application inbox.
  var MAX_FALLBACK_ID_READS_PER_MAILBOX = 200;
  var numericId = Number(targetId);
  var canFilter = Number.isSafeInteger(numericId) && String(numericId) === targetId;

  function lookup(mailbox) {
    if (canFilter) {
      try {
        var matches = mailbox.messages.whose({id: numericId})();
        if (matches.length) {
          return matches[0];
        }
        // The filter ran and found nothing in this mailbox.
        return null;
      } catch (e) {
        // Filter unsupported here: try the direct id specifier below.
      }
      try {
        // Direct specifier by Mail's internal id: constant cost, no scan.
        var direct = mailbox.messages.byId(numericId);
        if (direct.exists() && String(direct.id()) === targetId) {
          return direct;
        }
        return null;
      } catch (e) {
        // Direct lookup unsupported or no such id: a missing id throws in Mail.
      }
    }
    try {
      // Use indexed specifiers so the fallback never fetches the full message list.
      var messages = mailbox.messages;
      var count = messages.length;
      for (var m = 0; m < count && m < MAX_FALLBACK_ID_READS_PER_MAILBOX; m++) {
        var message = messages[m];
        if (String(message.id()) === targetId) {
          return message;
        }
      }
    } catch (e) {
      // The mailbox may be unavailable.
    }
    return null;
  }

  var inbox;
  var original;
  try {
    inbox = Mail.inbox();
    original = lookup(inbox);
    if (original) {
      return original;
    }
  } catch (e) {
    // Continue with the account mailboxes if the application inbox is unavailable.
  }

  var accounts;
  try {
    accounts = Mail.accounts();
  } catch (e) {
    return null;
  }

  // Account availability can change between passes. Share one lookup budget.
  var remainingLookups = MAX_MAILBOXES;
  for (var pass = 0; pass < 2; pass++) {
    var inboxesOnly = pass === 0;
    var mailboxCount = 0; // The application inbox was already checked above.
    for (var a = 0; a < accounts.length && a < MAX_MAILBOXES && mailboxCount < MAX_MAILBOXES; a++) {
      var mailboxes;
      try {
        mailboxes = accounts[a].mailboxes();
      } catch (e) {
        // Skip accounts whose mailboxes are unavailable.
        continue;
      }
      for (var b = 0; b < mailboxes.length && mailboxCount < MAX_MAILBOXES; b++) {
        var mailbox = mailboxes[b];
        mailboxCount++;
        if (mailbox === inbox) {
          continue;
        }
        var isInbox = false;
        try {
          isInbox = /^inbox$/i.test(mailbox.name());
        } catch (e) {
          // Keep unnamed mailboxes eligible for the second pass.
        }
        if (isInbox !== inboxesOnly) {
          continue;
        }
        original = lookup(mailbox);
        remainingLookups--;
        if (original || remainingLookups === 0) {
          return original;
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
  if (input.expected_recipient !== undefined) {
    var matchesRecipient = false;
    try {
      var to = draft.toRecipients();
      matchesRecipient = to.length === 1 && to[0].address() === input.expected_recipient &&
        draft.ccRecipients().length === 0 && draft.bccRecipients().length === 0;
    } catch (e) {
      // A recipient that Mail won't expose cannot be verified.
    }
    if (!matchesRecipient) {
      if (input.draft_id === null) {
        Mail.delete(draft);
      }
      return JSON.stringify({ error: 'recipient_mismatch' });
    }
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
