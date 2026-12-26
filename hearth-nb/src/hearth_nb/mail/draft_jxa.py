"""Static JXA that saves a Mail.app reply draft (HEA-99). It has no way to transmit mail."""

from __future__ import annotations

import re

from hearth_nb.mail.jxa import MAILBOX_TREE_JXA

FIND_ORDER_RECEIPTS_JXA = MAILBOX_TREE_JXA + r"""
function boundedMessages(specifier, limit) {
  var count = specifier.length;
  if (!Number.isSafeInteger(count) || count < 0 || count >= limit) {
    throw new Error('incomplete receipt search');
  }
  if (count === 0) return [];
  var rows = specifier();
  if (!Array.isArray(rows) || rows.length !== count) throw new Error('incomplete receipt search');
  return rows;
}

function run(argv) {
  var input = JSON.parse(argv[0]);
  var Mail = Application('Mail');
  var cutoff = new Date(input.recent_after);
  var needle = input.order_id.toLowerCase();
  var coverageLimit = input.limit + input.subject_limit;
  var candidates = new Map();
  var recentCount = 0;
  var subjectCount = 0;
  for (var mailbox of allMailboxes(Mail, true)) {
    // An older receipt can name the order only in its body, under any subject.
    for (var msg of boundedMessages(mailbox.messages, coverageLimit)) {
      var id = msg.id();
      if (!Number.isSafeInteger(id)) throw new Error('invalid receipt id');
      if (candidates.has(id)) continue;
      var received = msg.dateReceived();
      var subject = msg.subject();
      if (!Number.isFinite(received.getTime()) || typeof subject !== 'string') {
        throw new Error('incomplete receipt search');
      }
      if (received >= cutoff) recentCount++;
      if (needle ? subject.toLowerCase().includes(needle) : /order|receipt/i.test(subject)) subjectCount++;
      candidates.set(id, {msg, subject});
      if (candidates.size >= coverageLimit || recentCount >= input.limit || subjectCount >= input.subject_limit) {
        throw new Error('incomplete receipt search');
      }
    }
  }
  var rows = [];
  for (var [id, {msg, subject}] of candidates) {
    var wasRead = msg.readStatus();
    if (typeof wasRead !== 'boolean') {
      return JSON.stringify({error: 'incomplete receipt search'});
    }
    var body;
    try {
      body = msg.content();
    } finally {
      if (wasRead === false && msg.readStatus() === true) {
        msg.readStatus = false;
      }
    }
    if (typeof body !== 'string' || !body.trim() || body.length > input.body_limit) {
      return JSON.stringify({error: 'incomplete receipt body'});
    }
    rows.push({message_id: String(id), sender: msg.sender(), subject: subject, body: body});
  }
  return JSON.stringify({messages: rows});
}
"""

# draft_id null: build a reply to message_id. Otherwise: edit that same outgoing draft.
# Arguments arrive as argv[0] JSON; never interpolate user text here.
SAVE_DRAFT_JXA = r"""
function findMessage(Mail, targetId) {
  var verifiedReply = Boolean(arguments[2]);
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
  if (verifiedReply) {
    for (var mailbox of allMailboxes(Mail, true)) {
      var found = lookup(mailbox);
      if (found) return found;
    }
    return null;
  }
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
  var expected = input.expected_reply;
  if (expected && input.draft_id !== null) {
    return JSON.stringify({ error: 'recipient_mismatch' });
  }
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
    var original = findMessage(Mail, String(input.message_id), Boolean(expected));
    if (!original) {
      return JSON.stringify({ error: 'message_not_found' });
    }
    if (expected && (original.sender() !== expected.sender || original.subject() !== expected.subject)) {
      return JSON.stringify({ error: 'message_not_found' });
    }
    draft = Mail.reply(original, { openingWindow: false, replyToAll: false });
  }
  var verified = false;
  try {
    if (expected) {
      var to = draft.toRecipients();
      if (to.length !== 1 || String(to[0].address()).toLowerCase() !== expected.recipient ||
          draft.ccRecipients().length !== 0 || draft.bccRecipients().length !== 0) {
        return JSON.stringify({ error: 'recipient_mismatch' });
      }
    }
    draft.content = input.body;
    var actual = squash(draft.content());
    var requested = squash(input.body);
    if (expected ? actual !== requested : actual.indexOf(requested) === -1) {
      return JSON.stringify({ error: 'content_not_set' });
    }
    verified = true;
  } finally {
    if (expected && !verified) {
      Mail.delete(draft);
    }
  }
  draft.save();
  return JSON.stringify({ draft_id: String(draft.id()) });
}
"""
SAVE_DRAFT_JXA += MAILBOX_TREE_JXA

# A new message for the person to look over in Mail (HEA-534). Everything in it was shown and approved before.
SAVE_NEW_DRAFT_JXA = r"""
function squash(text) {
  return String(text).replace(/\s+/g, ' ').trim();
}
function run(argv) {
  var input = JSON.parse(argv[0]);
  var Mail = Application('Mail');
  var draft = Mail.OutgoingMessage({ subject: input.subject, content: input.body, visible: false });
  Mail.outgoingMessages.push(draft);
  var verified = false;
  try {
    input.to.forEach(function(address) {
      draft.toRecipients.push(Mail.ToRecipient({ address: address }));
    });
    var to = draft.toRecipients().map(function(r) { return String(r.address()).toLowerCase(); });
    var wanted = input.to.map(function(address) { return address.toLowerCase(); });
    if (to.join('\n') !== wanted.join('\n') || draft.ccRecipients().length !== 0 || draft.bccRecipients().length !== 0) {
      return JSON.stringify({ error: 'recipient_mismatch' });
    }
    if (String(draft.subject()) !== input.subject || squash(draft.content()).indexOf(squash(input.body)) === -1) {
      return JSON.stringify({ error: 'content_not_set' });
    }
    verified = true;
  } finally {
    if (!verified) {
      Mail.delete(draft);
    }
  }
  draft.save();
  return JSON.stringify({ draft_id: String(draft.id()) });
}
"""

_TRANSMIT = re.compile(r"\bsend\b|\bredirect\b|\bforward\b|\bkeystroke\b|System Events", re.IGNORECASE)


def assert_draft_jxa_never_transmits() -> None:
    if _TRANSMIT.search(SAVE_DRAFT_JXA) or _TRANSMIT.search(SAVE_NEW_DRAFT_JXA):
        raise RuntimeError("mail draft JXA script contains a forbidden verb")
