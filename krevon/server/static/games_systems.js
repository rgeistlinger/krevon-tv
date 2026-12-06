/*
 * Shared slug → display label map for game systems.
 *
 * Three pages (games.html, game_system_detail.html,
 * games_tv_browse.html) used to each carry their own near-identical
 * copy of this map. They drifted at least once. Extracted here so
 * future system additions are a one-file change.
 *
 * TM-safety policy: labels are the same identifiers the libretro /
 * RetroArch community uses for core names. We deliberately avoid
 * "Nintendo Entertainment System" / "Super Nintendo Entertainment
 * System" / "Sega Genesis (™)" verbatim — the abbreviated forms are
 * how the homebrew + emulator world talks about these consoles.
 *
 * Pair with backlog/path_ux_cleanup.md #2 (the bigger
 * slug/folder/label decouple) — when that lands, this map becomes
 * a fallback for slugs that don't have an operator-provided label.
 */
(function (root) {
    'use strict';

    const SYSTEM_LABELS = Object.freeze({
        nes:           'NES',
        snes:          'SNES',
        n64:           'N64',
        gb:            'GB',
        gbc:           'GBC',
        gba:           'GBA',
        genesis:       'Genesis',
        megadrive:     'Mega Drive',
        sms:           'Master System',
        gg:            'Game Gear',
        saturn:        'Saturn',
        dreamcast:     'Dreamcast',
        ps1:           'PSX',
        psx:           'PSX',
        ps2:           'PS2',
        psp:           'PSP',
        pce:           'PC Engine',
        neogeo:        'Neo Geo',
        ngp:           'NGP',
        ngc:           'NGPC',
        a2600:         '2600',
        a7800:         '7800',
        lynx:          'Lynx',
        jaguar:        'Jaguar',
        colecovision:  'ColecoVision',
        intellivision: 'Intellivision',
        vectrex:       'Vectrex',
        wonderswan:    'WonderSwan',
        arcade:        'Arcade (MAME)',
    });

    /**
     * Resolve a system slug to its display label.
     *   - Returns the canonical abbreviation if known
     *   - Falls back to slug.toUpperCase() for unknown slugs so the
     *     UI never shows blank — readable even without a mapping.
     */
    function systemDisplayName(slug) {
        if (!slug) return '';
        return SYSTEM_LABELS[slug] || String(slug).toUpperCase();
    }

    root.KrevonGameSystems = {
        labels: SYSTEM_LABELS,
        systemDisplayName: systemDisplayName,
    };
    // Back-compat global so existing pages can keep calling
    // `systemDisplayName(slug)` after the local copy is removed —
    // saves rewriting every call site.
    root.systemDisplayName = systemDisplayName;
})(window);
