#!/usr/bin/env python3
r"""Recognize Dependabot bot author identities in policy checks.

The pr-policy CI job exempts bot-authored pull requests from human attestation
checks (``Closes #N`` in the PR body and DCO ``Signed-off-by`` trailers). GitHub
moved the Dependabot app actor from the classic ``dependabot[bot]`` login to
the app identity ``app/dependabot``. Both are recognized here, in one place,
for the pull_request and merge_group evaluations.

The check is a pure login comparison. It never grants human attestation: a
login outside this set is treated as a human contributor, and the caller must
not bypass a human check for a recognized bot identity.

Usage:
    # Recognize the login as an argument
    python3 hephaestus/ci/bot_identity.py app/dependabot
    # Or read the login from stdin (the workflow pipes the resolved value)
    python3 hephaestus/ci/bot_identity.py -

Exit 0 when the login is a recognized Dependabot bot identity; exit 1
otherwise. A help or usage error exits 2 and is never treated as a recognized
identity, so callers that gate human checks on exit 0 fail closed. The process
is silent on the success path so the workflow can use it as a quiet guard.
"""

from __future__ import annotations

import sys

DEPENDABOT_BOT_LOGINS = frozenset({"dependabot[bot]", "app/dependabot"})

EXIT_RECOGNIZED = 0
EXIT_NOT_RECOGNIZED = 1
EXIT_USAGE = 2


def is_dependabot_bot_login(login: object) -> bool:
    """Return True when *login* identifies a recognized Dependabot bot.

    Args:
        login: Candidate author login. Non-string values are never bots.

    Returns:
        ``True`` when *login* is a recognized Dependabot bot identity,
        otherwise ``False``.

    """
    if not isinstance(login, str):
        return False
    return login.strip() in DEPENDABOT_BOT_LOGINS


def main(argv: list[str] | None = None) -> int:
    """Exit 0 when stdin or the first argument is a recognized bot identity.

    Args:
        argv: Optional argument list (defaults to ``sys.argv[1:]``).

    Returns:
        ``0`` when the value names a recognized Dependabot bot identity,
        ``1`` when it does not, ``2`` for a help or usage error.

    """
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] in ("--help", "-h"):
        print(__doc__)
        return EXIT_USAGE
    login = args[0] if args and args[0] != "-" else sys.stdin.read().strip()
    return EXIT_RECOGNIZED if is_dependabot_bot_login(login) else EXIT_NOT_RECOGNIZED


if __name__ == "__main__":
    sys.exit(main())
