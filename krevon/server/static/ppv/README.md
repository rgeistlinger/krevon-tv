# PPV channel page

The page a TV shows on the PPV channel (channel 3 by default): a slideshow
of the movies you can rent, with the week's credits in the corner. Krevon
creates the station itself, with `web_url` set to
`/static/ppv/ppv.html?variation=krevon`. The player adds `&channel=N`.
What the channel is for, and how credits work, is in
[docs/first-channel.md](../../../../docs/first-channel.md#ppv-channel-3).

Files:

| File | What it is |
|---|---|
| `ppv.html` | The markup. |
| `ppv.js` | Everything that moves: slideshow, remote keys, details, renting. |
| `themes/krevon.css` | The look. `variation=<name>` loads `themes/<name>.css`; an unknown name falls back to `krevon`. |
| `music_playlist.json` | The background music at 30% volume: one track loops; several play in turn. Today one, `music/ppv_theme.mp3`. |
| `music/` | The music files the playlist names. |

## Remote

| Key | On the slideshow | On the details |
|---|---|---|
| ◀ / ▶ (also PageDown / PageUp) | Previous / next movie. Twice quickly: previous / next first letter. | Move between the buttons. |
| ▲ / ▼ | Previous / next genre. Only genres that have movies are offered. | — |
| Enter | Open the details. A movie rented this week with no saved spot plays at once. | Press the chosen button. |
| Escape / Backspace | — | Close. |
| P | Stop or restart the slideshow. | — |

The slideshow moves on by itself until someone presses a key. When a movie
starts, the channel remembers it for six hours and opens on it again.

When a saved spot exists, the details offer **Resume** and **Start over**.

## URL parameters

| Parameter | Default | Meaning |
|---|---|---|
| `channel` | from `player/status` | The PPV station's channel number. |
| `variation` | `krevon` | Theme file under `themes/`. |
| `duration` | `10000` | Milliseconds per movie in the slideshow. |
| `css` | none | An extra stylesheet, loaded after the theme. |
| `bg` | none | A background picture instead of the movie's backdrop. |
| `bg_color` | none | A background colour, when `bg` is not set. |

## Server calls

The page talks to the host it was loaded from, which on a TV is the player.

| Call | Use |
|---|---|
| `GET /ppv/{channel}?variation=…` | The movies, with posters, backdrops, genres and whether each is rented this week. |
| `GET /ppv/credits/status` | Credits left, the weekly allowance, and when it resets. Every 15 seconds. |
| `GET /watch-progress/{entry_uuid}` | The saved spot, when the details open. |
| `POST /ppv/{channel}/play_file` | Rent and play. Body: `file_path`, `entry_uuid`, `resume_seconds`. Answers 402 when no credits are left. |
| `GET /player/status` | The channel number, when the URL has none. |
