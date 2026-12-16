#!/usr/bin/env python3
"""Time the draft lookup on macOS with Node and an entirely synthetic mailbox.

From the repository root, run with python3 and redirect stdout to retain the
JSON timing record. The script exits nonzero on an incorrect result or if a
lookup takes 10 seconds or longer.
"""

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "hearth-nb" / "src"))

from hearth_nb.mail.draft_jxa import SAVE_DRAFT_JXA  # noqa: E402


def main() -> int:
    lookup = SAVE_DRAFT_JXA.split("function squash(", 1)[0]
    fixture = """
const messageCount = 2000;
let idReads = 0;
let filteredLookups = 0;
const rows = Array.from({ length: messageCount }, (_, index) => ({
  key: index + 1,
  id() { idReads++; return this.key; }
}));
function mailbox(name, messages) {
  messages.whose = ({ id }) => () => {
    filteredLookups++;
    return messages.filter(message => message.key === id);
  };
  return { name: () => name, messages };
}
const archive = mailbox('Archive', [{ key: messageCount + 1 }]);
const inbox = mailbox('INBOX', rows);
const fakeMail = {
  inbox: () => inbox,
  accounts: () => [{ mailboxes: () => [archive, inbox] }]
};
const cases = [
  [String(messageCount), rows[messageCount - 1]],
  [String(messageCount + 1), archive.messages[0]],
  [String(messageCount + 2), null],
];
let matchCount = 0;
let maxElapsedMs = 0;
for (const [id, expected] of cases) {
  const start = performance.now();
  const found = findMessage(fakeMail, id);
  maxElapsedMs = Math.max(maxElapsedMs, performance.now() - start);
  if (found === expected) matchCount++;
}
console.log(JSON.stringify({
  message_count: messageCount,
  lookup_count: cases.length,
  expected_result_count: matchCount,
  filtered_lookup_count: filteredLookups,
  message_id_read_count: idReads,
  max_elapsed_ms: maxElapsedMs
}));
if (matchCount !== cases.length || filteredLookups !== 5 || idReads !== 0 ||
    maxElapsedMs >= 10000) {
  process.exitCode = 1;
}
"""
    return subprocess.run(["node", "-"], input=lookup + fixture, text=True, check=False).returncode


if __name__ == "__main__":
    sys.exit(main())
