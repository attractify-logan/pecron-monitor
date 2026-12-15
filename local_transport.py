"""TCP transport for local Pecron device communication.

Connects to Pecron devices on LAN over TCP/6607, performs the encrypted
handshake, and sends and receives local TTLV commands.
"""

import base64
import hashlib
import logging
import socket
import struct
import threading
import time

from Crypto.Cipher import AES
from Crypto.Util.Padding import pad, unpad

from protocol import (
    _control_values_equal,
    _fields_to_kv,
    _ttlv_build_bytes_field,
    _ttlv_build_packet,
    _ttlv_check_write_result,
    _ttlv_encode_number,
    _ttlv_parse_fields,
    _ttlv_parse_packet,
    _validate_control_write,
)

log = logging.getLogger("pecron")

WRITE_RESULT_TIMEOUT = 8.0


# ===========================================================================
# LocalTransport
# ===========================================================================


class LocalTransport:
    """TCP transport for Pecron devices on LAN (port 6607)."""

    def __init__(
        self,
        device_ip: str,
        auth_key_b64: str,
        timeout: float = 10.0,
        device_key: str = None,
        controls: dict = None,
        multi_packet_timeout: float = 3.0,
    ):
        self.device_ip = device_ip
        self.device_port = 6607
        self.auth_key = base64.b64decode(auth_key_b64)
        self.auth_key_b64 = auth_key_b64
        self.timeout = timeout
        # Per-packet timeout while collecting a multi-packet read_status()
        # response. Some models (E3600/E3800) need longer gaps between
        # packets than others — see LOCAL_READ_TIMEOUT_OVERRIDES (issue #84).
        self.multi_packet_timeout = multi_packet_timeout

        self._sock = None
        self._iv = None  # Set after handshake
        self._encrypted = False
        self._packet_id = 0
        self._lock = threading.Lock()
        self._connected = False
        self._has_connected_once = False
        # Per-device history survives disconnects between polls.
        self._last_read_success = None
        self._empty_reads = 0
        self._empty_since = None
        # Optional device-scoped controls mapping (code->info) used for id->code lookup
        self.device_key = device_key
        self.controls = controls

    @property
    def connected(self) -> bool:
        return self._connected and self._encrypted

    def _next_pid(self) -> int:
        self._packet_id = (self._packet_id + 1) % 65535
        return self._packet_id

    def connect(self) -> bool:
        """Perform TCP connect + WiFi handshake (random exchange + login)."""
        try:
            self.disconnect()
            self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self._sock.settimeout(self.timeout)
            self._sock.connect((self.device_ip, self.device_port))
            self._connected = True
            if not self._has_connected_once:
                log.info("Local TCP connected to %s:%d", self.device_ip, self.device_port)
            else:
                log.debug("Local TCP reconnected to %s:%d", self.device_ip, self.device_port)

            # Step 1: Request random (IV)
            pkt = _ttlv_build_packet(0x7032, b"", self._next_pid())
            self._sock.sendall(pkt)

            resp = self._recv_packet()
            parsed = _ttlv_parse_packet(resp)
            if parsed.get("cmd") != 0x7033:
                log.error("Expected cmd 0x7033, got 0x%04x", parsed.get("cmd", 0))
                self.disconnect()
                return False

            # Extract random string from TTLV field id=1
            fields = _ttlv_parse_fields(parsed["payload"])
            random_str = None
            for fid, ftype, fval in fields:
                if fid == 1 and isinstance(fval, bytes):
                    random_str = fval.decode("utf-8")
                    break
            if not random_str:
                log.error("No random/IV in 0x7033 response")
                self.disconnect()
                return False

            # Step 2: Login with SHA-256 hash
            auth_hex = self.auth_key.hex()
            login_hash = hashlib.sha256(f"{auth_hex};{random_str}".encode("utf-8")).hexdigest()
            login_payload = _ttlv_build_bytes_field(2, login_hash.encode("utf-8"))
            pkt = _ttlv_build_packet(0x7034, login_payload, self._next_pid())
            self._sock.sendall(pkt)

            resp = self._recv_packet()
            parsed = _ttlv_parse_packet(resp)
            if parsed.get("cmd") != 0x7035:
                log.error("Login failed — expected 0x7035, got 0x%04x", parsed.get("cmd", 0))
                self.disconnect()
                return False

            # Check login result (field id=3, value=0 means success)
            fields = _ttlv_parse_fields(parsed["payload"])
            for fid, ftype, fval in fields:
                if ftype == "NUM" and fval != 0:
                    log.error("Login rejected (result=%s)", fval)
                    self.disconnect()
                    return False

            # Set up encryption
            iv_bytes = random_str.encode("utf-8")
            if len(iv_bytes) < 16:
                iv_bytes = iv_bytes.ljust(16, b"\x00")
            elif len(iv_bytes) > 16:
                iv_bytes = iv_bytes[:16]
            self._iv = iv_bytes
            self._encrypted = True
            if not self._has_connected_once:
                log.info("Local TCP handshake complete — encryption active")
                self._has_connected_once = True
            else:
                log.debug("Local TCP handshake complete")
            if self._empty_reads:
                log.debug(
                    "Local TCP session re-established for %s after %d empty reads",
                    self.device_key or self.device_ip,
                    self._empty_reads,
                )
            return True

        except Exception as e:
            # Connection refused or reset; the next poll reconnects
            log.debug("Local connect failed: %s", e)
            self.disconnect()
            return False

    def disconnect(self):
        self._connected = False
        self._encrypted = False
        self._iv = None
        # Reset read flags for next connection
        if hasattr(self, "_first_read_done"):
            delattr(self, "_first_read_done")
        if hasattr(self, "_retried_read"):
            delattr(self, "_retried_read")
        if self._sock:
            try:
                self._sock.close()
            except Exception:
                pass
            self._sock = None

    def _recv_packet(self) -> bytes:
        """Read one TTLV packet from socket.

        Everything after the 0xAA 0xAA sync word is byte-stuffed: the sender
        inserts 0x55 after any 0xAA followed by 0x55 or 0xAA. The length field
        counts unstuffed bytes, so stuffing bytes must not count towards it or
        the frame is cut short and its ciphertext fails to decrypt (about 1% of
        E1500LFP status frames). Returns the raw stuffed frame, which
        ``_ttlv_parse_packet`` unstuffs.
        """
        buf = b""
        # Sync to 0xAA 0xAA
        while True:
            b = self._sock.recv(1)
            if not b:
                raise ConnectionError("Connection closed")
            buf += b
            if len(buf) >= 2 and buf[-2:] == b"\xaa\xaa":
                break
            if len(buf) > 200:
                raise ValueError("No sync found")

        raw = bytearray(b"\xaa\xaa")
        unstuffed = bytearray()
        prev = None  # the sync word itself is never stuffed
        needed = 2  # the length field, then the rest of the frame
        while len(unstuffed) < needed:
            # Each raw byte yields at most one unstuffed byte, so this never
            # reads past the end of the frame.
            chunk = self._sock.recv(min(needed - len(unstuffed), 4096))
            if not chunk:
                raise ConnectionError("Connection closed")
            raw += chunk
            for byte in chunk:
                if prev == 0xAA and byte == 0x55:
                    prev = None  # stuffing byte
                    continue
                unstuffed.append(byte)
                prev = byte
            if needed == 2 and len(unstuffed) >= 2:
                needed = 2 + struct.unpack(">H", bytes(unstuffed[:2]))[0]

        return bytes(raw)

    def _decrypt(self, data: bytes) -> bytes:
        cipher = AES.new(self.auth_key, AES.MODE_CBC, self._iv)
        return unpad(cipher.decrypt(data), 16)

    def _encrypt(self, data: bytes) -> bytes:
        cipher = AES.new(self.auth_key, AES.MODE_CBC, self._iv)
        return cipher.encrypt(pad(data, 16))

    def _read_attempt(self) -> tuple[dict, str]:
        """Send one read, keeping partial data even if the peer closes mid-burst."""
        self._sock.sendall(_ttlv_build_packet(0x0011, b"", self._next_pid()))
        original_timeout = self._sock.gettimeout()
        fields = []
        acks = 0
        shape = None
        payload_bytes = 0
        end = "packet limit"
        self._sock.settimeout(self.multi_packet_timeout)
        try:
            for _ in range(10):
                stage = "receive"
                try:
                    resp = self._recv_packet()
                    if not resp:
                        end = "None response" if resp is None else "empty bytes"
                        break
                    stage = "parse packet"
                    parsed = _ttlv_parse_packet(resp)
                    cmd = parsed.get("cmd")
                    payload = parsed.get("payload", b"")
                    if cmd == 0x0012:
                        acks += 1
                        ack_bytes = len(payload)
                        continue
                    if cmd != 0x0014:
                        end = "bad packet" if cmd is None else f"unexpected cmd=0x{cmd:04x}"
                        shape = f"bytes={len(resp)} keys={list(parsed)} payload={len(payload)}B"
                        break
                    if not payload:
                        shape = f"empty payload=0B keys={list(parsed)}"
                        continue

                    payload_bytes += len(payload)
                    stage = "decrypt"
                    plaintext = self._decrypt(payload)
                    stage = "parse fields"
                    packet_fields = _ttlv_parse_fields(plaintext)
                    if not packet_fields:
                        reason = "no parsed fields" if plaintext else "empty plaintext"
                        shape = (
                            f"{reason} payload={len(payload)}B plaintext={len(plaintext)}B "
                            f"keys={list(parsed)}"
                        )
                    fields.extend(packet_fields)
                    log.debug("Read packet with %d fields", len(packet_fields))
                except socket.timeout as exc:
                    end = f"timeout ({type(exc).__name__}: {exc})"
                    break
                except OSError as exc:
                    self._connected = False
                    end = f"{stage} {type(exc).__name__}: {exc}"
                    break
                except Exception as exc:
                    # Codec errors may contain payload values. Log only shape and type.
                    end = f"{stage} failed ({type(exc).__name__})"
                    if stage in ("decrypt", "parse fields"):
                        shape = f"payload={len(payload)}B keys={list(parsed)}"
                    break
        finally:
            self._sock.settimeout(original_timeout)

        if fields:
            kv = _fields_to_kv(fields, controls=self.controls)
            if kv:
                return kv, ""
            shape = (
                f"unmapped fields={len(fields)} ids={[f[0] for f in fields[:10]]} "
                f"payload={payload_bytes}B keys=[]"
            )
        if shape is None:
            shape = (
                f"ACK only payload={ack_bytes}B keys=cmd,packet_id,payload"
                if acks
                else "no data frame"
            )
        return {}, f"acks={acks} {shape}; {end}"

    def read_status(self) -> dict:
        """Collect local telemetry, allowing one delayed retry per TCP session."""
        if not self.connected:
            return {}

        with self._lock:
            device = self.device_key or self.device_ip
            started = time.monotonic()
            fresh = not hasattr(self, "_first_read_done")
            if fresh:
                # E3800 firmware can close the socket on a read right after login.
                time.sleep(0.5)
                self._first_read_done = True

            for attempt in (1, 2):
                try:
                    kv, detail = self._read_attempt()
                except Exception as exc:
                    self._connected = False
                    kv = {}
                    detail = f"read failed ({type(exc).__name__})"
                    if isinstance(exc, OSError):
                        detail += f": {exc}"

                now = time.monotonic()
                if kv:
                    self._last_read_success = now
                    if self._empty_reads:
                        log.info(
                            "Local reads recovered for %s after %d empty responses over %.2fs "
                            "(session=%s attempts=%d)",
                            device,
                            self._empty_reads,
                            now - self._empty_since,
                            "fresh" if fresh else "reused",
                            attempt,
                        )
                        self._empty_reads = 0
                        self._empty_since = None
                    return kv

                if not self.connected or hasattr(self, "_retried_read"):
                    break
                log.debug(
                    "Empty local read for %s after %.2fs: %s; retrying in 1s on same connection",
                    device,
                    now - started,
                    detail,
                )
                self._retried_read = True
                time.sleep(1.0)

            if not self._empty_reads:
                self._empty_since = started
            self._empty_reads += 1
            last = self._last_read_success
            # Idle peer closes are routine; the poller reconnects transparently.
            log.log(
                logging.WARNING if self.connected else logging.DEBUG,
                "%s for %s: %s; session=%s attempts=%d retry=%s consecutive=%d "
                "duration=%.2fs last_success=%s",
                "No data fields in local read response" if self.connected else "Local session lost",
                device,
                detail,
                "fresh" if fresh else "reused",
                attempt,
                "same connection after 1s" if attempt == 2 else "none",
                self._empty_reads,
                now - started,
                "never" if last is None else f"{now - last:.2f}s ago",
            )
            return {}

    def send_control(
        self,
        data_point_id: int,
        value,
        ctrl_type: str = "BOOL",
        verify: bool = True,
        validate_range: bool = True,
    ) -> bool:
        """Send a control command over local TCP and (by default) verify it took effect.

        Returns True only when a post-write read-back confirms the data point
        now reflects the requested value. False indicates the write was sent
        but the device did not apply it (rejected, watchdog-reset, malformed
        response, etc.) -- see issue #46. When the controls TSL doesn't include
        the data point, falls back to "best-effort True" with a warning since
        we have no field name to read back against.

        When `self.controls` contains an entry for `data_point_id`, enforces
        read-only (`access`) and TSL range (`values`/`min`/`max`) checks before
        sending (issue #125). Pass `validate_range=False` to bypass range bounds
        (read-only checks still apply).

        Pass `verify=False` for transient control codes that the device
        intentionally auto-reverts (e.g. `high_frequency_reporting`, see
        issue #50). With verification disabled this skips the post-write
        read-back and returns whatever `_send_control_packet` returned.
        """
        if not self.connected:
            return False

        field, ctrl = self._control_for_data_point(data_point_id)
        if ctrl is not None:
            err = _validate_control_write(
                ctrl, value, code=field, check_range=validate_range, ctrl_type=ctrl_type
            )
            if err:
                log.error("%s", err)
                return False

        sent = self._send_control_packet(data_point_id, value, ctrl_type)
        if not sent:
            return False

        if not verify:
            return sent

        return self._verify_control_write(data_point_id, value, ctrl_type)

    def _send_control_packet(self, data_point_id: int, value, ctrl_type: str) -> bool:
        """Build and send the TTLV write packet and wait for the 0x7036 result.

        Returns True only when the device answers with cmd 0x7036 carrying
        field 1 = 0 within WRITE_RESULT_TIMEOUT seconds (issue #112). Callers
        still read back unless ``verify=False``.
        """
        with self._lock:
            original_timeout = None
            try:
                ctrl_type = ctrl_type.upper()
                if ctrl_type == "BOOL":
                    tag = (data_point_id << 3) | (1 if value else 0)
                    raw_payload = struct.pack(">H", tag)
                else:
                    tag = (data_point_id << 3) | 2
                    raw_payload = struct.pack(">H", tag) + _ttlv_encode_number(int(value))

                log.debug("Raw payload: %s (tag=0x%04x)", raw_payload.hex(), tag)
                enc_payload = self._encrypt(raw_payload)
                pkt = _ttlv_build_packet(0x0013, enc_payload, self._next_pid())
                self._sock.sendall(pkt)

                original_timeout = self._sock.gettimeout()
                deadline = time.monotonic() + WRITE_RESULT_TIMEOUT
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._sock.settimeout(remaining)
                    try:
                        resp = self._recv_packet()
                    except socket.timeout:
                        break

                    parsed = _ttlv_parse_packet(resp)
                    cmd = parsed.get("cmd", 0)
                    if cmd != 0x7036:
                        log.debug(
                            "Ignoring cmd=0x%04x while waiting for 0x7036 write result",
                            cmd,
                        )
                        continue

                    payload = parsed.get("payload", b"")
                    decrypt = self._decrypt if self._iv is not None else None
                    accepted, fields = _ttlv_check_write_result(payload, decrypt=decrypt)
                    if accepted:
                        log.info("Local control write accepted (cmd=0x7036)")
                        return True

                    log.warning(
                        "Local control write rejected (cmd=0x7036, fields=%s, payload=%s)",
                        fields,
                        payload.hex(),
                    )
                    return False

                log.warning(
                    "Local control write unconfirmed: no 0x7036 result within %.0fs",
                    WRITE_RESULT_TIMEOUT,
                )
                return False

            except Exception as e:
                log.error("Local control send failed: %s", e)
                self._connected = False
                return False
            finally:
                if original_timeout is not None and self._sock is not None:
                    try:
                        self._sock.settimeout(original_timeout)
                    except Exception:
                        pass

    def _verify_control_write(self, data_point_id: int, expected_value, ctrl_type: str) -> bool:
        """Read back device state and confirm data_point_id reflects expected_value.

        Returns True only when the read-back confirms the write took effect.
        Falls back to best-effort True (with warning) if the controls TSL has
        no entry for data_point_id — without a field name we can't index into
        the read response.
        """
        field = self._field_for_data_point(data_point_id)
        if field is None:
            log.warning(
                "data_point_id=%d not in controls map for %s; cannot verify write, "
                "falling back to best-effort success",
                data_point_id,
                self.device_key,
            )
            return True

        # Brief settling delay; some firmwares need a moment before reads
        # reflect a just-written value.
        time.sleep(0.5)

        try:
            kv = self.read_status()
        except Exception as e:
            log.warning("Read-back after write to %s failed: %s", field, e)
            return False

        if not kv:
            log.warning("Read-back after write to %s returned no fields", field)
            return False

        actual = kv.get(field)
        if actual is None:
            log.warning(
                "Read-back missing field %s; cannot confirm write of value=%r",
                field,
                expected_value,
            )
            return False

        if not _control_values_equal(expected_value, actual, ctrl_type):
            log.warning(
                "Write to %s not confirmed: requested=%r actual=%r; device may have "
                "rejected the write or watchdog-reset (see issue #46)",
                field,
                expected_value,
                actual,
            )
            return False

        log.debug("Write to %s confirmed by read-back: value=%r", field, actual)
        return True

    def _control_for_data_point(self, data_point_id: int):
        """Reverse-lookup (code, info) for a data_point_id from self.controls."""
        if not self.controls:
            return None, None
        for code, info in self.controls.items():
            try:
                if info.get("id") == data_point_id:
                    return code, info
            except AttributeError:
                continue
        return None, None

    def _field_for_data_point(self, data_point_id: int):
        """Reverse-lookup the TSL code for a data_point_id from self.controls."""
        code, _ = self._control_for_data_point(data_point_id)
        return code
