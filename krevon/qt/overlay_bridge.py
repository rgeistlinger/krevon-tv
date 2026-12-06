"""Qt bridge for the in-app overlay layer (transport scrubber,
volume bar, CC toast).

Pattern matches AdultPinBridge: a QObject on the GUI thread that
polls /player/overlay/state every 250ms and exposes Qt Properties
the QML overlay items bind to. State lives in the API server's
process (krevon/server/api/player.py module-level dict); the
bridge is just a thin observer for the Qt scene graph.

Why HTTP instead of direct Python access: the API server runs in
a sibling subprocess (server.py:run_with_shutdown_queue), so the
GUI process can't touch its module state. Local-loopback HTTP is
sub-millisecond and Qt's QNetworkAccessManager fits cleanly into
the GUI event loop without blocking.
"""
from __future__ import annotations

import json
import logging

from PySide6.QtCore import (
    QObject, Property, Signal, Slot, QTimer, QUrl,
)
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkRequest, QNetworkReply

_log = logging.getLogger("Krevon.qt.overlay_bridge")


class OverlayBridge(QObject):
    """QML-facing bridge. Instantiate from krevon_player_qt.py after
    the QQmlApplicationEngine is up; expose as `overlayBridge`."""

    transportChanged   = Signal()
    volumeChanged      = Signal()
    subtitlesChanged   = Signal()
    digitsChanged      = Signal()
    infoBannerChanged  = Signal()
    weatherAlertChanged = Signal()
    mvStrapChanged     = Signal()
    upNextChanged      = Signal()
    skipIntroChanged   = Signal()
    squeezeChanged     = Signal()
    comingUpChanged    = Signal()

    POLL_INTERVAL_MS = 250
    TRANSFER_TIMEOUT_MS = 3000

    def __init__(self, server_port: int = 7979, parent: QObject = None) -> None:
        super().__init__(parent)
        # Transport state
        self._transport_visible = False
        self._transport_paused = False
        self._transport_position = 0.0
        self._transport_duration = 0.0
        self._transport_seek_hint = 0
        # Volume state
        self._volume_visible = False
        self._volume_level = 0
        self._volume_muted = False
        # Subtitles state
        self._subtitles_visible = False
        self._subtitles_on = False
        self._subtitles_track_label = ""
        # Channel-entry digit feedback (top-right corner overlay).
        self._digits_visible = False
        self._digits_buffer = ""
        # Channel-info banner (top-of-screen now-showing card on
        # standard-station tune-in; re-triggerable via Info button).
        self._info_banner_visible = False
        self._info_banner_channel = 0
        self._info_banner_network = ""
        self._info_banner_show_title = ""
        self._info_banner_season = 0
        self._info_banner_episode = 0
        self._info_banner_episode_title = ""
        self._info_banner_description = ""
        self._info_banner_image_url = ""
        self._info_banner_is_new = False
        # Cross-channel severe-weather interrupt banner
        self._wx_visible = False
        self._wx_id = ""
        self._wx_event = ""
        self._wx_headline = ""
        self._wx_severity = ""
        # Music-video info strap (MTV lower-third) — full PNG URL + visible.
        self._mv_strap_visible = False
        self._mv_strap_url = ""
        # "Up Next" autoplay countdown card (TV Shows episode end).
        self._up_next_visible = False
        self._up_next_seconds = 0
        self._up_next_show_title = ""
        self._up_next_season = 0
        self._up_next_episode = 0
        self._up_next_episode_title = ""
        self._up_next_still_url = ""
        # "Skip Intro"/"Skip Recap" pill (TV Shows).
        self._skip_intro_visible = False
        self._skip_intro_kind = "intro"
        # Squeezed end credits on a live channel (per-station opt-in).
        self._squeeze = {"visible": False, "show_title": "", "season_number": 0,
                         "episode_number": 0, "episode_title": "",
                         "still_url": "", "channel_logo": "",
                         "network_name": "", "starts_at": "", "lineup": [],
                         "channel_number": 0}

        # "Coming up next" corner over a Station ID.
        self._coming_up = {"visible": False, "show_title": "", "starts_at": ""}

        self._url = QUrl(f"http://127.0.0.1:{server_port}/player/overlay/state")
        self._dismiss_url = QUrl(
            f"http://127.0.0.1:{server_port}/player/weather-alert/dismiss")
        self._nam = QNetworkAccessManager(self)
        self._nam.finished.connect(self._on_finished)
        self._inflight = False
        # Separate NAM for the fire-and-forget dismiss POST so its
        # reply doesn't run through _on_finished (overlay-state parser).
        self._dismiss_nam = QNetworkAccessManager(self)

        self._timer = QTimer(self)
        self._timer.setInterval(self.POLL_INTERVAL_MS)
        self._timer.timeout.connect(self._poll)
        self._timer.start()

    # ------------------------------------------------------------------
    # Polling

    def _poll(self) -> None:
        # One in-flight request at a time. If the server is slow we
        # don't pile up.
        if self._inflight:
            return
        req = QNetworkRequest(self._url)
        req.setAttribute(QNetworkRequest.Attribute.CacheLoadControlAttribute,
                         QNetworkRequest.CacheLoadControl.AlwaysNetwork)
        # A request that stalls (server wedged mid-response) would otherwise
        # hold _inflight forever and freeze every overlay; abort it so the
        # next poll goes out.
        req.setTransferTimeout(self.TRANSFER_TIMEOUT_MS)
        self._inflight = True
        self._nam.get(req)

    def _on_finished(self, reply: QNetworkReply) -> None:
        self._inflight = False
        try:
            if reply.error() != QNetworkReply.NetworkError.NoError:
                return
            raw = bytes(reply.readAll()).decode("utf-8", errors="replace")
            data = json.loads(raw)
        except Exception:
            return
        finally:
            reply.deleteLater()
        self._apply(data)

    def _apply(self, data: dict) -> None:
        t = data.get("transport") or {}
        v = data.get("volume") or {}
        s = data.get("subtitles") or {}

        # Transport
        new_visible = bool(t.get("visible"))
        new_paused = bool(t.get("paused", False))
        new_position = float(t.get("position_seconds", 0.0))
        new_duration = float(t.get("duration_seconds", 0.0))
        new_seek_hint = int(t.get("seek_hint", 0))
        if (new_visible != self._transport_visible
                or new_paused != self._transport_paused
                or new_position != self._transport_position
                or new_duration != self._transport_duration
                or new_seek_hint != self._transport_seek_hint):
            self._transport_visible = new_visible
            self._transport_paused = new_paused
            self._transport_position = new_position
            self._transport_duration = new_duration
            self._transport_seek_hint = new_seek_hint
            self.transportChanged.emit()

        # Volume
        new_v_visible = bool(v.get("visible"))
        new_v_level = int(v.get("level", 0))
        new_v_muted = bool(v.get("muted", False))
        if (new_v_visible != self._volume_visible
                or new_v_level != self._volume_level
                or new_v_muted != self._volume_muted):
            self._volume_visible = new_v_visible
            self._volume_level = new_v_level
            self._volume_muted = new_v_muted
            self.volumeChanged.emit()

        # Subtitles
        new_s_visible = bool(s.get("visible"))
        new_s_on = bool(s.get("on", False))
        new_s_label = str(s.get("track_label") or "")
        if (new_s_visible != self._subtitles_visible
                or new_s_on != self._subtitles_on
                or new_s_label != self._subtitles_track_label):
            self._subtitles_visible = new_s_visible
            self._subtitles_on = new_s_on
            self._subtitles_track_label = new_s_label
            self.subtitlesChanged.emit()

        # Digits (channel entry feedback)
        d = data.get("digits") or {}
        new_d_visible = bool(d.get("visible"))
        new_d_buffer = str(d.get("buffer") or "")
        if (new_d_visible != self._digits_visible
                or new_d_buffer != self._digits_buffer):
            self._digits_visible = new_d_visible
            self._digits_buffer = new_d_buffer
            self.digitsChanged.emit()

        # Channel-info banner
        ib = data.get("info_banner") or {}
        new_ib_visible = bool(ib.get("visible"))
        new_ib_channel = int(ib.get("channel_number") or 0)
        new_ib_network = str(ib.get("network_name") or "")
        new_ib_show = str(ib.get("show_title") or "")
        new_ib_season = int(ib.get("season_number") or 0)
        new_ib_episode = int(ib.get("episode_number") or 0)
        new_ib_ep_title = str(ib.get("episode_title") or "")
        new_ib_description = str(ib.get("description") or "")
        new_ib_image_url = str(ib.get("image_url") or "")
        new_ib_is_new = bool(ib.get("is_new"))
        if (new_ib_visible != self._info_banner_visible
                or new_ib_channel != self._info_banner_channel
                or new_ib_network != self._info_banner_network
                or new_ib_show != self._info_banner_show_title
                or new_ib_season != self._info_banner_season
                or new_ib_episode != self._info_banner_episode
                or new_ib_ep_title != self._info_banner_episode_title
                or new_ib_description != self._info_banner_description
                or new_ib_image_url != self._info_banner_image_url
                or new_ib_is_new != self._info_banner_is_new):
            self._info_banner_visible = new_ib_visible
            self._info_banner_channel = new_ib_channel
            self._info_banner_network = new_ib_network
            self._info_banner_show_title = new_ib_show
            self._info_banner_season = new_ib_season
            self._info_banner_episode = new_ib_episode
            self._info_banner_episode_title = new_ib_ep_title
            self._info_banner_description = new_ib_description
            self._info_banner_image_url = new_ib_image_url
            self._info_banner_is_new = new_ib_is_new
            self.infoBannerChanged.emit()

        # Cross-channel severe-weather interrupt banner
        wx = data.get("weather_alert") or {}
        new_wx_visible = bool(wx.get("visible"))
        new_wx_id = str(wx.get("id") or "")
        new_wx_event = str(wx.get("event") or "")
        new_wx_headline = str(wx.get("headline") or "")
        new_wx_severity = str(wx.get("severity") or "")
        if (new_wx_visible != self._wx_visible
                or new_wx_id != self._wx_id
                or new_wx_event != self._wx_event
                or new_wx_headline != self._wx_headline
                or new_wx_severity != self._wx_severity):
            self._wx_visible = new_wx_visible
            self._wx_id = new_wx_id
            self._wx_event = new_wx_event
            self._wx_headline = new_wx_headline
            self._wx_severity = new_wx_severity
            self.weatherAlertChanged.emit()

        # Music-video info strap
        mv = data.get("mv_strap") or {}
        new_mv_visible = bool(mv.get("visible"))
        new_mv_url = str(mv.get("strap_url") or "")
        if (new_mv_visible != self._mv_strap_visible
                or new_mv_url != self._mv_strap_url):
            self._mv_strap_visible = new_mv_visible
            self._mv_strap_url = new_mv_url
            self.mvStrapChanged.emit()

        # "Skip Intro"/"Skip Recap" pill
        si = data.get("skip_intro") or {}
        new_si_visible = bool(si.get("visible"))
        new_si_kind = str(si.get("kind") or "intro")
        if new_si_visible != self._skip_intro_visible \
                or new_si_kind != self._skip_intro_kind:
            self._skip_intro_visible = new_si_visible
            self._skip_intro_kind = new_si_kind
            self.skipIntroChanged.emit()

        # "Up Next" autoplay countdown card
        un = data.get("up_next") or {}
        new_un_visible = bool(un.get("visible"))
        new_un_seconds = int(un.get("seconds_remaining") or 0)
        new_un_show = str(un.get("show_title") or "")
        new_un_season = int(un.get("season_number") or 0)
        new_un_episode = int(un.get("episode_number") or 0)
        new_un_ep_title = str(un.get("episode_title") or "")
        new_un_still = str(un.get("still_url") or "")
        if (new_un_visible != self._up_next_visible
                or new_un_seconds != self._up_next_seconds
                or new_un_show != self._up_next_show_title
                or new_un_season != self._up_next_season
                or new_un_episode != self._up_next_episode
                or new_un_ep_title != self._up_next_episode_title
                or new_un_still != self._up_next_still_url):
            self._up_next_visible = new_un_visible
            self._up_next_seconds = new_un_seconds
            self._up_next_show_title = new_un_show
            self._up_next_season = new_un_season
            self._up_next_episode = new_un_episode
            self._up_next_episode_title = new_un_ep_title
            self._up_next_still_url = new_un_still
            self.upNextChanged.emit()

        # Squeezed end credits
        sq = data.get("squeeze") or {}
        new_sq = {
            "visible": bool(sq.get("visible")),
            "show_title": str(sq.get("show_title") or ""),
            "season_number": int(sq.get("season_number") or 0),
            "episode_number": int(sq.get("episode_number") or 0),
            "episode_title": str(sq.get("episode_title") or ""),
            "still_url": str(sq.get("still_url") or ""),
            "channel_logo": str(sq.get("channel_logo") or ""),
            "network_name": str(sq.get("network_name") or ""),
            "starts_at": str(sq.get("starts_at") or ""),
            "channel_number": int(sq.get("channel_number") or 0),
            "lineup": [{"time": str(x.get("time") or ""),
                        "title": str(x.get("title") or ""),
                        "ep": str(x.get("ep") or "")}
                       for x in (sq.get("lineup") or []) if isinstance(x, dict)],
        }
        if new_sq != self._squeeze:
            self._squeeze = new_sq
            self.squeezeChanged.emit()

        cu = data.get("coming_up") or {}
        new_cu = {"visible": bool(cu.get("visible")),
                  "show_title": str(cu.get("show_title") or ""),
                  "starts_at": str(cu.get("starts_at") or "")}
        if new_cu != self._coming_up:
            self._coming_up = new_cu
            self.comingUpChanged.emit()

    # ------------------------------------------------------------------
    # Properties (read-only from QML; updated by _apply)

    @Property(bool, notify=mvStrapChanged)
    def mvStrapVisible(self) -> bool:
        return self._mv_strap_visible

    @Property(str, notify=mvStrapChanged)
    def mvStrapUrl(self) -> str:
        return self._mv_strap_url

    # ----- "Skip Intro" pill -----
    @Property(bool, notify=skipIntroChanged)
    def skipIntroVisible(self) -> bool:
        return self._skip_intro_visible

    @Property(str, notify=skipIntroChanged)
    def skipIntroKind(self) -> str:
        return self._skip_intro_kind

    # ----- "Up Next" autoplay countdown card -----
    @Property(bool, notify=upNextChanged)
    def upNextVisible(self) -> bool:
        return self._up_next_visible

    @Property(int, notify=upNextChanged)
    def upNextSeconds(self) -> int:
        return self._up_next_seconds

    @Property(str, notify=upNextChanged)
    def upNextShowTitle(self) -> str:
        return self._up_next_show_title

    @Property(int, notify=upNextChanged)
    def upNextSeason(self) -> int:
        return self._up_next_season

    @Property(int, notify=upNextChanged)
    def upNextEpisode(self) -> int:
        return self._up_next_episode

    @Property(str, notify=upNextChanged)
    def upNextEpisodeTitle(self) -> str:
        return self._up_next_episode_title

    @Property(str, notify=upNextChanged)
    def upNextStillUrl(self) -> str:
        return self._up_next_still_url

    @Property(bool, notify=comingUpChanged)
    def comingUpVisible(self) -> bool:
        return self._coming_up["visible"]

    @Property(str, notify=comingUpChanged)
    def comingUpTitle(self) -> str:
        return self._coming_up["show_title"]

    @Property(str, notify=comingUpChanged)
    def comingUpTime(self) -> str:
        return self._coming_up["starts_at"]

    @Property(bool, notify=squeezeChanged)
    def squeezeVisible(self) -> bool:
        return self._squeeze["visible"]

    @Property(str, notify=squeezeChanged)
    def squeezeShowTitle(self) -> str:
        return self._squeeze["show_title"]

    @Property(str, notify=squeezeChanged)
    def squeezeEpisodeLine(self) -> str:
        s, e = self._squeeze["season_number"], self._squeeze["episode_number"]
        t = self._squeeze["episode_title"]
        prefix = f"S{s} E{e}" if s > 0 and e > 0 else ""
        if prefix and t and t != self._squeeze["show_title"]:
            return f"{prefix} — {t}"
        return prefix or (t if t != self._squeeze["show_title"] else "")

    @Property(str, notify=squeezeChanged)
    def squeezeStillUrl(self) -> str:
        return self._squeeze["still_url"]

    @Property(str, notify=squeezeChanged)
    def squeezeChannelLogo(self) -> str:
        return self._squeeze["channel_logo"]

    @Property(str, notify=squeezeChanged)
    def squeezeNetworkName(self) -> str:
        return self._squeeze["network_name"]

    @Property(str, notify=squeezeChanged)
    def squeezeStartsAt(self) -> str:
        return self._squeeze["starts_at"]

    @Property(int, notify=squeezeChanged)
    def squeezeChannelNumber(self) -> int:
        return self._squeeze["channel_number"]

    @Property("QVariantList", notify=squeezeChanged)
    def squeezeLineup(self):
        return self._squeeze["lineup"]

    @Property(bool, notify=transportChanged)
    def transportVisible(self) -> bool:
        return self._transport_visible

    @Property(bool, notify=transportChanged)
    def transportPaused(self) -> bool:
        return self._transport_paused

    @Property(float, notify=transportChanged)
    def transportPosition(self) -> float:
        return self._transport_position

    @Property(float, notify=transportChanged)
    def transportDuration(self) -> float:
        return self._transport_duration

    @Property(int, notify=transportChanged)
    def transportSeekHint(self) -> int:
        return self._transport_seek_hint

    @Property(bool, notify=volumeChanged)
    def volumeVisible(self) -> bool:
        return self._volume_visible

    @Property(int, notify=volumeChanged)
    def volumeLevel(self) -> int:
        return self._volume_level

    @Property(bool, notify=volumeChanged)
    def volumeMuted(self) -> bool:
        return self._volume_muted

    @Property(bool, notify=subtitlesChanged)
    def subtitlesVisible(self) -> bool:
        return self._subtitles_visible

    @Property(bool, notify=subtitlesChanged)
    def subtitlesOn(self) -> bool:
        return self._subtitles_on

    @Property(str, notify=subtitlesChanged)
    def subtitlesTrackLabel(self) -> str:
        return self._subtitles_track_label

    @Property(bool, notify=digitsChanged)
    def digitsVisible(self) -> bool:
        return self._digits_visible

    @Property(str, notify=digitsChanged)
    def digitsBuffer(self) -> str:
        return self._digits_buffer

    # ----- Channel-info banner -----
    @Property(bool, notify=infoBannerChanged)
    def infoBannerVisible(self) -> bool:
        return self._info_banner_visible

    @Property(int, notify=infoBannerChanged)
    def infoBannerChannel(self) -> int:
        return self._info_banner_channel

    @Property(str, notify=infoBannerChanged)
    def infoBannerNetwork(self) -> str:
        return self._info_banner_network

    @Property(str, notify=infoBannerChanged)
    def infoBannerShowTitle(self) -> str:
        return self._info_banner_show_title

    @Property(int, notify=infoBannerChanged)
    def infoBannerSeason(self) -> int:
        return self._info_banner_season

    @Property(int, notify=infoBannerChanged)
    def infoBannerEpisode(self) -> int:
        return self._info_banner_episode

    @Property(str, notify=infoBannerChanged)
    def infoBannerEpisodeTitle(self) -> str:
        return self._info_banner_episode_title

    @Property(str, notify=infoBannerChanged)
    def infoBannerDescription(self) -> str:
        return self._info_banner_description

    @Property(str, notify=infoBannerChanged)
    def infoBannerImageUrl(self) -> str:
        return self._info_banner_image_url

    @Property(bool, notify=infoBannerChanged)
    def infoBannerIsNew(self) -> bool:
        return self._info_banner_is_new

    # Cross-channel severe-weather interrupt banner
    @Property(bool, notify=weatherAlertChanged)
    def weatherAlertVisible(self) -> bool:
        return self._wx_visible

    @Property(str, notify=weatherAlertChanged)
    def weatherAlertEvent(self) -> str:
        return self._wx_event

    @Property(str, notify=weatherAlertChanged)
    def weatherAlertHeadline(self) -> str:
        return self._wx_headline

    @Property(str, notify=weatherAlertChanged)
    def weatherAlertSeverity(self) -> str:
        return self._wx_severity

    @Slot()
    def dismissWeatherAlert(self) -> None:
        """Fire-and-forget POST so the banner hides until a new /
        escalated alert (different id) supersedes it. Reply ignored."""
        try:
            req = QNetworkRequest(self._dismiss_url)
            req.setTransferTimeout(self.TRANSFER_TIMEOUT_MS)
            req.setHeader(QNetworkRequest.KnownHeaders.ContentTypeHeader,
                          "application/json")
            self._dismiss_nam.post(req, b"{}")
        except Exception:  # noqa: BLE001
            pass
