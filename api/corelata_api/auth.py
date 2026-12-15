"""Spec §10.1 auth: `none` (anyone who reaches the API) or `trusted_header` (a reverse proxy
authenticates people and passes the user name in a header). Copied from Coglossa."""

from typing import Annotated

from fastapi import Depends, HTTPException, Request

from corelata_api.context import get_context


def header_text(value: str) -> str | None:
    """A header value as the UTF-8 a proxy sends: Starlette decodes header bytes as latin-1.
    None when the bytes are not UTF-8."""
    try:
        return value.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return None


def header_user(value: str | None) -> str:
    """The user name in the trusted header's value; empty when there is none. Bytes that are
    not UTF-8 are kept as latin-1."""
    user = value or ""
    return (header_text(user) or user).strip()


def current_user(request: Request) -> str | None:
    auth = get_context(request).cfg.auth
    if auth.mode == "none":
        return None
    user = header_user(request.headers.get(auth.header))
    if not user:
        raise HTTPException(
            status_code=401,
            detail=f"missing {auth.header} header: sign in through the proxy in front of Corelata",
        )
    return user


User = Annotated[str | None, Depends(current_user)]
