# Remote control

Every Krevon TV takes the same remote. A remote button sends a keystroke,
and the player acts on the keystroke, so one remote set up once works on a
Linux, Windows or Mac TV.

## Contents

- [What you can use](#what-you-can-use)
- [SofaBaton U2](#sofabaton-u2)
- [Every button](#every-button)
- [A keyboard](#a-keyboard)
- [Any infrared remote, through a FLIRC](#any-infrared-remote-through-a-flirc)
- [The phone remote](#the-phone-remote)
- [Where the players differ](#where-the-players-differ)
- [When the remote does nothing](#when-the-remote-does-nothing)

## What you can use

- **A SofaBaton U2**, set up to send keystrokes over Bluetooth. Krevon is
  built around it: its buttons cover everything a TV does.
- **Any infrared remote**, through a FLIRC USB receiver taught the same
  keystrokes.
- **A keyboard** plugged into the TV.
- **Your phone**: the TV's own remote page, nothing to install.

They all work at the same time.

## SofaBaton U2

1. In the SofaBaton app, set the U2 up for the TV box in keyboard mode (it
   acts as a Bluetooth keyboard).
2. Give each button the keystroke in [Every button](#every-button). The
   picture `remotes/sofabaton-u2-mapping.svg` in the source shows the same
   thing laid out on the remote.
3. Pair the U2 with the TV box over Bluetooth.

That is all on a Windows or Mac TV, and on a Linux TV installed as the
[Linux TV guide](install-player.md) describes (its first steps put your user
in the `input` group; log out and in once after that). The player finds the
remote by itself, also when it is paired later or wakes from sleep.

Some buttons are better given to the TV itself, in the SofaBaton app's
activity, than to Krevon:

- **Volume up, volume down and mute.** A Mac sending sound over HDMI can't
  change its volume (macOS locks it), and the TV's own volume is the one
  people expect. Give these buttons the TV's or the receiver's infrared
  codes. Left as keystrokes (`U`, `V`, `N`), they change the computer's
  volume on a Linux or Windows TV.
- **Power.** Leave it unassigned for the TV box. On a Mac it would put the
  Mac to sleep; on a Linux TV the player ignores it.

## Every button

What each button sends, and what it does on a Krevon TV. "On demand" means
a TV Shows episode, a rented movie, or a song on the Music channel.

| Button | Sends | What it does |
|---|---|---|
| ⏻ Power | nothing | Leave unassigned (see above). |
| ⏏ Eject | `S` | Nothing yet; kept for later. |
| ☰ Menu | `C` | Opens the TV's settings menu, and closes it again. |
| ⌂ Home | `H` | Goes to the Guide. |
| ⓘ Info | `I` | Shows the info banner: what is on, what is next. During an episode, the episode's details. |
| ▲ ▼ ◀ ▶ | arrow keys | Move around on-screen pages and menus (the Guide, TV Shows, pay-per-view, Settings). |
| OK | keypad Enter | Selects. During an episode: **Skip intro** when it shows, **play the next episode now** on the Up next card. |
| ↩ Back | `Esc` | Goes back a page. During an episode or a rented movie, leaves it and returns to where it was started. |
| Channel up, Channel down | Page Up, Page Down | Next and previous channel. Hold to keep going. |
| Volume up, Volume down | `U`, `V` | Volume (better given to the TV, see above). |
| 🔇 Mute | `N` | Mute on and off (better given to the TV). |
| ◀◀ Rewind | `J` | On demand: back 15 seconds. |
| ▶ Play | `P` | On demand: pause and resume. On the pay-per-view and TV Shows pages: opens search. On a live channel: nothing. |
| ▶▶ Fast forward | `K` | On demand: forward 15 seconds. |
| ● Record | `R` | Subtitles: off, then each language the show has, then off again. Says **NO SUBTITLES** when it has none. |
| ❚❚ Pause | `P` | The same as Play. |
| ■ Stop | `O` | On demand: stops and returns to where it was started. On a live channel: nothing. |
| Red | `Q` | Channel 2 (Weather). |
| Green | `G` | Channel 3 (pay-per-view). |
| Yellow | `Y` | Channel 4 (Games). |
| Blue | `B` | Channel 5 (TV Shows). |
| 0 to 9 | `0` to `9` | A channel number. It shows in the corner and tunes after a second and a half. When an adult channel asks for its PIN, the digits are the PIN. |
| − Dash | `X` | The channel you were on before. |
| E | `Z` | Tunes the number you typed now, without waiting. |

The colour buttons go to fixed channel numbers. If your server has
something else on channels 2 to 5, they go there.

Any other key is left alone, so typing in a search box still works.

## A keyboard

A keyboard plugged into the TV works with the same keys as the table, plus
the media keys most keyboards have: Play/Pause, Stop, Rewind and Fast
Forward, and Volume up, Volume down and Mute. On a Windows or Mac TV the
Krevon window must be in front.

## Any infrared remote, through a FLIRC

A FLIRC is a small USB infrared receiver that the computer sees as a
keyboard. Plug it into the TV box, teach it which button of your remote
sends which keystroke from the table, and the player reads it like the U2.
The steps, and a script that walks you through teaching every key, are in
`linux/sofabaton_u2_bridge/flirc/README.md` in the source.

## The phone remote

Every TV has a remote page with the U2's buttons, key for key:
`http://<tv-address>:7978/static/remote.html` on a phone on the home
network. Add it to your home screen. The TV's address is the one its
**First-run setup needed** screen showed; a Linux TV set up before
December 2026 uses port 7979 instead of 7978. The TV's own portal, at the
same address, has **Remote** too.

**Typing from the phone.** While the TV shows a search or asks for a name,
a box appears on the phone remote (the page, and the Krevon app's Remote
tab on an iPhone): type there with the phone's keyboard and the words show
on the TV as you type; a name has **Done**. Every TV does this: the Apple
TV in its app, the others on their web screens (TV Shows, PPV, Music,
Studio), which all type on the same keyboard, a row of keys across the
top. For the curious: the TV's `/player/status` carries `typing` (`kind`
search or name, `prompt`, `text`, `secure` for a PIN, whose digits it
never shows) while it asks, and `POST /player/text` with
`{"text": "…", "done": false}` types. A web screen reports itself at
`POST /player/typing` and collects the words from
`GET /player/typing/inbox`.

## Where the players differ

- **Holding a button.** Channel up and down repeat on every TV, and so does
  volume. Holding Rewind or Fast forward scrubs on a Linux or Windows TV;
  on a Mac each press is one 15-second step.
- **Volume.** A Linux or Windows TV changes the computer's volume and shows
  it on screen. A Mac over HDMI can't (see [SofaBaton U2](#sofabaton-u2)).
- **Which window.** A Linux TV reads the U2 and a FLIRC directly, whatever
  is in front, and keeps their keystrokes from reaching the desktop. It
  takes over only input devices whose name contains `sofabaton` or `flirc`;
  a plain keyboard goes through the Krevon window. A Windows or Mac TV reads
  everything through the Krevon window, so that window must be in front.

## When the remote does nothing

See [Remote controls and the TV box](troubleshooting.md#remote-controls-and-the-tv-box)
in Troubleshooting. On a Linux TV, the player's log says at start what reads
the remote: `remote: the bridge runs in the player (SofaBaton / FLIRC)`.

A Linux TV set up before December 2026 may still run the older separate
bridge service (`linux/sofabaton_u2_bridge/install.sh`). It keeps using it,
the player leaves the remote to it, and the log says
`remote: the sofabaton-u2-bridge service drives it on this TV`.
