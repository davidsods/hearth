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
    var body = '';
    try {
      body = String(msg.content() || '');
    } catch (e2) {
      body = '';
    }
    var snippet = body.replace(/\s+/g, ' ').trim();
    if (snippet.length > 240) {
      snippet = snippet.substring(0, 240) + '…';
    }
    out.push({
      message_id: String(msg.id()),
      sender: String(msg.sender() || ''),
      subject: String(msg.subject() || ''),
      date: received.toISOString(),
      snippet: snippet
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
          var body = String(msg.content() || '');
          return JSON.stringify({
            message_id: targetId,
            sender: String(msg.sender() || ''),
            subject: String(msg.subject() || ''),
            date: msg.dateReceived().toISOString(),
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
  if (!senderNeedle && !subjectNeedle && !queryNeedle) {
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
      var msgs = mailboxes[b].messages();
      for (var m = 0; m < msgs.length && out.length < limit; m++) {
        var msg = msgs[m];
        var received = msg.dateReceived();
        if (cutoff && received < cutoff) {
          continue;
        }
        var sender = String(msg.sender() || '');
        var subject = String(msg.subject() || '');
        var body = '';
        try {
          body = String(msg.content() || '');
        } catch (e) {
          body = '';
        }
        var haySender = sender.toLowerCase();
        var haySubject = subject.toLowerCase();
        var hayBody = body.toLowerCase();
        var match = true;
        if (senderNeedle && haySender.indexOf(senderNeedle) === -1) {
          match = false;
        }
        if (match && subjectNeedle && haySubject.indexOf(subjectNeedle) === -1) {
          match = false;
        }
        if (match && queryNeedle) {
          var inQuery = haySender.indexOf(queryNeedle) !== -1
            || haySubject.indexOf(queryNeedle) !== -1
            || hayBody.indexOf(queryNeedle) !== -1;
          if (!inQuery) {
            match = false;
          }
        }
        if (!match) {
          continue;
        }
        var snippet = body.replace(/\s+/g, ' ').trim();
        if (snippet.length > 240) {
          snippet = snippet.substring(0, 240) + '…';
        }
        out.push({
          message_id: String(msg.id()),
          sender: sender,
          subject: subject,
          date: received.toISOString(),
          snippet: snippet
        });
      }
    }
  }
  return JSON.stringify({ messages: out, count: out.length });
}
"""

_JXA_SCRIPTS = (LIST_RECENT_JXA, READ_MESSAGE_JXA, SEARCH_MAIL_JXA)

_WRITE_VERB = re.compile(
    r"\b(?:send|delete|move|setFlagged|readStatus\s*=)\b",
    re.IGNORECASE,
)


def assert_jxa_scripts_readonly() -> None:
    """Guarantee bundled JXA never contains Mail write verbs."""
    for source in _JXA_SCRIPTS:
        if _WRITE_VERB.search(source):
            raise RuntimeError("mail JXA script contains a forbidden write verb")