"""Qt bridge for the adult-PIN-gate QML overlay.

Pattern matches WebViewBridge: a QObject living on the GUI thread
that exposes Qt Properties + Q_INVOKABLE methods so QML can bind
to the gate's state and call back into Python for PIN submission.

State pull, not push: a 250ms QTimer on the GUI thread polls
``AdultPinGate.shared().snapshot()`` and emits change notifications
when fields differ. The gate's internal lock keeps cross-thread
reads safe (tuner thread + API thread + GUI thread can all read
state without ordering).

PIN submission runs in a worker thread (avoids blocking the GUI
loop on the master HTTP roundtrip) and posts the result back to
the bridge via a queued signal.
"""
from __future__ import annotations

import logging
import threading

from PySide6.QtCore import (
    QObject, Property, Signal, Slot, QTimer, Qt,
)

from krevon.qt.adult_gate import AdultPinGate

_log = logging.getLogger("Krevon.qt.adult_bridge")


class AdultPinBridge(QObject):
    """QML-facing bridge. Lives on the GUI thread; instantiate from
    krevon_player_qt.py after the QQmlApplicationEngine is up."""

    pinPromptActiveChanged   = Signal()
    pendingChannelChanged    = Signal()
    errorMessageChanged      = Signal()
    unlockedChanged          = Signal()
    pinEntryBufferChanged    = Signal()

    # Internal: emitted by the worker thread after a PIN-submit
    # call returns. Keyed to a single bridge instance so PySide6
    # auto-connects across threads via QueuedConnection.
    _pinResult = Signal(bool, str)

    def __init__(self, parent: QObject = None) -> None:
        super().__init__(parent)
        self._prompt_active = False
        self._pending_channel = 0
        self._error_message = ""
        self._unlocked = False
        self._submitting = False
        self._pin_entry_buffer = ""

        # Master URL — captured from server_conf at bridge init.
        # Kept here so the worker thread doesn't have to import
        # StationManager (which can fail mid-boot).
        try:
            from krevon.station_manager import StationManager
            self._master_url = (StationManager().server_conf.get("master_url") or "").strip()
        except Exception:
            self._master_url = ""

        # State poll. Lightweight — gate.snapshot() is a single
        # locked dict read.
        self._timer = QTimer(self)
        self._timer.setInterval(250)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

        # Worker-result handler runs on the GUI thread.
        self._pinResult.connect(self._on_pin_result)

    # ----- Properties bound from QML -----

    @Property(bool, notify=pinPromptActiveChanged)
    def pinPromptActive(self) -> bool:
        return self._prompt_active

    @Property(int, notify=pendingChannelChanged)
    def pendingChannel(self) -> int:
        return self._pending_channel

    @Property(str, notify=errorMessageChanged)
    def errorMessage(self) -> str:
        return self._error_message

    @Property(bool, notify=unlockedChanged)
    def unlocked(self) -> bool:
        return self._unlocked

    @Property(str, notify=pinEntryBufferChanged)
    def pinEntryBuffer(self) -> str:
        return self._pin_entry_buffer

    # ----- State sync -----

    def _tick(self) -> None:
        snap = AdultPinGate.shared().snapshot()
        new_prompt = bool(snap.get("prompt_active"))
        new_pending = int(snap.get("pending_channel") or 0)
        new_error = snap.get("last_error") or ""
        new_unlocked = bool(snap.get("unlocked"))
        new_pin_buffer = str(snap.get("pin_buffer") or "")
        if new_prompt != self._prompt_active:
            self._prompt_active = new_prompt
            self.pinPromptActiveChanged.emit()
        if new_pending != self._pending_channel:
            self._pending_channel = new_pending
            self.pendingChannelChanged.emit()
        if new_error != self._error_message:
            self._error_message = new_error
            self.errorMessageChanged.emit()
        if new_unlocked != self._unlocked:
            self._unlocked = new_unlocked
            self.unlockedChanged.emit()
        if new_pin_buffer != self._pin_entry_buffer:
            self._pin_entry_buffer = new_pin_buffer
            self.pinEntryBufferChanged.emit()

    # ----- Q_INVOKABLE methods called by QML -----

    @Slot(str)
    def submitPin(self, pin: str) -> None:
        """Validate the PIN against master in a worker thread so the
        GUI loop stays responsive during the HTTP roundtrip. Result
        is posted back via the _pinResult signal which fires
        _on_pin_result on the GUI thread."""
        if self._submitting:
            return
        self._submitting = True
        master_url = self._master_url
        bridge = self

        def _work():
            try:
                ok = AdultPinGate.shared().submit_pin(master_url, pin)
                bridge._pinResult.emit(ok, "" if ok else "wrong_pin")
            except Exception as e:
                _log.warning("submitPin worker raised: %s", e)
                bridge._pinResult.emit(False, str(e))

        threading.Thread(target=_work, daemon=True,
                         name="Krevon-Qt-AdultPin").start()

    @Slot(int)
    def pushDigit(self, digit: int) -> None:
        """Append a digit to the shared PIN buffer. Called by the QML
        overlay's Keys.onPressed handler so its input flows through
        the same buffer the API server's /channels/digit (PIN-active
        branch) writes to. When the buffer hits 4 digits, kicks off
        a submitPin in a worker thread."""
        if not (0 <= digit <= 9):
            return
        buf = AdultPinGate.shared().append_pin_digit(digit)
        # Bring local cache forward so the property updates without
        # waiting for the 250ms poll tick.
        if buf != self._pin_entry_buffer:
            self._pin_entry_buffer = buf
            self.pinEntryBufferChanged.emit()
        if len(buf) == 4:
            self.submitPin(buf)

    @Slot()
    def popDigit(self) -> None:
        """Backspace — drop the last digit from the shared buffer."""
        buf = AdultPinGate.shared().pop_pin_digit()
        if buf != self._pin_entry_buffer:
            self._pin_entry_buffer = buf
            self.pinEntryBufferChanged.emit()

    @Slot()
    def cancelPrompt(self) -> None:
        AdultPinGate.shared().cancel_prompt()
        # Push state immediately so the overlay hides without waiting
        # for the next 250ms tick.
        self._tick()

    @Slot()
    def lockNow(self) -> None:
        AdultPinGate.shared().lock_now()
        self._tick()

    @Slot()
    def refreshGatedChannels(self) -> None:
        """Force a re-fetch from master. Useful after a sync or after
        the operator adds/removes adult stations."""
        master_url = self._master_url
        threading.Thread(
            target=lambda: AdultPinGate.shared().refresh_gated_channels(master_url),
            daemon=True,
            name="Krevon-Qt-AdultPinRefresh",
        ).start()

    # ----- Internal slots -----

    @Slot(bool, str)
    def _on_pin_result(self, ok: bool, message: str) -> None:
        self._submitting = False
        # Push immediately so the QML overlay reacts within one frame.
        self._tick()
