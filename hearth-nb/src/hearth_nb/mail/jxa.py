"""Static JXA scripts for Mail.app (HEA-58). User input is JSON in argv only."""

from __future__ import annotations

import re

# Read-only Mail.app access. Arguments arrive as argv[0] JSON; never interpolate user text here.
LIST_RECENT_JXA = r"""
function run(argv) {
  var input = JSON.parse(argv[0]);
  var Mail = Application('Mail');
  var mailboxName = input.mailbox || 'INBOX';
  var limit = Math.max(1, Math.min(100, input.limit || 20));
  var sinceHours = input.since_hours || 0;
  var cutoff = null;
  if (sinceHours > 0) {
    cutoff = new Date(Date.now() - sinceHours * 3600 * 1000);
  }
  var mailbox;
  try {
    mailbox = Mail.mailboxes.byName(mailboxName);
    if (!mailbox.exists()) {
      return JSON.stringify({ error: 'mailbox_not_found' });
    }
  } catch (e) {
    return JSON.stringify({ error: 'mail_unavailable', detail: String(e) });
  }
  var msgs = mailbox.messages();
  var out = [];
  for (var i = 0; i < msgs.length && out.length < limit; i++) {
    var msg = msgs[i];
    var received = msg.dateReceived();
    if (cutoff && received < cutoff) {
      continue;
    }
    out.push({
      message_id: String(msg.id()),
      sender: String(msg.sender() || ''),
      subject: String(msg.subject() || ''),
      date: received.toISOString(),
      read: Boolean(msg.readStatus())
    });
  }
  return JSON.stringify({ messages: out, count: out.length });
}
"""

READ_MESSAGE_JXA = r"""
function run(argv) {
  var input = JSON.parse(argv[0]);
  var targetId = String(input.message_id || '');
  if (!targetId) {
    return JSON.stringify({ error: 'missing_message_id' });
  }
  var Mail = Application('Mail');
  var accounts = Mail.accounts();
  for (var a = 0; a < accounts.length; a++) {
    var mailboxes = accounts[a].mailboxes();
    for (var b = 0; b < mailboxes.length; b++) {
      var msgs = mailboxes[b].messages();
      for (var m = 0; m < msgs.length; m++) {
        var msg = msgs[m];
        if (String(msg.id()) === targetId) {
          var wasRead = msg.readStatus();
          var body = String(msg.content() || '');
          if (wasRead === false && msg.readStatus() === true) {
            msg.readStatus = false;
          }
          return JSON.stringify({
            message_id: targetId,
            sender: String(msg.sender() || ''),
            subject: String(msg.subject() || ''),
            date: msg.dateReceived().toISOString(),
            read: Boolean(wasRead),
            body: body
          });
        }
      }
    }
  }
  return JSON.stringify({ error: 'message_not_found' });
}
"""

SEARCH_MAIL_JXA = r"""
function run(argv) {
  var input = JSON.parse(argv[0]);
  var senderNeedle = (input.sender || '').toLowerCase();
  var subjectNeedle = (input.subject || '').toLowerCase();
  var queryNeedle = (input.query || '').toLowerCase();
  if (!senderNeedle && !subjectNeedle && !queryNeedle && !input.raw_source) {
    return JSON.stringify({ error: 'missing_search_terms' });
  }
  var limit = Math.max(1, Math.min(100, input.limit || 20));
  var sinceHours = input.since_hours || 0;
  var cutoff = null;
  if (sinceHours > 0) {
    cutoff = new Date(Date.now() - sinceHours * 3600 * 1000);
  }
  var Mail = Application('Mail');
  var out = [];
  var accounts = Mail.accounts();
  for (var a = 0; a < accounts.length && out.length < limit; a++) {
    var mailboxes = accounts[a].mailboxes();
    for (var b = 0; b < mailboxes.length && out.length < limit; b++) {
      var mailbox = mailboxes[b];
      var msgs;
      try {
        if (subjectNeedle && senderNeedle) {
          msgs = mailbox.messages.whose({
            _and: [
              { subject: { _contains: input.subject || '' } },
              { sender: { _contains: input.sender || '' } }
            ]
          })();
        } else if (subjectNeedle) {
          msgs = mailbox.messages.whose({ subject: { _contains: input.subject || '' } })();
        } else if (senderNeedle) {
          msgs = mailbox.messages.whose({ sender: { _contains: input.sender || '' } })();
        } else {
          msgs = mailbox.messages();
        }
      } catch (e) {
        msgs = mailbox.messages();
      }
      for (var m = 0; m < msgs.length && out.length < limit; m++) {
        var msg = msgs[m];
        var received = msg.dateReceived();
        if (cutoff && received < cutoff) {
          continue;
        }
        var sender = String(msg.sender() || '');
        var subject = String(msg.subject() || '');
        var haySender = sender.toLowerCase();
        var haySubject = subject.toLowerCase();
        var match = true;
        if (senderNeedle && haySender.indexOf(senderNeedle) === -1) {
          match = false;
        }
        if (match && subjectNeedle && haySubject.indexOf(subjectNeedle) === -1) {
          match = false;
        }
        if (match && queryNeedle) {
          var inQuery = haySender.indexOf(queryNeedle) !== -1
            || haySubject.indexOf(queryNeedle) !== -1;
          if (!inQuery) {
            match = false;
          }
        }
        if (!match) {
          continue;
        }
        var source = '';
        if (input.raw_source) {
          // Use the raw source property. The content getter can mark a message read.
          try { source = String(msg.source() || ''); }
          catch (e) { if (e.errorNumber === -1743) throw e; }
        }
        out.push({
          message_id: String(msg.id()),
          sender: sender,
          subject: subject,
          date: received.toISOString(),
          read: Boolean(msg.readStatus()),
          ...(input.raw_source ? {body: source.length <= 262144 ? source : ''} : {})
        });
      }
    }
  }
  return JSON.stringify({ messages: out, count: out.length });
}
"""

_JXA_SCRIPTS = (LIST_RECENT_JXA, READ_MESSAGE_JXA, SEARCH_MAIL_JXA)

_WRITE_VERB = re.compile(
    r"\b(?:send|delete|move|setFlagged)\b",
    re.IGNORECASE,
)
_READ_STATUS_WRITE = re.compile(r"readStatus\s*=", re.IGNORECASE)
_ALLOWED_READ_STATUS_RESTORE = re.compile(
    r"if\s*\(\s*wasRead\s*===\s*false\s*&&\s*msg\.readStatus\(\)\s*===\s*true\s*\)\s*"
    r"\{\s*msg\.readStatus\s*=\s*false;\s*\}",
    re.IGNORECASE,
)


def assert_jxa_scripts_readonly() -> None:
    """Guarantee bundled JXA never contains Mail write verbs (except unread restore on read)."""
    for source in _JXA_SCRIPTS:
        if _WRITE_VERB.search(source):
            raise RuntimeError("mail JXA script contains a forbidden write verb")
        without_restore = _ALLOWED_READ_STATUS_RESTORE.sub("", source)
        if _READ_STATUS_WRITE.search(without_restore):
            raise RuntimeError("mail JXA script contains a forbidden readStatus write")