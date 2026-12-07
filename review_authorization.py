"""Authorize review actions using the current Streamlit OIDC session.

Only server configuration supplies the allowlist. Caller-provided names are
never credentials. In-process code and the Streamlit server are trusted.
"""
import json
import os


LOCAL_REVIEWER_ENV = 'LEDGERLENS_LOCAL_REVIEWER'
LOCAL_REVIEWER_ACTOR = 'local:reviewer'


class ReviewAuthorizationError(ValueError):
    """The session is not authorized to make a review decision."""


def oidc_configured():
    if os.environ.get('LEDGERLENS_REVIEWERS', '').strip():
        return True
    try:
        from server_config import _settings
        return bool(_settings().get('auth'))
    except Exception:
        return False


def local_reviewer_enabled():
    return os.environ.get(LOCAL_REVIEWER_ENV) == '1' and not oidc_configured()


def _session_claims():
    import streamlit as st
    user = st.user
    if not getattr(user, 'is_logged_in', False):
        return None
    return {'iss': getattr(user, 'iss', None), 'sub': getattr(user, 'sub', None)}


def require_reviewer():
    """Return an issuer-qualified subject from an authorized OIDC session or explicit local mode."""
    if local_reviewer_enabled():
        return LOCAL_REVIEWER_ACTOR
    try:
        allowed = json.loads(os.environ.get('LEDGERLENS_REVIEWERS', '[]'))
        if not isinstance(allowed, list) or any(not isinstance(x, dict) or set(x) != {'iss','sub'} or
                any(not isinstance(x[k],str) or not x[k].strip() for k in ('iss','sub')) for x in allowed):
            raise ValueError('Invalid reviewer allowlist')
        claims = _session_claims()
        if (not isinstance(claims, dict) or any(not isinstance(claims.get(k),str) or not claims[k].strip() for k in ('iss','sub'))
                or {'iss':claims['iss'], 'sub':claims['sub']} not in allowed):
            raise ValueError('Unauthorized reviewer')
        return 'oidc:' + json.dumps({'iss':claims['iss'], 'sub':claims['sub']}, sort_keys=True, separators=(',',':'))
    except Exception as exc:
        raise ReviewAuthorizationError('An authorized signed-in reviewer is required.') from exc
