"""Qt 6 (PySide6) Linux player package.

This package owns the new single-window player architecture that
replaces the legacy Tk + PySide6-subprocess + libmpv-via-jsonipc
stack on Linux.

Phase 2 surface (this commit):
  * ``mpv_item.MpvItem`` — QQuickFramebufferObject hosting libmpv
    via MPVRenderContext
  * QML scene at ``qml/Player.qml`` — fullscreen MpvItem
  * Entry point: ``krevon_player_qt.py`` at repo root

Phase 3+ will add: channel-tuning loop, OSD banner, music station,
PPV (play_and_wait), web channel via QWebEngine, game channel via
embedded libretro.
"""
