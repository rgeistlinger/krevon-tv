# Add-ons

An add-on is a channel that is not part of Krevon's source. It lives in a
folder of its own on the machines that use it, and Krevon loads it when it
starts. None ship with Krevon, and a Krevon without any behaves exactly as if
this page did not exist: nothing is imported and nothing is logged.

An add-on can do four things:

| It asks for | With | What it gets |
|---|---|---|
| A page | `api.add_page(url, file, on_tv=False)` | One of its files is served under `/static/`. `on_tv=True` marks the page a TV shows as a channel; it loads without a sign-in, like the built-in channel pages. |
| A station | `api.add_station(station_conf, owns)` | A station the server makes sure exists, on a channel number kept for it. |
| A switch | `api.add_feature(key, name, description, channel_hint="", default=False, channels=())` | A card on **Server → Features**. While the switch is off, the stations on `channels` are hidden; their numbers stay kept. |
| A helper on a Linux TV | `api.on_web_channel(owns, session)` | Its code runs for as long as one of its web channels is tuned. |

That is the whole interface.

## Where an add-on goes

An add-on is a Python package: a folder with an `__init__.py` that has a
`register(api)` function. It goes into the add-ons folder, `addons/`, beside
`confs/` and `runtime/`:

```text
addons/
  hello/
    __init__.py
    hello_tv.html
```

The folder name must be a valid Python package name (letters, digits and
`_`). Folders whose name starts with `.` or `_` are skipped. To keep the
add-ons somewhere else, name that folder in the environment variable
`KREVON_ADDONS_DIR`.

**On the server.** The image never contains an add-ons folder. Put yours
beside `docker-compose.yml` and mount it into the container, read-only, with
these lines in `docker-compose.override.yml` (the example file has them):

```yaml
services:
  krevon-master:
    volumes:
      - ./addons:/app/addons:ro
```

The container runs as its own user, so the folder must be readable by
everyone (`chmod -R a+rX addons`). Then restart the server.

**On a Linux TV.** Copy the same package into `addons/` in the player's
folder and restart the player. A TV needs the add-on only if the add-on has a
helper to run there, or a switch the TV should know; the page and the station
come from the server.

`addons/` is ignored by git and left out of the image, so an update never
touches it.

## An example

Channel 90 shows a page that greets the TV. This is
`tests/addon_example/hello/__init__.py`, which the test suite loads as it is
printed here:

```python
"""Hello — an example add-on: channel 90 shows a page that greets the TV."""
PAGE = "/static/hello_tv.html"
STATION = {"network_name": "Hello", "channel_number": 90,
           "network_type": "web", "web_url": PAGE}


def is_hello(station):
    return PAGE in (station.get("web_url") or "")


class Visit:                         # Linux player: one visit to the channel
    def __init__(self, conf):
        self.tv = conf.get("bonjour_name") or "this TV"

    def page_params(self):           # becomes ?tv=... on the page's URL
        return {"tv": self.tv}

    def start(self):                 # the page is on screen
        print("hello,", self.tv)

    def stop(self):                  # the channel was left
        print("goodbye,", self.tv)


def register(api):
    api.add_page(PAGE, "hello_tv.html", on_tv=True)
    api.add_station(STATION, owns=is_hello)
    api.add_feature("hello", "Hello Channel", "A channel that says hello.",
                    channel_hint="Channel 90", default=True, channels=(90,))
    api.on_web_channel(is_hello, lambda station, conf: Visit(conf))
```

`hello_tv.html` in the same folder is an ordinary page; it reads `?tv=` from
its address.

## What each call does

**`api.add_page(url, file, on_tv=False)`.** `url` is a path under `/static/`
that is not one of Krevon's own pages; `file` is a path inside the add-on's
folder. Krevon's own files are looked up first, so an add-on can never
replace one. A TV that follows a server gets the page from the server.

**`api.add_station(station_conf, owns)`.** `station_conf` is the station as
it is first written; it needs at least `network_name` and `channel_number`.
Each time a server starts: if nothing is on that channel, the station is
created. If the station there is the add-on's (`owns(station)` is true) it is
left exactly as it is, whatever its owner renamed it to. If another station
is there, a warning says so and nothing is changed. Nobody can create another
station on the number or move this one off it. A TV that follows a server
never creates stations.

**`api.add_feature(key, name, description, ...)`.** The switch is stored as
`features.<key>` in `main_config.json`. `default` is its value while the
file never mentions it. On a server the switch decides whether the stations
on `channels` are hidden. A TV that follows a server has no switches of its
own, so there a channel is hidden only when the TV's own file says `false`.

**`api.on_web_channel(owns, session)`.** Linux player only. When a web
station for which `owns(station)` is true is tuned,
`session(station, server_conf)` is called. It may return an object with any of
these methods, or `None`:

| Method | When |
|---|---|
| `page_params()` | Before the page loads. The dict it returns is added to the page's address as query parameters. |
| `start()` | The page is on screen. |
| `poll()` | Many times a second while the channel is tuned. It must return at once. |
| `stop()` | The channel was left. Always called once `start()` has been. |

The first failure of a helper is logged once with the add-on's name; the
helper is then left alone until the next tune, except that `stop()` is always
attempted.

The Mac player is a separate project with its own way of carrying a channel
like this; see `Player/KrevonPlayer/AddOns.swift` in its repository.

## When something is wrong

- **An add-on that cannot be loaded** — an import error, no `register`, a
  `register` that raises, a page, channel or switch that is already taken —
  is skipped with one warning that names it. Whatever it had asked for before
  failing is discarded, and the server or TV starts without it.
- **An add-on that was removed.** Its settings stay in `main_config.json` as
  written; the log names the unknown switch once, at INFO. Its station file
  stays too, but the station is hidden while the server does not have its
  page, and one INFO line says so. Put the add-on back and the channel
  returns; or delete the station on the **Stations** page.
- **A loaded add-on** is named in the log once per start:
  `add-ons loaded: hello`.

## Testing an add-on

Point the add-ons folder at a folder of your own for the test, put your
add-on in it, and start the server; the example in `tests/addon_example/`
is a working starting point. The log names every add-on it loads.
