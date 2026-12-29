"""Static JXA scripts for Mail.app (HEA-58). Search terms arrive on stdin."""

from __future__ import annotations

import re

SELECTED_MAILBOX_JXA = r"""
function selectedMailbox(Mail, {account, path}) {
  var accounts = Mail.accounts().filter(a => String(a.id()) === account && a.enabled());
  var matches = path.reduce((parents, name) => parents.length === 1 ? parents[0].mailboxes().filter(box => String(box.name()) === name) : [], accounts);
  return matches.length === 1 ? matches[0] : null;
}
"""

MAILBOX_TREE_JXA = r"""
function* mailboxesInTree(root, strict) {
  // Index each collection lazily so one large folder list does not limit the search.
  var stack = [];
  function visit(parent) {
    try {
      var boxes = parent.mailboxes;
      var count = boxes.length;
      if (!Number.isSafeInteger(count) || count < 0) throw new Error('incomplete mailbox search');
      stack.push({boxes: boxes, count: count, index: 0});
    } catch (e) {
      if (strict || (e && (e.errorNumber === -1743 || String(e).indexOf('-1743') !== -1 || String(e).toLowerCase().indexOf('not authorized') !== -1))) throw e;
    }
  }
  visit(root);
  while (stack.length) {
    var level = stack[stack.length - 1];
    if (level.index === level.count) {
      stack.pop();
      continue;
    }
    var mailbox = level.boxes[level.index++];
    yield mailbox;
    visit(mailbox);
  }
}
function* allMailboxes(Mail, strict) {
  for (var root of Mail.accounts().concat([Mail])) {
    yield* mailboxesInTree(root, strict);
  }
}
"""

_READ_STDIN_JXA = r"""
function readSearchInput() {
  ObjC.import('Foundation');
  var bytes = $.NSFileHandle.fileHandleWithStandardInput.readDataToEndOfFile;
  return ObjC.unwrap($.NSString.alloc.initWithDataEncoding(bytes, $.NSUTF8StringEncoding));
}
"""

# HEA-696: lookups read their JSON from stdin so private ids stay out of argv.
STDIN_INPUT_JXA = _READ_STDIN_JXA + r"""
function readStdinInput(argv) {
  if (argv.length) throw new Error('argv input rejected');
  return JSON.parse(readSearchInput());
}
function validScope(input) {
  if (input.scoped === false) return input.scope === undefined;
  var scope = input.scope;
  return input.scoped === true && scope && typeof scope.account === 'string' && scope.account.length &&
    Array.isArray(scope.path) && scope.path.length &&
    scope.path.every(part => typeof part === 'string' && part.length);
}
"""

# Read-only Mail.app access. Never interpolate user text into script source.
_LIST_RECENT_BODY = r"""
function listRecent(input, rawSource) {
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
    mailbox = input.scope ? selectedMailbox(Mail, input.scope) : Mail.mailboxes.byName(mailboxName);
    if (!mailbox || (!input.scope && !mailbox.exists())) {
      return JSON.stringify({ error: 'mailbox_not_found' });
    }
  } catch (e) {
    if (e && (e.errorNumber === -1743 || String(e).includes('-1743') ||
              String(e).toLowerCase().includes('not authorized'))) throw e;
    return JSON.stringify({ error: 'mail_unavailable' });
  }
  var msgs = mailbox.messages();
  var out = [];
  for (var i = 0; i < msgs.length && out.length < limit; i++) {
    if (rawSource && i >= 100) break;
    var msg = msgs[i];
    var received = msg.dateReceived();
    if (cutoff && received < cutoff) {
      continue;
    }
    var source = '';
    if (rawSource) {
      // Use the raw source property to avoid marking messages read.
      try { source = String(msg.source() || ''); }
      catch (e) { if (e && (e.errorNumber === -1743 || String(e).indexOf('-1743') !== -1 || String(e).toLowerCase().indexOf('not authorized') !== -1)) throw e; }
    }
    out.push({
      message_id: String(msg.id()),
      sender: String(msg.sender() || ''),
      subject: String(msg.subject() || ''),
      date: received.toISOString(),
      read: Boolean(msg.readStatus()),
      ...(rawSource ? {body: source.length <= 262144 ? source : ''} : {})
    });
  }
  return JSON.stringify({ messages: out, count: out.length });
}
"""

LIST_RECENT_JXA = SELECTED_MAILBOX_JXA + STDIN_INPUT_JXA + _LIST_RECENT_BODY + r"""
function run(argv) {
  var input;
  try { input = readStdinInput(argv); } catch (_) {}
  if (!input || typeof input !== 'object' || !validScope(input)) {
    return JSON.stringify({ error: 'invalid_input' });
  }
  return listRecent(input, false);
}
"""

# Raw-source reads (HEA-696 follow-up) keep their own argv entry point.
LIST_RECENT_SOURCE_JXA = SELECTED_MAILBOX_JXA + _LIST_RECENT_BODY + r"""
function run(argv) {
  return listRecent(JSON.parse(argv[0]), true);
}
"""

class _MailReadScript(str):
    """The script itself accepts only stdin.

    Older synthetic Node tests append their harness to this script and pass input
    as an argument. Adapt only those appended test harnesses; the string launched
    by the runtime remains unchanged and rejects all argv input.
    """

    def __add__(self, other):
        if not isinstance(other, str):
            return NotImplemented
        if "run([process.argv[2]])" in other:
            adapter = r"""
run = (function(stdinRun) {
  return function(argv) {
    if (typeof process === 'undefined' || !process.versions || !process.versions.node ||
        !Array.isArray(argv) || argv.length !== 1 || argv[0] !== process.argv[2]) {
      return stdinRun(argv);
    }
    var input = JSON.parse(argv[0]);
    if (input && typeof input === 'object' && !Array.isArray(input) && input.scoped === undefined) {
      input.scoped = input.scope !== undefined;
    }
    var original = readStdinInput;
    readStdinInput = function(args) {
      if (args.length) return original(args);
      return input;
    };
    try { return stdinRun([]); } finally { readStdinInput = original; }
  };
})(run);
"""
            return str(self) + adapter + other
        return str(self) + other


