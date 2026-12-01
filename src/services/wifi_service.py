"""Wi-Fi reset service for PiAlarm - recovers a dropped Wi-Fi link.

Runs the standard NetworkManager recovery sequence (rfkill unblock,
radio off/on, bring the saved Wi-Fi connection up) and then waits for
an IP address. All work is synchronous with per-step timeouts; callers
must run it on a background thread so the clock/display never block.

Honest limits: this fixes NetworkManager stuck, a dropped association,
or a stale DHCP lease — the common post-power-cycle cases. It cannot
fix a hung brcmfmac firmware (needs a module reload or reboot),
wrong/corrupted credentials, or the router being down.
"""

import logging
import re
import subprocess
import time

logger = logging.getLogger(__name__)

# Per-step timeouts (seconds). The whole reset is bounded by these
# plus the wait-for-IP poll below.
RFKILL_TIMEOUT = 5
NMCLI_TIMEOUT = 5
CONNECTION_UP_TIMEOUT = 15
RADIO_OFF_WAIT_SECONDS = 2
WAIT_FOR_IP_SECONDS = 20
IP_POLL_INTERVAL_SECONDS = 1

_IP_RE = re.compile(r"inet (\d+\.\d+\.\d+\.\d+)/")


class WifiService:
    """Runs the Wi-Fi recovery sequence via nmcli/rfkill/ip."""

    def __init__(self, run=None, sleep=None):
        # Injectable for tests: run behaves like subprocess.run,
        # sleep behaves like time.sleep.
        self._run = run or subprocess.run
        self._sleep = sleep or time.sleep

    def _cmd(self, argv, timeout):
        """Run one command. Returns (ok, stdout). Never raises."""
        try:
            result = self._run(
                argv, capture_output=True, text=True, timeout=timeout
            )
        except FileNotFoundError:
            logger.warning(f"Wi-Fi reset: command not found: {argv[0]}")
            return False, ""
        except subprocess.TimeoutExpired:
            logger.warning(f"Wi-Fi reset: timed out: {' '.join(argv)}")
            return False, ""
        except Exception as e:
            logger.warning(f"Wi-Fi reset: {' '.join(argv)} failed: {e}")
            return False, ""
        if result.returncode != 0:
            logger.warning(
                f"Wi-Fi reset: {' '.join(argv)} failed "
                f"(rc={result.returncode}): {(result.stderr or '').strip()}"
            )
            return False, result.stdout or ""
        return True, result.stdout or ""

    def get_saved_wifi_connection(self):
        """Name of a saved Wi-Fi connection, or None.

        Prefers a Wi-Fi connection that is currently active, otherwise
        the first saved 802-11-wireless connection. Never hardcodes
        an SSID. Returns None when no Wi-Fi connection is saved.
        """
        ok, out = self._cmd(
            ["nmcli", "-t", "-f", "NAME,TYPE,ACTIVE", "connection", "show"],
            NMCLI_TIMEOUT,
        )
        if not ok:
            return None
        saved = []
        active = []
        for line in out.splitlines():
            line = line.strip()
            if not line:
                continue
            # Name may itself contain ':', so split from the right:
            # NAME:TYPE:ACTIVE
            parts = line.rsplit(":", 2)
            if len(parts) != 3:
                continue
            name, conn_type, is_active = parts
            if conn_type != "802-11-wireless":
                continue
            if is_active == "yes":
                active.append(name)
            else:
                saved.append(name)
        if active:
            return active[0]
        if saved:
            return saved[0]
        return None

    def get_ip_address(self, interface="wlan0"):
        """Current IPv4 address on the interface, or None."""
        ok, out = self._cmd(
            ["ip", "-4", "-o", "addr", "show", interface], NMCLI_TIMEOUT
        )
        if ok:
            match = _IP_RE.search(out)
            if match:
                return match.group(1)
        # Fallback if `ip` is unavailable: ask NetworkManager. Its
        # output has no "inet " prefix ("IP4.ADDRESS[1]:10.0.0.5/24"),
        # so match a bare address here.
        ok, out = self._cmd(
            ["nmcli", "-t", "-f", "IP4.ADDRESS", "device", "show", interface],
            NMCLI_TIMEOUT,
        )
        if ok:
            match = re.search(r"(\d+\.\d+\.\d+\.\d+)/", out)
            if match:
                return match.group(1)
        return None

    def is_connected(self, interface="wlan0"):
        """True if the interface currently has an IPv4 address."""
        return self.get_ip_address(interface) is not None

    def reset_wifi(self, wait_seconds=WAIT_FOR_IP_SECONDS):
        """Run the recovery sequence.

        Returns (success, ip_or_None, reason) where reason is one of:
        "connected", "no_saved_connection", "nmcli_missing",
        "connection_up_failed", "no_ip". Never raises.
        """
        logger.info("Wi-Fi reset started")

        # 1. Make sure the radio is not soft-blocked.
        self._cmd(["rfkill", "unblock", "wifi"], RFKILL_TIMEOUT)

        # 2. Cycle the radio off and back on.
        self._cmd(["nmcli", "radio", "wifi", "off"], NMCLI_TIMEOUT)
        self._sleep(RADIO_OFF_WAIT_SECONDS)
        ok, _ = self._cmd(["nmcli", "radio", "wifi", "on"], NMCLI_TIMEOUT)
        if not ok:
            logger.error("Wi-Fi reset failed: nmcli radio wifi on failed")
            return False, None, "nmcli_missing"

        # 3. Find the saved Wi-Fi connection (never hardcode an SSID).
        connection = self.get_saved_wifi_connection()
        if not connection:
            logger.error("Wi-Fi reset failed: no saved Wi-Fi connection")
            return False, None, "no_saved_connection"

        # 4. Bring it up.
        ok, _ = self._cmd(
            ["nmcli", "connection", "up", connection],
            CONNECTION_UP_TIMEOUT,
        )
        if not ok:
            logger.error(
                f"Wi-Fi reset failed: could not bring up '{connection}'"
            )
            return False, None, "connection_up_failed"

        # 5. Wait for an IP address (up to ~20s).
        deadline = time.monotonic() + wait_seconds
        while True:
            ip = self.get_ip_address()
            if ip:
                logger.info(f"Wi-Fi reset succeeded — connected, IP {ip}")
                return True, ip, "connected"
            if time.monotonic() >= deadline:
                break
            self._sleep(IP_POLL_INTERVAL_SECONDS)
        logger.error("Wi-Fi reset failed: no IP address after bringing up")
        return False, None, "no_ip"


# Global instance
_wifi_service: WifiService | None = None


def get_wifi_service() -> WifiService:
    """Get the global Wi-Fi service instance."""
    global _wifi_service
    if _wifi_service is None:
        _wifi_service = WifiService()
    return _wifi_service
