"""Local polling and lifecycle behavior for :class:`PecronMonitor`."""

from concurrent.futures import ThreadPoolExecutor
import logging
import threading
import time
from typing import Optional

from cloud_api import get_auth_key, get_device_properties_rest
from constants import (
    DEFAULT_CONTROLS,
    LOCAL_READ_TIMEOUT_DEFAULT,
    LOCAL_READ_TIMEOUT_OVERRIDES,
    MODEL_BEHAVIOR,
)
from protocol import build_ttlv_read

try:
    from local_transport import LocalTransport

    HAS_LOCAL = True
except ImportError:
    HAS_LOCAL = False

try:
    from ble_transport import BLETransport, HAS_BLE
except ImportError:
    HAS_BLE = False

log = logging.getLogger("pecron")

# Pecron devices drop idle local TCP sessions about 30 s after connect (PR #102).
# When polling faster than this threshold, keep the session open between cycles
# to avoid filling the device's small session table with rapid connect/close
# churn (issue #122). At slower cadences, close after each read so idle sockets
# do not sit in CLOSE_WAIT.
LOCAL_SESSION_REUSE_MAX_INTERVAL = 25.0


class MonitorPollingMixin:
    def _setup_local_transports(self):
        """Set up local TCP and BLE transports for devices with lan_ip/ble in config."""
        configured = {d.get("device_key"): d for d in self.config.get("devices", [])}

        # Auto-discovery: find devices on LAN if they have auth_key but missing/unreliable lan_ip
        devices_to_discover = []
        for dk, cfg in configured.items():
            if cfg.get("auth_key") and (not cfg.get("lan_ip") or cfg.get("auto_discover", False)):
                devices_to_discover.append({"device_key": dk, "auth_key": cfg["auth_key"]})

        if devices_to_discover and HAS_LOCAL:
            try:
                from lan_scan import discover_devices

                discovered = discover_devices(devices_to_discover, timeout=0.5)
                # Update configured IPs with discovered ones
                for dk, ip in discovered.items():
                    if dk in configured:
                        old_ip = configured[dk].get("lan_ip")
                        configured[dk]["lan_ip"] = ip
                        if old_ip != ip:
                            log.info("Updated %s IP: %s → %s", dk, old_ip or "(none)", ip)
            except Exception as e:
                log.warning("Auto-discovery failed: %s", e)

        if HAS_LOCAL:
            for device in self.devices:
                dk = device["device_key"]
                if dk in self.local_transports:
                    continue  # Already set up
                cfg = configured.get(dk, {})
                lan_ip = cfg.get("lan_ip")
                if not lan_ip:
                    continue
                try:
                    auth_key = cfg.get("auth_key")
                    if not auth_key:
                        if self.token_data:
                            log.info("Fetching auth key for %s...", dk)
                            auth_key = get_auth_key(
                                self.token_data["token"], self.region, device["product_key"], dk
                            )
                            log.info(
                                "Got auth key for %s (cache it in config.yaml as auth_key)", dk
                            )
                        else:
                            log.warning("No auth key for %s and no cloud token to fetch one", dk)
                            continue
                    self.local_transports[dk] = LocalTransport(
                        lan_ip,
                        auth_key,
                        device_key=dk,
                        controls=device.get("controls", DEFAULT_CONTROLS),
                        multi_packet_timeout=self._local_read_timeout(device),
                    )
                    log.info("Local transport configured for %s @ %s", dk, lan_ip)
                except Exception as e:
                    log.warning("Failed to set up local transport for %s: %s", dk, e)

        if not self.no_ble and HAS_BLE:
            for device in self.devices:
                dk = device["device_key"]
                if dk in self.ble_transports:
                    continue
                cfg = configured.get(dk, {})
                if cfg.get("ble") is False:
                    continue
                ble_addr = cfg.get("ble_address")
                ble_enabled = cfg.get("ble", False)
                if not ble_addr and not ble_enabled:
                    continue
                try:
                    auth_key = cfg.get("auth_key")
                    if not auth_key and dk in self.local_transports:
                        auth_key = self.local_transports[dk].auth_key_b64
                    if not auth_key and self.token_data:
                        log.info("Fetching auth key for %s (BLE)...", dk)
                        auth_key = get_auth_key(
                            self.token_data["token"], self.region, device["product_key"], dk
                        )
                    if auth_key:
                        self.ble_transports[dk] = BLETransport(
                            auth_key,
                            device_address=ble_addr,
                            device_key=dk,
                            controls=device.get("controls", DEFAULT_CONTROLS),
                        )
                        log.info(
                            "BLE transport configured for %s%s",
                            dk,
                            f" @ {ble_addr}" if ble_addr else " (will scan)",
                        )
                except Exception as e:
                    log.warning("Failed to set up BLE transport for %s: %s", dk, e)

    def _rediscover_device(self, device_key: str) -> bool:
        """Re-discover a single device on the LAN (triggered on connection failure).

        Args:
            device_key: Device key to re-discover

        Returns:
            True if device was found at a new IP, False otherwise
        """
        if not HAS_LOCAL:
            return False

        configured = {d.get("device_key"): d for d in self.config.get("devices", [])}
        cfg = configured.get(device_key)
        if not cfg or not cfg.get("auth_key"):
            return False

        # Skip re-discovery if lan_ip is explicitly configured (pinned IP)
        if cfg.get("lan_ip"):
            log.debug("Skipping re-discovery for %s (lan_ip is pinned in config)", device_key)
            return False

        log.info("Re-discovering device %s (connection lost)...", device_key)
        try:
            from lan_scan import discover_devices

            discovered = discover_devices(
                [{"device_key": device_key, "auth_key": cfg["auth_key"]}], timeout=0.5
            )

            if device_key in discovered:
                new_ip = discovered[device_key]
                old_ip = cfg.get("lan_ip")
                if new_ip != old_ip:
                    log.info(
                        "✅ Re-discovered %s at new IP: %s → %s",
                        device_key,
                        old_ip or "(none)",
                        new_ip,
                    )
                    # Update config and transport
                    cfg["lan_ip"] = new_ip
                    # Re-create transport with new IP
                    from local_transport import LocalTransport

                    rediscovered_device = self._find_device(device_key)
                    self.local_transports[device_key] = LocalTransport(
                        new_ip,
                        cfg["auth_key"],
                        device_key=device_key,
                        controls=rediscovered_device.get("controls", DEFAULT_CONTROLS),
                        multi_packet_timeout=self._local_read_timeout(rediscovered_device),
                    )
                    return True
                else:
                    log.debug("Device %s still at same IP %s", device_key, new_ip)
                    return False
            else:
                log.warning("Could not re-discover device %s", device_key)
                return False
        except Exception as e:
            log.warning("Re-discovery failed for %s: %s", device_key, e)
            return False

    def _local_session_lock(self, device_key: str):
        """Lock held for a whole local TCP session (connect, read or write,
        disconnect). Polls run on the main thread and HA commands on paho's
        thread, and both share one LocalTransport per device; without this a
        poll's disconnect could close the socket under a command's write.
        Re-entrant because rules fired while a poll processes data can send
        controls on the same thread."""
        locks = self.__dict__.setdefault("_local_session_locks", {})
        return locks.setdefault(device_key, threading.RLock())

    def _connect_local(self, device_key: str) -> bool:
        """Try to connect local transport for a device.

        The Pecron device closes the TCP socket after each response,
        so we reconnect fresh before every read — this is normal behavior.
        """
        lt = self.local_transports.get(device_key)
        if not lt:
            return False

        # E3800LFP connection cooldown: prevent hammering device during lockout
        # Only skip if the PREVIOUS attempt FAILED (not on every attempt)
        now = time.time()
        last_attempt = self._last_connect_attempt.get(device_key, 0)
        failure_count = self._local_connect_failures.get(device_key, 0)

        # Only apply cooldown if we had a recent failure
        if failure_count > 0 and now - last_attempt < 1.0:
            # Skip connection attempt if we failed less than 1 second ago
            log.debug(
                "Skipping connect for %s (cooldown: %.1fs since last failure)",
                device_key,
                now - last_attempt,
            )
            return False

        self._last_connect_attempt[device_key] = now

        try:
            connected = lt.connect()
            if connected:
                # Reset failure counter on successful connection
                self._local_connect_failures[device_key] = 0
            else:
                # Increment failure counter
                self._local_connect_failures[device_key] = (
                    self._local_connect_failures.get(device_key, 0) + 1
                )
            return connected
        except Exception as e:
            log.debug("Local connect failed for %s: %s", device_key, e)
            # Increment failure counter on exception
            self._local_connect_failures[device_key] = (
                self._local_connect_failures.get(device_key, 0) + 1
            )
            return False

    def _channel_id(self, device: dict) -> str:
        return f"qd{device['product_key']}{device['device_key']}"

    def _has_telemetry_fields(self, kv: dict) -> bool:
        """Check if data dict contains COMPLETE telemetry fields (not just settings).

        E3600/E3800 local TCP returns ONLY settings fields (14 fields like
        ac_output_voltage_io, ac_output_frequency_io, noastime_io, ac_switch_hm, etc.)
        but NO telemetry (battery_percentage, voltage, power, temperature).

        E3800 might return battery_percentage alone, but without voltage/power/temp,
        so we need to check for host_packet_data_jdb which contains the real telemetry.

        This method checks for key telemetry fields to determine if local data
        should be treated as primary or if we need to rely on MQTT cloud data.

        Args:
            kv: Data dict to check

        Returns:
            True if data contains COMPLETE telemetry fields, False if only settings
        """
        # host_packet_data_jdb is the most reliable indicator - it contains
        # voltage, temperature, and battery % in nested form
        # E1500LFP returns this with full data, E3600/E3800 do not
        if "host_packet_data_jdb" in kv:
            host_data = kv["host_packet_data_jdb"]
            if isinstance(host_data, dict) and host_data:
                # Check if it has actual voltage/temp data (not just empty dict)
                try:
                    has_voltage = float(host_data.get("host_packet_voltage", 0)) > 0
                except (ValueError, TypeError):
                    has_voltage = False
                has_temp = "host_packet_temp" in host_data
                if has_voltage or has_temp:
                    return True

        # Check for power data structures (E1500 has these, E3600/E3800 don't via local TCP)
        power_structures = [
            "ac_data_output_hm",
            "dc_data_output_hm",
            "ac_data_input_hm",
            "dc_data_input_hm",
        ]

        for field in power_structures:
            if field in kv:
                value = kv[field]
                if isinstance(value, dict) and value:
                    return True

        # Check for top-level power fields
        if kv.get("total_input_power", 0) > 0 or kv.get("total_output_power", 0) > 0:
            return True

        # battery_percentage alone is NOT enough (issue #84): E3600/E3800
        # settings-only payloads also include battery_percentage, so on its
        # own it can't distinguish "complete telemetry" from "just settings".
        # Require it alongside a flat temperature field (battery_temp etc.,
        # used by E300LFP/E3800-style flat payloads per SENSOR_FIELDS) as
        # corroborating evidence that a real telemetry packet arrived.
        battery_pct = kv.get("battery_percentage")
        has_flat_temp = any(
            field in kv for field in ("battery_temp", "charging_plate_temp", "inverter_temp")
        )
        if battery_pct is not None and has_flat_temp:
            try:
                if int(float(battery_pct)) >= 0:
                    return True
            except (ValueError, TypeError):
                pass

        return False

    def _find_device(self, device_key: str) -> dict:
        for d in self.devices:
            if d["device_key"] == device_key:
                return d
        return {}

    def _device_label(self, device_key: str) -> str:
        """Human-readable device identifier for logs (handles duplicate model names)."""
        device = self._find_device(device_key)
        name = device.get("device_name") or device.get("product_name") or ""
        if name and name != device_key:
            return f"{name} ({device_key})"
        return device_key

    def _is_local_only(self) -> bool:
        """Return True when no cloud telemetry fallback (MQTT or REST) is available."""
        return bool(self.offline_mode or (self.mqtt_client is None and not self.token_data))

    def _should_keep_local_session(self) -> bool:
        """Return True when polls are frequent enough to reuse an open TCP session."""
        poll_interval = self.config.get("poll_interval")
        if poll_interval is None:
            return False
        try:
            interval = float(poll_interval)
        except (TypeError, ValueError):
            return False
        return 0.0 <= interval < LOCAL_SESSION_REUSE_MAX_INTERVAL

    def _disconnect_local_transports(self):
        """Close any open local TCP sessions cleanly."""
        for dk, lt in list(self.local_transports.items()):
            with self._local_session_lock(dk):
                try:
                    lt.disconnect()
                except Exception:
                    pass

    def _open_local_session(self, device_key: str, local_only: bool, label: str):
        """Connect (and rediscover if eligible) a local TCP transport, logging failures."""
        lt = self.local_transports.get(device_key)
        if not lt:
            return None

        connected = self._connect_local(device_key)
        if not connected:
            # Connection failed — check if we should trigger re-discovery
            failure_count = self._local_connect_failures.get(device_key, 0)
            configured = {d.get("device_key"): d for d in self.config.get("devices", [])}
            cfg = configured.get(device_key)
            has_pinned_ip = cfg and cfg.get("lan_ip")

            if has_pinned_ip:
                # Pinned IP: skip re-discovery, fall through to cloud MQTT if available
                if local_only:
                    log.warning(
                        "Local TCP connection failed for %s (pinned IP, failure #%d)",
                        label,
                        failure_count,
                    )
                else:
                    log.debug(
                        "Local TCP connection failed for %s (pinned IP, failure #%d) — skipping to cloud",
                        device_key,
                        failure_count,
                    )
            elif failure_count >= 5:
                # Auto-discovered device with 5+ failures: try re-discovery
                log.debug(
                    "Local TCP connection failed for %s (%d consecutive failures), attempting re-discovery...",
                    device_key,
                    failure_count,
                )
                if self._rediscover_device(device_key):
                    # Re-discovered at new IP, try connecting again
                    lt = self.local_transports.get(device_key)  # Get updated transport
                    if lt:
                        connected = self._connect_local(device_key)
                if not connected and local_only:
                    log.warning(
                        "Local TCP connection failed for %s (%d consecutive failures)",
                        label,
                        failure_count,
                    )
            else:
                # Auto-discovered device with <5 failures: skip to cloud if available
                if local_only:
                    log.warning(
                        "Local TCP connection failed for %s (auto-discovered, failure #%d)",
                        label,
                        failure_count,
                    )
                else:
                    log.debug(
                        "Local TCP connection failed for %s (auto-discovered, failure #%d) — skipping to cloud",
                        device_key,
                        failure_count,
                    )

        return lt if (lt and connected and lt.connected) else None

    def _poll_local_tcp(self, device_key: str) -> Optional[dict]:
        """Run one isolated local TCP poll for a single device.

        When polling faster than the device's ~30 s idle session timeout, keeps
        the TCP session open across cycles and transparently reconnects once if
        the peer closed it between polls (issue #122). At slower cadences,
        closes the socket after each read to avoid leaving idle sockets in
        CLOSE_WAIT (PR #102).

        Safe to run concurrently across distinct devices because it only touches
        per-device transport/session state and leaves shared monitor state for
        the caller thread.
        """
        lt = self.local_transports.get(device_key)
        if not lt:
            return None

        local_only = self._is_local_only()
        label = self._device_label(device_key)
        keep_session = self._should_keep_local_session()

        with self._local_session_lock(device_key):
            reused_session = keep_session and bool(lt.connected)
            if not reused_session:
                lt = self._open_local_session(device_key, local_only, label)
                if not lt:
                    return None

            kv = None
            read_exc = None
            try:
                kv = lt.read_status()
            except Exception as e:
                read_exc = e

            # A reused socket may have expired between polls (#122). F5000LFP
            # can also handshake but return nothing on both same-session reads
            # (#129). Give it one fresh session, even with a custom device name.
            dropped = reused_session and (read_exc is not None or not lt.connected)
            if not kv and (dropped or self._find_device(device_key).get("product_key") == "p11vwW"):
                retry_started = time.monotonic()
                lt.disconnect()
                lt = self._open_local_session(device_key, local_only, label)
                if not lt:
                    log.debug("Local TCP reconnect failed for %s", label)
                    return None
                log.debug(
                    "Retrying local read for %s on fresh connection after %.2fs",
                    label,
                    time.monotonic() - retry_started,
                )
                read_exc = None
                try:
                    kv = lt.read_status()
                except Exception as e:
                    read_exc = e

            if read_exc is not None:
                log.warning("Local TCP read failed for %s: %s", label, read_exc)
                lt.disconnect()
                return None

            if kv:
                # Reset failure counter on successful read
                self._local_connect_failures[device_key] = 0
                if not keep_session or not lt.connected:
                    lt.disconnect()
                return kv

            if local_only:
                log.warning("Local TCP read returned no data for %s", label)
            else:
                log.debug("Local TCP read returned no data for %s", device_key)
            lt.disconnect()

        return None

    def _request_status(self, device_keys: Optional[set[str]] = None):
        # Clear local data tracking only for devices included in this request.
        # Targeted within-cycle retries must not discard other devices' source state.
        if device_keys is None:
            self._local_data_keys.clear()
        else:
            self._local_data_keys.difference_update(device_keys)

        target_devices = [
            device
            for device in self.devices
            if device_keys is None or device["device_key"] in device_keys
        ]

        # Poll multiple local-TCP devices concurrently so per-device connect and
        # read timeouts overlap instead of stacking sequentially (issue #118).
        # Merging, logging, HA publishing, rules, and MQTT publishes stay on the
        # caller thread in deterministic device order.
        parallel_tcp_keys = list(
            dict.fromkeys(
                device["device_key"]
                for device in target_devices
                if device["device_key"] in self.local_transports
                and device["device_key"] not in self.ble_transports
            )
        )
        tcp_prefetch: dict[str, Optional[dict]] = {}
        if len(parallel_tcp_keys) > 1:
            for dk in parallel_tcp_keys:
                self._local_session_lock(dk)
            with ThreadPoolExecutor(max_workers=min(len(parallel_tcp_keys), 8)) as pool:
                futures = {dk: pool.submit(self._poll_local_tcp, dk) for dk in parallel_tcp_keys}
                for dk, future in futures.items():
                    tcp_prefetch[dk] = future.result()

        for device in target_devices:
            dk = device["device_key"]

            # Priority: BLE → TCP/WiFi → Cloud MQTT → REST API

            # Try BLE first (no infrastructure needed)
            ble = self.ble_transports.get(dk)
            if ble:
                if not ble.connected:
                    try:
                        ble.connect()
                    except Exception as e:
                        log.debug("BLE connect failed for %s: %s", dk, e)
                if ble.connected:
                    try:
                        kv = ble.read_status()
                        if kv:
                            log.debug("Got status via BLE for %s", dk)
                            self._merge_device_data(dk, kv)

                            # Only mark as local data if it contains telemetry fields
                            has_telemetry = self._has_telemetry_fields(kv)
                            if has_telemetry:
                                self._local_data_keys.add(dk)  # Mark as local data
                                log.debug("BLE data contains telemetry for %s", dk)
                            else:
                                log.debug(
                                    "BLE data is settings-only for %s (telemetry from cloud)", dk
                                )

                            self._process_data(dk, kv, source="BLE")
                            continue
                    except Exception as e:
                        log.warning("BLE read failed for %s: %s", self._device_label(dk), e)

            # Try TCP/WiFi local transport (reuses open session on fast local
            # cadences; fresh session per poll when poll_interval >= 25 s)
            if dk in tcp_prefetch:
                kv = tcp_prefetch[dk]
            elif dk in self.local_transports:
                kv = self._poll_local_tcp(dk)
            else:
                kv = None

            if kv:
                log.debug("Got status via LOCAL TCP for %s", dk)
                self._merge_device_data(dk, kv)

                # Only mark as local data if it contains telemetry fields
                # E3600/E3800 local TCP returns ONLY settings (14 fields), no telemetry
                # We need to let MQTT cloud data be the primary source for these devices
                has_telemetry = self._has_telemetry_fields(kv)
                if has_telemetry:
                    self._local_data_keys.add(dk)  # Mark as local data
                    log.debug("Local TCP data contains telemetry for %s", dk)
                else:
                    log.debug(
                        "Local TCP data is settings-only for %s (telemetry from cloud)",
                        dk,
                    )

                self._process_data(dk, kv, source="LOCAL TCP")
                # DON'T continue — still need to publish MQTT read request
                # E3600/E3800 local TCP only returns settings, need cloud for telemetry

            # Always publish MQTT read request (even if local TCP connected)
            # E3600/E3800 local TCP only returns settings — we NEED cloud MQTT for telemetry
            if self.mqtt_client:
                cid = self._channel_id(device)
                pkt = build_ttlv_read(self._next_packet_id())
                topic = f"q/1/d/{cid}/bus"
                result = self.mqtt_client.publish(topic, pkt, qos=1)
                log.debug("Published TTLV read to %s (rc=%s, mid=%s)", topic, result.rc, result.mid)

            # If we haven't received MQTT data for this device yet, try REST API.
            # In rest_only mode there is no MQTT or local TCP, so we must re-fetch
            # every poll rather than only on the first time (fix from @brucehoult
            # in issue #14; otherwise --rest-only stops updating after cycle 1).
            if self.rest_only or dk not in self.latest_data:
                if self.token_data:  # Only available if not in offline mode
                    log.debug(
                        "Fetching status via REST API for %s (rest_only=%s, cached=%s)...",
                        dk,
                        self.rest_only,
                        dk in self.latest_data,
                    )
                    kv = get_device_properties_rest(
                        self.token_data["token"], self.region, device["product_key"], dk
                    )
                    if kv:
                        log.info("Got status via REST API for %s", dk)
                        self._merge_device_data(dk, kv)
                        self._process_data(dk, kv, source="REST API")

    def _continuous_local_retry_device_keys(self) -> set[str]:
        """Return local multi-packet devices eligible for within-cycle retries."""
        return {
            device["device_key"]
            for device in self.devices
            if device["device_key"] in self.local_transports
            and (device.get("device_name") or device.get("product_name") or "")
            in LOCAL_READ_TIMEOUT_OVERRIDES
        }

    def _request_status_with_local_retries(self, poll_interval: float) -> float:
        """Request one cycle, retrying incomplete local multi-packet devices.

        Returns the elapsed duration of the poll cycle so ``run`` waits only for
        the remaining interval rather than stacking a full interval on top of
        poll I/O and retries (issue #118).
        """
        eligible = self._continuous_local_retry_device_keys()
        cycle_started = time.monotonic()
        self._request_status()
        # Retry only when local TCP is the sole telemetry source (#88). With cloud
        # MQTT up, each retry also re-publishes a cloud read, and an E3800 whose
        # local session carries settings only never completes: five cloud reads
        # per cycle instead of one.
        if not eligible or self.mqtt_client is not None:
            return time.monotonic() - cycle_started

        incomplete = eligible.difference(self._local_data_keys)
        deadline = cycle_started + min(45.0, max(0.0, float(poll_interval)))

        while incomplete and self._running:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break

            time.sleep(min(10.0, remaining))
            self._request_status(device_keys=incomplete)
            incomplete.difference_update(self._local_data_keys)

        return time.monotonic() - cycle_started

    @staticmethod
    def _high_freq_effective(device: dict) -> bool:
        """Return False for models where high_frequency_reporting is a known no-op
        (issue #14: E3600LFP ignores the setting; don't waste cloud requests)."""
        name = device.get("device_name") or device.get("product_name") or ""
        return MODEL_BEHAVIOR.get(name, {}).get("high_freq_effective", True)

    @staticmethod
    def _local_read_timeout(device: dict) -> float:
        """Per-model inter-packet timeout for local TCP multi-packet reads
        (issue #84: E3600/E3800 need longer gaps than the 3.0s global default)."""
        name = device.get("device_name") or device.get("product_name") or ""
        return LOCAL_READ_TIMEOUT_OVERRIDES.get(name, LOCAL_READ_TIMEOUT_DEFAULT)

    def _enable_high_freq_reporting(self, stagger: float = 0):
        """Enable high-frequency MQTT reporting on all devices for fast cache warm-up.

        Args:
            stagger: Seconds to wait between devices (helps cloud process multi-device requests)
        """
        effective = [d for d in self.devices if self._high_freq_effective(d)]
        skipped = [d for d in self.devices if not self._high_freq_effective(d)]
        for d in skipped:
            log.debug(
                "Skipping high-freq enable for %s (ineffective on this model, issue #14)",
                d.get("device_name") or d["device_key"],
            )
        for i, d in enumerate(effective):
            dk = d["device_key"]
            try:
                # high_frequency_reporting is transient: device auto-reverts the
                # value so a post-write read-back will mismatch and log a noisy
                # but meaningless warning (issue #50). Skip verification here.
                self.send_control(dk, "high_frequency_reporting", 3, verify=False)
                log.info("Enabled high-freq reporting for %s", dk)
            except Exception as e:
                log.debug("Could not enable high-freq for %s: %s", dk, e)
            if stagger > 0 and i < len(effective) - 1:
                time.sleep(stagger)

    def _disable_high_freq_reporting(self):
        """Disable high-frequency reporting after warm-up period."""
        for d in self.devices:
            if not self._high_freq_effective(d):
                continue  # never enabled → nothing to disable
            dk = d["device_key"]
            try:
                # Transient control code; suppress read-back verification (#50).
                self.send_control(dk, "high_frequency_reporting", 0, verify=False)
                log.info("Disabled high-freq reporting for %s (warm-up complete)", dk)
            except Exception as e:
                log.debug("Could not disable high-freq for %s: %s", dk, e)
