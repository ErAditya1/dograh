import os
from typing import Any

import aiohttp
from fastapi import HTTPException


def _stack_setting(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise HTTPException(
            status_code=502, detail="Stack is not configured on this deployment."
        )
    return value


from loguru import logger


class StackAuthUserSearchError(Exception):
    """Raised when Stack Auth user search fails unexpectedly."""


class StackAuthSessionError(Exception):
    """Raised when Stack Auth cannot create an impersonation session."""


class StackAuth:
    def __init__(self):
        pass

    @property
    def project_id(self) -> str | None:
        try:
            from api.constants import STACK_AUTH_PROJECT_ID
            if STACK_AUTH_PROJECT_ID:
                return STACK_AUTH_PROJECT_ID
        except Exception:
            pass
        return (
            os.environ.get("STACK_AUTH_PROJECT_ID")
            or os.environ.get("NEXT_PUBLIC_HEXCLAVE_PROJECT_ID")
            or os.environ.get("HEXCLAVE_PROJECT_ID")
        )

    @property
    def secret_server_key(self) -> str | None:
        try:
            from api.constants import STACK_SECRET_SERVER_KEY
            if STACK_SECRET_SERVER_KEY:
                return STACK_SECRET_SERVER_KEY
        except Exception:
            pass
        return (
            os.environ.get("STACK_SECRET_SERVER_KEY")
            or os.environ.get("HEXCLAVE_SECRET_SERVER_KEY")
        )

    @property
    def api_url(self) -> str:
        val = None
        try:
            from api.constants import STACK_AUTH_API_URL
            val = STACK_AUTH_API_URL
        except Exception:
            pass
        if not val:
            val = (
                os.environ.get("STACK_AUTH_API_URL")
                or os.environ.get("NEXT_PUBLIC_HEXCLAVE_API_URL")
                or os.environ.get("HEXCLAVE_API_URL")
                or "https://api.stack-auth.com"
            )
        return (val or "https://api.stack-auth.com").rstrip("/")

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _strip_bearer(self, access_token: str | None) -> str | None:
        """Remove the leading "Bearer " prefix from the token if present."""
        if not access_token:
            return None
        if access_token.startswith("Bearer "):
            return access_token.split(" ", 1)[1]
        return access_token

    async def get_user(self, access_token: str):
        if not access_token:
            logger.debug("Stack Auth get_user called without access_token")
            return None

        access_token = self._strip_bearer(access_token)
        if not access_token:
            logger.debug("Stack Auth get_user access_token was empty after strip")
            return None

        url = f"{self.api_url}/api/v1/users/me"
        headers = {
            "x-stack-access-type": "server",
            "x-stack-project-id": self.project_id or "",
            "x-stack-secret-server-key": self.secret_server_key or "",
            "x-stack-access-token": access_token,
        }

        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, headers=headers) as response:
                    res_json = await response.json()
                    if response.status != 200:
                        logger.warning(
                            f"Stack Auth /api/v1/users/me returned {response.status}: {res_json}. "
                            f"(url={url}, project_id={self.project_id})"
                        )
                        return None
                    if res_json.get("is_restricted") or res_json.get("restricted_by_admin"):
                        return None
                    if "id" in res_json:
                        return res_json
                    logger.warning(f"Stack Auth response missing 'id': {res_json}")
                    return None
        except Exception as exc:
            logger.error(f"Error calling Stack Auth /api/v1/users/me: {exc}")
            return None

    async def impersonate(self, stack_user_id: str):
        url = f"{self.api_url}/api/v1/auth/sessions"
        headers = {
            "x-stack-access-type": "server",
            "x-stack-project-id": self.project_id,
            "x-stack-secret-server-key": self.secret_server_key,
        }

        data = {
            "user_id": stack_user_id,
            "expires_in_millis": 3600000,
            "is_impersonation": True,
        }

        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(url, headers=headers, json=data) as response:
                    if response.status >= 400:
                        raise StackAuthSessionError(
                            "Stack Auth session creation failed"
                        )

                    return await response.json()
        except (aiohttp.ClientError, ValueError) as exc:
            raise StackAuthSessionError("Stack Auth session creation failed") from exc

    async def find_users_by_email(self, email: str) -> list[dict[str, Any]]:
        """Return Stack Auth users whose primary email exactly matches."""
        normalized_email = email.strip().lower()
        url = f"{self.api_url}/api/v1/users"
        headers = {
            "x-stack-access-type": "server",
            "x-stack-project-id": self.project_id,
            "x-stack-secret-server-key": self.secret_server_key,
        }
        params = {
            "query": normalized_email,
            "limit": "10",
        }

        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(url, headers=headers, params=params) as response:
                    if response.status >= 400:
                        raise StackAuthUserSearchError("Stack Auth user search failed")

                    payload = await response.json()
        except (aiohttp.ClientError, ValueError) as exc:
            raise StackAuthUserSearchError("Stack Auth user search failed") from exc

        users = payload.get("items", []) if isinstance(payload, dict) else []
        if not isinstance(users, list):
            return []

        return [
            user
            for user in users
            if isinstance(user, dict)
            and self._stack_user_has_email(user, normalized_email)
        ]

    def _stack_user_has_email(self, user: dict[str, Any], email: str) -> bool:
        primary_email = user.get("primary_email")
        return isinstance(primary_email, str) and primary_email.lower() == email

    # ------------------------------------------------------------------
    # Team & user management helpers
    # ------------------------------------------------------------------

    async def workspace_request(
        self,
        method: str,
        path: str,
        body: dict | None,
        *,
        token: str | None,
        already_done: str | None = None,
    ) -> dict:
        """Use the caller's Stack permissions when a client access token is supplied."""
        headers = {"x-stack-project-id": self.project_id}
        if token:
            headers.update(
                {
                    "x-stack-access-type": "client",
                    "x-stack-publishable-client-key": _stack_setting(
                        "STACK_PUBLISHABLE_CLIENT_KEY"
                    ),
                    "x-stack-access-token": self._strip_bearer(token),
                }
            )
        else:
            headers.update(
                {
                    "x-stack-access-type": "server",
                    "x-stack-secret-server-key": self.secret_server_key,
                }
            )
        url = _stack_setting("STACK_AUTH_API_URL") + "/api/v1" + path
        try:
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=10)
            ) as session:
                async with session.request(
                    method, url, headers=headers, json=body, allow_redirects=False
                ) as response:
                    if 200 <= response.status < 300 and (
                        method == "DELETE" or response.status == 204
                    ):
                        return {}
                    try:
                        data = await response.json(content_type=None)
                    except ValueError:
                        data = None
                    if not isinstance(data, dict):
                        data = {}
                    if not 200 <= response.status < 300:
                        if already_done and data.get("code") == already_done:
                            return {}
                        raise HTTPException(
                            status_code=response.status
                            if response.status in (400, 401, 403, 404, 409, 429)
                            else 502,
                            detail=data.get("message")
                            or "Stack could not update the workspace.",
                        )
                    return data
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            raise HTTPException(
                status_code=502, detail="Could not reach Stack to update the workspace."
            ) from exc


stackauth = StackAuth()
