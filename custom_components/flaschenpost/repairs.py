"""Repair flows for Flaschenpost Cloudflare login challenges."""

from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.components.repairs import RepairsFlow
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import selector
from homeassistant.helpers.storage import Store

from .api import (
    FlaschenpostApiClient,
    FlaschenpostAuthError,
    FlaschenpostCloudflareError,
    FlaschenpostError,
)
from .auth_helper import (
    async_register_auth_helper_views,
    build_auth_helper_command,
    consume_auth_callback_session,
    create_auth_callback_session,
    get_auth_callback_session,
)
from .const import (
    AUTH_STORAGE_KEY_PREFIX,
    AUTH_STORAGE_VERSION,
    CONF_EMAIL,
    CONF_PASSWORD,
    DOMAIN,
    FLASCHENPOST_LOGIN_URL,
    ISSUE_CLOUDFLARE_LOGIN_REQUIRED,
)
from .coordinator import async_clear_cloudflare_repair_issue

_LOGGER = logging.getLogger(__name__)


class FlaschenpostCloudflareRepairFlow(RepairsFlow):
    """Repair flow allowing automatic browser login capture or manual token paste."""

    def __init__(self, entry_id: str, data: dict[str, Any] | None = None) -> None:
        """Initialize the repair flow."""
        super().__init__()
        self._entry_id = entry_id
        self._data = data or {}
        self._callback_token: str | None = None

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Guide the user to run the automatic browser login helper or paste credentials."""
        entry = (
            self.hass.config_entries.async_get_entry(self._entry_id)
            if getattr(self.hass, "config_entries", None)
            else None
        )
        if entry is None:
            return self.async_abort(reason="entry_not_found")

        email = str(
            (getattr(entry, "data", None) or {}).get(CONF_EMAIL)
            or getattr(entry, "title", "")
            or "Flaschenpost"
        )
        async_register_auth_helper_views(self.hass)
        session = (
            get_auth_callback_session(self.hass, self._callback_token)
            if self._callback_token
            else None
        )
        if session is None:
            session = create_auth_callback_session(
                self.hass,
                mode="repair",
                entry_id=self._entry_id,
                email=email,
            )
            self._callback_token = session.token

        errors: dict[str, str] = {}

        if user_input is not None:
            domain_data = self.hass.data.get(DOMAIN)
            coord = (
                domain_data.get(self._entry_id)
                if isinstance(domain_data, dict)
                else None
            )

            if session.completed or (
                coord is not None
                and getattr(coord, "client", None) is not None
                and not getattr(coord.client, "login_blocked", True)
                and getattr(coord.client, "has_session_credentials", False)
                and not getattr(coord, "cloudflare_repair_required", False)
            ):
                consume_auth_callback_session(self.hass, session.token)
                return self.async_create_entry(data={})

            raw_input = str(user_input.get("token_input") or "").strip()
            if not raw_input:
                errors["base"] = "waiting_for_helper"
            else:
                temp_client: FlaschenpostApiClient | None = None
                if coord is not None and getattr(coord, "client", None) is not None:
                    client = coord.client
                else:
                    temp_client = FlaschenpostApiClient(
                        email=email,
                        password=str(
                            (getattr(entry, "data", None) or {}).get(CONF_PASSWORD)
                            or ""
                        ),
                    )
                    client = temp_client

                try:
                    await client.async_apply_manual_auth(raw_input)
                except ValueError:
                    errors["base"] = "invalid_token_format"
                except FlaschenpostCloudflareError:
                    errors["base"] = "cannot_connect"
                except FlaschenpostAuthError:
                    errors["base"] = "invalid_auth"
                except FlaschenpostError:
                    errors["base"] = "cannot_connect"
                except Exception:
                    _LOGGER.exception(
                        "Unexpected error during Flaschenpost manual repair"
                    )
                    errors["base"] = "unknown"
                else:
                    auth_store: Store[dict[str, Any]] = Store(
                        self.hass,
                        AUTH_STORAGE_VERSION,
                        f"{AUTH_STORAGE_KEY_PREFIX}_{self._entry_id}",
                    )
                    await auth_store.async_save(client.export_session_state())
                    async_clear_cloudflare_repair_issue(self.hass, self._entry_id)
                    consume_auth_callback_session(self.hass, session.token)
                    if coord is not None:
                        await coord.async_resume_after_repair()
                    elif hasattr(self.hass, "async_create_task") and hasattr(
                        self.hass.config_entries, "async_reload"
                    ):
                        self.hass.async_create_task(
                            self.hass.config_entries.async_reload(self._entry_id)
                        )
                    return self.async_create_entry(data={})
                finally:
                    if temp_client is not None:
                        await temp_client.async_close()

        helper_url, helper_command = build_auth_helper_command(self.hass, session)
        schema = vol.Schema(
            {
                vol.Optional("token_input", default=""): selector.TextSelector(
                    selector.TextSelectorConfig(multiline=True)
                )
            }
        )
        return self.async_show_form(
            step_id="init",
            data_schema=schema,
            description_placeholders={
                "email": email,
                "helper_command": helper_command,
                "helper_url": helper_url,
                "login_url": FLASCHENPOST_LOGIN_URL,
            },
            errors=errors,
        )


async def async_create_fix_flow(
    hass: HomeAssistant,
    issue_id: str,
    data: dict[str, Any] | None,
) -> RepairsFlow:
    """Create a repair flow for a Flaschenpost Cloudflare login issue."""
    entry_id = str((data or {}).get("entry_id") or "")
    prefix = f"{ISSUE_CLOUDFLARE_LOGIN_REQUIRED}_"
    if not entry_id and issue_id.startswith(prefix):
        entry_id = issue_id[len(prefix) :]
    return FlaschenpostCloudflareRepairFlow(entry_id=entry_id, data=data)
