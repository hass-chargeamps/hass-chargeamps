"""DataUpdateCoordinator for Chargeamps integration."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .client import (
    ChargeAmpsClient,
    ChargePoint,
)
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


class ChargeAmpsDataUpdateCoordinator(DataUpdateCoordinator):
    """Class to manage fetching Chargeamps data."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: ChargeAmpsClient,
        update_interval: timedelta,
        chargepoint_ids: list[str] | None = None,
    ) -> None:
        """Initialize."""
        self.client = client
        self._chargepoint_ids = chargepoint_ids or []
        self._completed_energy_baseline: dict[str, float] = {}
        self._completed_session_ids: dict[str, set[int]] = {}
        self._consecutive_failures = 0
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=update_interval,
        )
        self.data: dict[str, Any] = {
            "available_chargepoints": {},
            "chargepoints": {},
            "status": {},
            "settings": {},
            "connector_settings": {},
            "total_energy": {},
        }

    # A single failed request to the Charge Amps cloud API (timeouts, 5xx,
    # truncated payloads) should not mark every entity unavailable. Retry once,
    # then keep serving the last good data for a limited number of polls.
    MAX_STALE_FAILURES = 10
    RETRY_DELAY = 5

    async def _async_update_data(self) -> dict[str, Any]:
        """Update data, tolerating transient API failures."""
        try:
            data = await self._async_fetch_data()
        except UpdateFailed as first_error:
            _LOGGER.debug("Chargeamps poll failed, retrying in %ss: %s", self.RETRY_DELAY, first_error)
            await asyncio.sleep(self.RETRY_DELAY)
            try:
                data = await self._async_fetch_data()
            except UpdateFailed as error:
                self._consecutive_failures += 1
                if self.data and self.data.get("chargepoints") and self._consecutive_failures <= self.MAX_STALE_FAILURES:
                    _LOGGER.warning(
                        "Chargeamps API error (%s/%s in a row), keeping last data: %s",
                        self._consecutive_failures,
                        self.MAX_STALE_FAILURES,
                        error,
                    )
                    return self.data
                raise
        self._consecutive_failures = 0
        return data

    async def _async_fetch_data(self) -> dict[str, Any]:
        """Update data via library."""
        try:
            all_chargepoints = await self.client.get_chargepoints()
            chargepoints = (
                [cp for cp in all_chargepoints if cp.id in self._chargepoint_ids] if self._chargepoint_ids else all_chargepoints
            )
            data: dict[str, Any] = {
                # Every reachable chargepoint, so the options flow can still offer the ones
                # currently filtered out; "chargepoints" holds only those actually polled.
                "available_chargepoints": {cp.id: cp for cp in all_chargepoints},
                "chargepoints": {cp.id: cp for cp in chargepoints},
                "status": {},
                "settings": {},
                "connector_settings": {},
                "total_energy": {},
            }
            # Session baselines are committed only after the whole fetch succeeds, so a
            # sibling task left running by a failed attempt cannot overwrite them later.
            baselines: dict[str, float] = {}
            session_ids: dict[str, set[int]] = {}

            async def fetch_cp_data(cp: ChargePoint):
                """Fetch all data for a single charge point in parallel."""
                status_task = self.client.get_chargepoint_status(cp.id)
                settings_task = self.client.get_chargepoint_settings(cp.id)
                sessions_task = self.client.get_all_chargingsessions(cp.id)

                status, settings, sessions = await asyncio.gather(status_task, settings_task, sessions_task)

                data["status"][cp.id] = status
                data["settings"][cp.id] = settings

                # Fetch connector settings in parallel
                conn_settings_tasks = [
                    self.client.get_chargepoint_connector_settings(cp.id, conn.connector_id) for conn in cp.connectors
                ]
                conn_settings_results = await asyncio.gather(*conn_settings_tasks)
                for i, conn in enumerate(cp.connectors):
                    data["connector_settings"][(cp.id, conn.connector_id)] = conn_settings_results[i]

                # Compute cumulative energy: all completed sessions + any active session not yet recorded
                completed_ids = {s.id for s in sessions if s.end_time is not None}
                completed_total = sum((s.total_consumption_kwh or 0.0) for s in sessions if s.end_time is not None)
                baselines[cp.id] = completed_total
                session_ids[cp.id] = completed_ids

                active_total = sum(
                    (cs.total_consumption_kwh or 0.0) for cs in status.connector_statuses if cs.session_id not in completed_ids
                )
                data["total_energy"][cp.id] = round(completed_total + active_total, 2)

            # Process all charge points in parallel
            await asyncio.gather(*(fetch_cp_data(cp) for cp in chargepoints))

            self._completed_energy_baseline.update(baselines)
            self._completed_session_ids.update(session_ids)
            return data
        except Exception as error:
            _LOGGER.debug("Error updating Chargeamps data", exc_info=True)
            raise UpdateFailed(f"Error communicating with API: {error}") from error

    def sync_total_energy_from_status(self, chargepoint_id: str) -> None:
        """Update total energy from live connector statuses between polls (webhook real-time updates)."""
        if chargepoint_id not in self._completed_energy_baseline:
            return
        status = self.data["status"].get(chargepoint_id)
        if not status:
            return
        baseline = self._completed_energy_baseline[chargepoint_id]
        completed_ids = self._completed_session_ids.get(chargepoint_id, set())
        active_total = round(
            sum((cs.total_consumption_kwh or 0.0) for cs in status.connector_statuses if cs.session_id not in completed_ids),
            2,
        )
        self.data["total_energy"][chargepoint_id] = round(baseline + active_total, 2)

    async def recalculate_total_energy(self, charge_point_id: str) -> float:
        """Recompute total energy from the full session history in the Charge Amps API."""
        sessions = await self.client.get_all_chargingsessions(charge_point_id)
        completed_ids = {s.id for s in sessions if s.end_time is not None}
        completed_total = sum((s.total_consumption_kwh or 0.0) for s in sessions if s.end_time is not None)
        self._completed_energy_baseline[charge_point_id] = completed_total
        self._completed_session_ids[charge_point_id] = completed_ids

        active_total = 0.0
        status = self.data["status"].get(charge_point_id)
        if status:
            active_total = sum(
                (cs.total_consumption_kwh or 0.0) for cs in status.connector_statuses if cs.session_id not in completed_ids
            )

        total = round(completed_total + active_total, 2)
        self.data["total_energy"][charge_point_id] = total
        self.async_set_updated_data(self.data)
        _LOGGER.info("Recalculated total energy for %s: %.2f kWh", charge_point_id, total)
        return total