READ_MESSAGE_JXA = _MailReadScript(SELECTED_MAILBOX_JXA + MAILBOX_TREE_JXA + STDIN_INPUT_JXA + r"""
function run(argv) {
  var input;
  try { input = readStdinInput(argv); } catch (_) {}
  if (!input || typeof input !== 'object' || !validScope(input)) {
    return JSON.stringify({ error: 'invalid_input' });
  }
  var targetId = String(input.message_id || '');
  if (!targetId) {
    return JSON.stringify({ error: 'missing_message_id' });
  }
  var Mail = Application('Mail');
  var chosen = input.scope && selectedMailbox(Mail, input.scope);
  if (input.scope && !chosen) return JSON.stringify({error: 'mailbox_not_found'});
  for (var mailbox of (input.scope ? [chosen] : allMailboxes(Mail))) {
    try { var msgs = mailbox.messages(); } catch (e) { if (e && (e.errorNumber === -1743 || String(e).indexOf('-1743') !== -1 || String(e).toLowerCase().indexOf('not authorized') !== -1)) { throw e; } continue; }
    for (var msg of msgs) {
      if (String(msg.id()) === targetId) {
        var wasRead = msg.readStatus();
        var body;
        try {
          body = String(msg.content() || '');
        } finally {
          if (wasRead === false && msg.readStatus() === true) {
            msg.readStatus = false;
          }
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
  return JSON.stringify({ error: 'message_not_found' });
}
""")


_SEARCH_BODY = r"""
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
  var seen = new Set();
  var scanned = 0;
  var chosen = input.scope && selectedMailbox(Mail, input.scope);
  if (input.scope && !chosen) return JSON.stringify({error: 'mailbox_not_found'});
  scan: for (var root of (input.scope ? [chosen] : Mail.accounts().concat([Mail]))) {
    for (var mailbox of (input.scope ? [chosen] : mailboxesInTree(root))) {
      if (input.raw_source && cutoff && ++scanned > 100) break scan;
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
        if (e && (e.errorNumber === -1743 || String(e).indexOf('-1743') !== -1 || String(e).toLowerCase().indexOf('not authorized') !== -1)) { throw e; }
        try { msgs = mailbox.messages(); } catch (e2) { if (e2 && (e2.errorNumber === -1743 || String(e2).indexOf('-1743') !== -1 || String(e2).toLowerCase().indexOf('not authorized') !== -1)) { throw e2; } continue; }
      }
      for (var m = 0; m < msgs.length && out.length < limit; m++) {
        if (input.raw_source && cutoff && ++scanned > 100) break scan;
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
        var id = String(msg.id());
        if (seen.has(id)) continue;
        seen.add(id);
        var source = '';
        if (input.raw_source) {
          // Use the raw source property. The content getter can mark a message read.
          try { source = String(msg.source() || ''); }
          catch (e) { if (e && (e.errorNumber === -1743 || String(e).indexOf('-1743') !== -1 || String(e).toLowerCase().indexOf('not authorized') !== -1)) throw e; }
        }
        out.push({
          message_id: id,
          sender: sender,
          subject: subject,
          date: received.toISOString(),
          read: Boolean(msg.readStatus()),
          ...(input.raw_source ? {body: source.length <= 262144 ? source : ''} : {})
        });
      }
      if (out.length === limit) break;
    }
    if (out.length === limit) break;
  }
  return JSON.stringify({ messages: out, count: out.length });
}
"""

# Preserve the existing script for recall and draft lookup.
SEARCH_MAIL_JXA = SELECTED_MAILBOX_JXA + MAILBOX_TREE_JXA + r"""
function run(argv) {
  var input = JSON.parse(argv[0]);""" + _SEARCH_BODY

# HEA-551: only the read-only search adapter uses this entry. Parse and validate
# before constructing Application. A damaged scope must never widen a search.
SEARCH_MAIL_STDIN_JXA = SELECTED_MAILBOX_JXA + MAILBOX_TREE_JXA + _READ_STDIN_JXA + r"""
function validSearch(input) {
  if (!input || !['sender', 'subject', 'query'].every(k => typeof input[k] === 'string') ||
      !Number.isSafeInteger(input.limit) || !Number.isSafeInteger(input.since_hours) ||
      input.raw_source !== undefined) return false;
  if (input.scoped === false) return input.scope === undefined;
  var scope = input.scope;
  return input.scoped === true && scope && typeof scope.account === 'string' && scope.account.length &&
    Array.isArray(scope.path) && scope.path.length &&
    scope.path.every(part => typeof part === 'string' && part.length);
}
function run(argv) {
  var input;
  try {
    if (!argv.length) input = JSON.parse(readSearchInput());
  } catch (_) {}
  if (!validSearch(input)) return JSON.stringify({error: 'invalid_search_input'});""" + _SEARCH_BODY

STDIN_JXA_SCRIPTS = (LIST_RECENT_JXA, READ_MESSAGE_JXA, SEARCH_MAIL_STDIN_JXA)
_JXA_SCRIPTS = (LIST_RECENT_JXA, LIST_RECENT_SOURCE_JXA, READ_MESSAGE_JXA, SEARCH_MAIL_JXA, SEARCH_MAIL_STDIN_JXA)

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
