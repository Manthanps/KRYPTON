"""Agent wrapper for parental control checks and state management."""

import threading
import time

import debug_agent
import parental_control as pc


class ParentalControlAgent:
    """Agent interface around parental_control module."""

    def __init__(self) -> None:
        self._watch_thread = None
        self._watch_stop = threading.Event()

    def ensure_enabled(self) -> None:
        pc.ensure_enabled()

    def is_enabled(self) -> bool:
        return pc.is_enabled()

    def enable_now(self) -> None:
        pc.enable_now()

    def disable_with_password(self) -> bool:
        return pc.disable_with_password()

    def verify_system_auth(self) -> bool:
        return pc.verify_system_auth()

    def set_enabled(self, value: bool) -> None:
        pc.set_enabled(value)

    def should_block_text(self, text: str):
        return pc.should_block_text(text)

    def block_message(self, reason) -> str:
        return pc.block_message(reason)

    def should_block_url(self, url: str):
        return pc.should_block_url(url)

    def start_watcher(self, interval: float = 20.0) -> None:
        """Start a lightweight background watcher to re-enable policy if needed."""
        if self._watch_thread and self._watch_thread.is_alive():
            return
        self._watch_stop.clear()

        def _loop():
            while not self._watch_stop.is_set():
                try:
                    pc.ensure_enabled()
                except Exception as exc:
                    # Must not let this exception propagate — an uncaught
                    # error here would silently kill this daemon thread
                    # for the rest of the process, permanently disabling
                    # the auto-re-enable safety net with no indication
                    # anything broke. Log it so a persistent failure is
                    # at least visible in aios_error.log.
                    debug_agent.log_error("parental-watcher", exc)
                self._watch_stop.wait(interval)

        self._watch_thread = threading.Thread(target=_loop, daemon=True)
        self._watch_thread.start()

    def stop_watcher(self) -> None:
        """Stop the background watcher."""
        self._watch_stop.set()
