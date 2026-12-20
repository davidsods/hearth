# Monthly nanobot upgrade review (HEA-151)

On the first Monday of the month, review [nanobot releases](https://github.com/HKUDS/nanobot/releases)
and [upstream security advisories](https://github.com/HKUDS/nanobot/security/advisories).
Record the baseline and candidate versions and the changes that matter to
Hearth. Stay pinned by default. Do not change the production runtime.

## Isolated preflight

Use a disposable runner with a free loopback port 11434. For the current pin:

    bash scripts/nanobot-upgrade-check.sh 0.4.2

For a proposed upgrade, prepare a separate review branch with a matching pin
and reviewed, fully hashed dependencies. Save the baseline's lock outside
that worktree, then run:

    bash scripts/nanobot-upgrade-check.sh CANDIDATE /absolute/path/to/baseline.hashes.lock

The script checks the installed candidate, compares installed licenses, runs
the existing HEA-123 license and privacy-egress checks, and removes both
throwaway environments. CI runs the same script for the checked-in pin.
A preflight pass is not a model parity test or approval to upgrade.

## Compare before approval

1. Review the license diff and the unchanged HEA-123 gate results. A failing
   gate or an unreviewed license change blocks the upgrade.
2. On the Mac, run the four P0 datasets (default, v2, poisoned-history, and
   tool-call-accuracy) plus every reliability-* suite. Use five repeats at each
   version and both release-approved comparison models. Keep flags, seeds,
   and hardware fixed, and record the exact models.
3. Run three synthetic Telegram round trips on the reviewer's dedicated test
   bot. Record the bot and lane in Linear before using it. Never use the live bot.
4. Stay pinned if any mandatory gate fails, evidence is missing, or any
   candidate result drops by more than two percentage points versus the
   matching baseline. Record the results and decision. Any pin change is a
   separate reviewed PR. Do not weaken safety thresholds or rewrite baselines
   to make it pass.
