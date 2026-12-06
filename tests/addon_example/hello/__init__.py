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
