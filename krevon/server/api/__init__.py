"""The HTTP API, one module per area. server.py mounts `routers` in the
order listed here.

The order matters: FastAPI tries routes in the order they were added, so
a broad path in an early router would win over a narrower one further
down. Add a new area at the end unless it has to come before something.

The modules are imported in the same order they always were, because a
few of them set things up when first imported.
"""
from . import (
    summary, catalogs, schedules, player, build, stations, ppv, media,
    sequences, version, backups, secrets, credentials, logs, system_health,
    setup, auto_extend, clients, now_showing, programming, library,
    pool_calendar, game_rentals, adult, studio, livetv, livetv_admin,
    ppv_admin, channel_logos, features,
    pairing,         # TVs are approved before they may sync
    auth, scheduler_v2, tag_metadata,
    tags,            # global tags: editing and resolving
    housekeeping,    # cross-cutting maintenance sweeps
    weather, credits_admin,
    exports,         # the printable guide and other downloads
    transcode,       # media conversion jobs (admin)
    commercials,     # era-aware commercial sourcing (admin)
    incoming,        # uploads identified before filing (admin)
    library_health,  # nightly integrity findings (admin)
    library_retire,  # move a library file to .Trash and back (admin)
    watch_progress,  # per-user resume position for on-demand shows
    web_playback,    # /library/entries/{uuid}/playable, /stream, /web-copy
    mac_updates,     # what the Mac players are offered (Features page)
    server_update,   # is there a newer Krevon for this server (banner, TV notice)
)

routers = [
    version.router,
    backups.router,
    secrets.router,
    credentials.router,
    logs.router,
    system_health.router,
    setup.router,
    auto_extend.router,
    clients.router,
    now_showing.router,
    programming.router,
    library.router,
    pool_calendar.router,
    # Game rentals answer on three prefixes: the catalogue, the
    # play/return actions and the credits balance.
    game_rentals.router,
    game_rentals.action_router,
    game_rentals.credits_router,
    adult.router,
    studio.router,
    summary.router,
    catalogs.router,
    schedules.router,
    player.router,
    build.router,
    stations.router,
    ppv.router,
    media.router,
    sequences.router,
    livetv.router,
    livetv_admin.router,
    ppv_admin.router,
    channel_logos.router,
    features.router,
    pairing.router,
    auth.router,
    scheduler_v2.router,
    tag_metadata.router,
    tags.router,
    housekeeping.router,
    weather.router,
    credits_admin.router,
    exports.router,
    transcode.router,
    commercials.router,
    incoming.router,
    library_health.router,
    library_retire.router,
    watch_progress.router,
    web_playback.router,
    mac_updates.router,
    server_update.router,
]
