"""Optional: the check calls Foundry as its own Microsoft Entra agent identity, not as the app.

Off unless AGENT_ID_SIDECAR_URL and CHECK_AGENT_ID are both set; then the model clients take their
token from the Microsoft Entra SDK for Agent ID (the Auth SDK sidecar, image
mcr.microsoft.com/entra-sdk/auth-sidecar) running as a second container in the same replica.
Without them the clients use DefaultAzureCredential, which in Azure is the app's managed identity.

The sidecar signs in as an agent identity blueprint, with the app's user-assigned managed identity
as the blueprint's federated credential, so there is no secret. The gateway asks it on loopback for
an app-only header for the agent (`AgentIdentity`) and the downstream API profile `foundry`
(scope https://cognitiveservices.azure.com/.default):

    GET http://127.0.0.1:5000/AuthorizationHeaderUnauthenticated/foundry?AgentIdentity=<agent client ID>

The token names the agent (`azp`, `oid`) and its blueprint (`xms_par_app_azp`), so Foundry's logs
and the Entra sign-in log show which agent called. The agent identity needs its own Azure role on
the Foundry resource (Cognitive Services User); the app's managed identity then needs none there.
docs/agent-identity.md has the setup.

- Loopback only: any other sidecar host is refused at start, and the sidecar listens on 127.0.0.1.
- A failure raises AgentTokenUnavailable. The model client turns it into ModelUnavailable, so the
  gateway answers 451 and Exchange retries: an email is never checked or sent without the agent.
- One span per sidecar request, `agent_token foundry`, with the agent's ID and name and the outcome;
  never the token.
"""
from __future__ import annotations

import base64
import contextlib
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import NamedTuple

# Set by gateway/telemetry.py when telemetry is on: a context manager per sidecar request.
trace_token = None

LOOPBACK = ("localhost", "127.0.0.1", "::1")
API = "foundry"


class AgentTokenUnavailable(RuntimeError):
    """The sidecar gave no token for the agent. The check must not go ahead without it."""


class AccessToken(NamedTuple):
    token: str
    expires_on: int


def _exp(token: str) -> int:
    """The token's expiry, read without verifying: only the time is needed here; Foundry verifies."""
    try:
        payload = token.split(".")[1]
        return int(json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["exp"])
    except (IndexError, KeyError, TypeError, ValueError):
        return int(time.time()) + 60   # unreadable: ask again in a minute


class SidecarCredential:
    """An Azure credential (get_token) backed by the Auth SDK sidecar, for one agent identity."""

    def __init__(self, sidecar_url: str, agent_id: str, agent_name: str = "check-agent",
                 api: str = API, timeout: float = 5.0, opener=None):
        host = urllib.parse.urlsplit(sidecar_url).hostname or ""
        if host not in LOOPBACK:
            raise SystemExit("AGENT_ID_SIDECAR_URL must be a loopback address (the sidecar in the same replica)")
        if not agent_id:
            raise SystemExit("CHECK_AGENT_ID is empty")
        self.url = sidecar_url.rstrip("/")
        self.agent_id, self.agent_name, self.api, self.timeout = agent_id, agent_name, api, timeout
        self._open = opener or urllib.request.urlopen
        self._lock = threading.Lock()

    def get_token(self, *scopes, **kwargs) -> AccessToken:
        # The scope is fixed by the sidecar's downstream API profile; the caller's is the same one.
        with self._lock:
            token = self._fetch()
            return AccessToken(token, _exp(token))

    def _span(self):
        if trace_token is None:
            return contextlib.nullcontext(None)
        return trace_token(self.api, self.agent_id, self.agent_name)

    def _fetch(self) -> str:
        q = urllib.parse.urlencode({"AgentIdentity": self.agent_id})
        url = f"{self.url}/AuthorizationHeaderUnauthenticated/{self.api}?{q}"
        with self._span() as sp:
            try:
                with self._open(urllib.request.Request(url), timeout=self.timeout) as r:   # noqa: S310 (loopback, checked above)
                    status, body = r.status, json.loads(r.read())
            except urllib.error.HTTPError as e:
                if sp is not None:
                    sp.status(e.code)
                    sp.error(f"sidecar_{e.code}")
                raise AgentTokenUnavailable(f"sidecar answered {e.code}") from None
            except (OSError, ValueError) as e:
                if sp is not None:
                    sp.error(type(e).__name__)
                raise AgentTokenUnavailable(type(e).__name__) from None
            if sp is not None:
                sp.status(status)
            header = body.get("authorizationHeader") if isinstance(body, dict) else None
            if not (isinstance(header, str) and header.lower().startswith("bearer ") and len(header) > 7):
                if sp is not None:
                    sp.error("no_authorization_header")
                raise AgentTokenUnavailable("no authorizationHeader in the sidecar's answer")
            return header[7:].strip()


def credential_from_env():
    """The agent's credential when both settings are there; None (the app's own credential) when neither is."""
    url = os.environ.get("AGENT_ID_SIDECAR_URL", "").strip()
    agent = os.environ.get("CHECK_AGENT_ID", "").strip()
    if not url and not agent:
        return None
    if not (url and agent):
        raise SystemExit("set both AGENT_ID_SIDECAR_URL and CHECK_AGENT_ID, or neither")
    return SidecarCredential(url, agent, os.environ.get("CHECK_AGENT_NAME", "check-agent"),
                             timeout=float(os.environ.get("AGENT_ID_TIMEOUT", "5")))
