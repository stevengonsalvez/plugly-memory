"""The remote (slice 4b, part one): which addresses are accepted, and how git is allowed to reach them.

A network remote is ssh://[user@]host[:port]/path, user@host:path or https://host/path, with no credentials in it.
A local path or a file:// URL is accepted only where the caller says so (tests and the local hub). Anything else is
refused before any process starts, and a refusal never repeats the address. git is told to use exactly the one protocol
of the remote, no redirect, no credential helper, no prompt, and for ssh only this machine's own key (IdentitiesOnly,
BatchMode, no agent, no user ssh config). The user's global git config is never read (outbox._git_env).
"""

from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from reflect_kb.outbox import OutboxError, RemoteRefused, git

_SCP = re.compile(r"([A-Za-z0-9._-]+)@([A-Za-z0-9][A-Za-z0-9.-]*):([^\s/:-][^\s]*)")
_USER = re.compile(r"[A-Za-z0-9._][A-Za-z0-9._-]*")
_HOST = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]*")
_REFUSED = "that remote address is not allowed: use ssh://host/path, user@host:path or https://host/path, without credentials"


@dataclass(frozen=True)
class Remote:
    kind: str                                   # "ssh", "https" or "file"
    spec: str                                   # as given and accepted; never shown or logged

    @property
    def network(self) -> bool:
        return self.kind != "file"


def parse_remote(spec: str, *, allow_local: bool = False) -> Remote:
    """The Remote for an address, or RemoteRefused (whose text never holds the address)."""
    text = spec.strip() if isinstance(spec, str) else ""
    if not text or text != spec or text.startswith("-") or "::" in text or any(c.isspace() or ord(c) < 32 or c in "\\\x7f" for c in text):
        raise RemoteRefused(_REFUSED)
    if text.lower().startswith("file://") or text.startswith("/"):
        url = urlparse(text)
        if allow_local and (not text.lower().startswith("file://") or (url.netloc in ("", "localhost") and not url.query and not url.fragment)):
            return Remote("file", text)
        raise RemoteRefused(_REFUSED)
    if _SCP.fullmatch(text) and "?" not in text and "#" not in text:
        return Remote("ssh", text)
    try:
        url = urlparse(text)
        port = url.port
    except ValueError:
        raise RemoteRefused(_REFUSED) from None
    if url.query or url.fragment or url.params or not url.hostname or not _HOST.fullmatch(url.hostname) or not url.path.strip("/"):
        raise RemoteRefused(_REFUSED)
    if url.scheme == "ssh" and url.password is None and (url.username is None or _USER.fullmatch(url.username)):
        return Remote("ssh", text)
    if url.scheme == "https" and url.username is None and url.password is None and (port is None or 0 < port < 65536):
        return Remote("https", text)
    raise RemoteRefused(_REFUSED)


def transport(remote: Remote, key: Path | None) -> tuple[tuple[str, ...], dict[str, str]]:
    """(git -c settings, environment) for one fetch or push to this remote."""
    extra = ("-c", "protocol.allow=never", "-c", f"protocol.{remote.kind}.allow=always", "-c", "http.followRedirects=false",
             "-c", "credential.helper=", "-c", "core.askPass=")
    env = {"GIT_ALLOW_PROTOCOL": remote.kind, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "false", "SSH_ASKPASS": "false",
           "LC_ALL": "C", "LANGUAGE": ""}                 # untranslated errors: outbox_sync.no_answer reads them
    if remote.kind == "ssh":
        if key is None:
            raise RemoteRefused("this machine has no signing key to reach an ssh remote with")
        env["GIT_SSH_COMMAND"] = ("ssh -F " + os.devnull + " -i " + shlex.quote(str(key))
                                  + " -o IdentitiesOnly=yes -o BatchMode=yes -o IdentityAgent=none")
    return extra, env


_FORBIDDEN_CONFIG = re.compile(r"url\..*|include.*|core\.sshcommand|http\..*|remote\..*", re.IGNORECASE)


def check_repo_config(repo: Path) -> None:
    """Refuse a transfer when the outbox's own git config could send it somewhere else or run something: url rewrites
    (insteadOf, pushInsteadOf), includes, a custom ssh command, a proxy, or a remote of its own. The proxy variables of
    the environment are left alone (a company proxy needs them) and https and ssh check the other side themselves."""
    keys = [k.partition("\n")[0] for k in git(repo, "config", "--local", "-z", "--list", check=False).stdout.split("\0") if k]
    if any(_FORBIDDEN_CONFIG.fullmatch(k) for k in keys):
        raise OutboxError("the outbox's git config rewrites or redirects transfers: remove those entries by hand")
