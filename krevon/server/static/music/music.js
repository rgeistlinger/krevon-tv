/* Krevon Music — P1 (browse + play). Player-origin; same-origin
   /library/music/* (synced DB) for browse, /player/music/* for
   playback. d-pad nav via web_key keydown bridge. */
(function () {
  "use strict";
  var API = "";                       // same-origin (player)
  var nav = [];                       // history stack of render fns
  var focusables = [];                // current focusable els (with r,c)
  var fi = 0;                         // focus index
  var queue = [];                     // current play queue [{path,title,artist,album,art}]
  var npPos = -1;

  // ---- helpers --------------------------------------------------------
  function el(tag, cls, txt) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (txt != null) e.textContent = txt;
    return e;
  }
  // Inline vector transport icons (square viewBox, fill=currentColor).
  // Font glyphs render as stretched color-emoji in the Qt WebView;
  // SVG paths scale crisply and inherit the text color.
  var ICO = {
    play:  ["M8 5v14l11-7z"],
    pause: ["M6 5h3.5v14H6z", "M14.5 5H18v14h-3.5z"],
    prev:  ["M6 6h2.4v12H6z", "M20 6v12l-9.5-6z"],
    next:  ["M15.6 6H18v12h-2.4z", "M4 6v12l9.5-6z"],
    search: ["M10 3a7 7 0 015.29 11.6l4.55 4.55-1.41 1.41-4.55-4.55"
             + "A7 7 0 1110 3zm0 2a5 5 0 100 10 5 5 0 000-10z"]
  };
  // Stroke-style icons (outlined arrows read better than filled
  // blobs for shuffle/repeat). fill:none, stroke:currentColor.
  var ICO_S = {
    shuffle: ["M3 7h4c1.5 0 2.4.8 3.3 2.1l3.4 5.8c.9 1.3 1.8 2.1 3.3 2.1H21",
              "M3 17h4c1.5 0 2.4-.8 3.3-2.1l3.4-5.8C14.6 7.8 15.5 7 17 7H21",
              "M18 4l3 3-3 3", "M18 14l3 3-3 3"],
    repeat: ["M7 7h10a4 4 0 014 4v1", "M17 3l4 4-4 4",
             "M17 17H7a4 4 0 01-4-4v-1", "M7 21l-4-4 4-4"],
    repeat1: ["M7 7h10a4 4 0 014 4v1", "M17 3l4 4-4 4",
              "M17 17H7a4 4 0 01-4-4v-1", "M7 21l-4-4 4-4",
              "M11 10.5l1.6-1V15"]
  };
  function svgIcon(name) {
    var ns = "http://www.w3.org/2000/svg";
    var s = document.createElementNS(ns, "svg");
    s.setAttribute("viewBox", "0 0 24 24");
    s.setAttribute("class", "ico");
    var stroke = ICO_S[name];
    (stroke || ICO[name] || []).forEach(function (d) {
      var p = document.createElementNS(ns, "path");
      p.setAttribute("d", d);
      if (stroke) {
        p.setAttribute("fill", "none");
        p.setAttribute("stroke", "currentColor");
        p.setAttribute("stroke-width", "2");
        p.setAttribute("stroke-linecap", "round");
        p.setAttribute("stroke-linejoin", "round");
      } else {
        p.setAttribute("fill", "currentColor");
        p.setAttribute("fill-rule", "evenodd");
      }
      s.appendChild(p);
    });
    return s;
  }
  function setIco(elm, name) {
    elm.textContent = "";
    elm.appendChild(svgIcon(name));
  }
  function playButton() {
    var b = el("button", "btn f");
    b.appendChild(svgIcon("play"));
    b.appendChild(document.createTextNode(" Play"));
    return b;
  }
  function bclass(i) { return "b" + (i % 8); }
  function artBox(posterUrl, idx, round) {
    var a = el("div", "art " + bclass(idx) + (round ? " round" : ""));
    if (posterUrl) {
      var img = new Image();
      img.src = posterUrl;
      img.onerror = function () { img.remove(); };
      a.appendChild(img);
    }
    return a;
  }
  function fmt(s) {
    s = Math.max(0, Math.floor(s || 0));
    var m = Math.floor(s / 60), x = s % 60;
    return m + ":" + (x < 10 ? "0" : "") + x;
  }
  async function jget(path) {
    var r = await fetch(API + path, { headers: { "Accept": "application/json" } });
    if (!r.ok) throw new Error(path + " -> " + r.status);
    return r.json();
  }
  async function jpost(path, body) {
    var r = await fetch(API + path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: body ? JSON.stringify(body) : "{}"
    });
    return r.ok ? r.json() : null;
  }
  async function jdel(path) {
    var r = await fetch(API + path, { method: "DELETE" });
    return r.ok ? (r.json().catch(function () { return {}; })) : null;
  }
  async function jput(path, body) {
    var r = await fetch(API + path, {
      method: "PUT", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {})
    });
    return r.ok ? r.json() : null;
  }
  function setCrumbs(html) { document.getElementById("crumbs").innerHTML = html; }

  // ---- focus / d-pad --------------------------------------------------
  function collectFocus() {
    // The now-playing bar is DISPLAY-ONLY — transport is the
    // remote's Play/Pause + ⏪/⏩ buttons (wired server-side, like
    // PPV). d-pad only browses the library.
    var modal = document.getElementById("modal");
    var root = (modal && modal.classList.contains("on"))
      ? document.getElementById("modal-sheet")
      : document.querySelector(".screen.on");
    focusables = root ? Array.prototype.slice.call(root.querySelectorAll(".f")) : [];
    // Header search is a GLOBAL focusable (reachable from any screen,
    // sits at row -1 so "up" from the top content row lands on it).
    // Excluded while a modal/OSK is open.
    // The whole now-playing bar (shuffle · prev · play/pause · next ·
    // repeat) is d-pad reachable: it's a global focus row that
    // tagBarFocus places just below the screen's content. (Remote
    // media keys still work too — this is additive.)
    if (!(modal && modal.classList.contains("on"))) {
      var hs = document.getElementById("hdr-search");
      if (hs) focusables.push(hs);
      // Bar is hidden on the full Now Playing screen — don't make
      // its (invisible) controls focusable there; s-np has its own.
      if (!document.getElementById("s-np").classList.contains("on")) {
        var bar = document.querySelectorAll("#bar .fb");
        Array.prototype.forEach.call(bar, function (e) {
          focusables.push(e);
        });
      }
    }
    if (fi >= focusables.length) fi = focusables.length - 1;
    if (fi < 0) fi = 0;
    paintFocus();
  }
  function paintFocus() {
    focusables.forEach(function (e, i) {
      e.classList.toggle("focus", i === fi);
    });
    var cur = focusables[fi];
    if (cur && cur.scrollIntoView) cur.scrollIntoView({ block: "nearest" });
  }
  function move(dx, dy) {
    if (!focusables.length) return;
    var cur = focusables[fi];
    var cr = +cur.dataset.r;
    var cb = cur.getBoundingClientRect();
    var cx = cb.left + cb.width / 2;
    var best = -1, bestScore = 1e15;
    if (dy) {
      // Step to the NEAREST row in the dy direction, then pick the
      // key/card physically closest in x — so "up" from a key lands
      // on the one visually above it, regardless of how many keys
      // each row has (fixes the staggered-keyboard nav).
      var targetRow = null;
      focusables.forEach(function (e) {
        var r = +e.dataset.r;
        if (dy > 0 && r > cr && (targetRow === null || r < targetRow)) targetRow = r;
        if (dy < 0 && r < cr && (targetRow === null || r > targetRow)) targetRow = r;
      });
      if (targetRow === null) return;
      focusables.forEach(function (e, i) {
        if (+e.dataset.r !== targetRow) return;
        var b = e.getBoundingClientRect();
        var score = Math.abs(b.left + b.width / 2 - cx);
        if (score < bestScore) { bestScore = score; best = i; }
      });
    } else {
      // Same row, nearest neighbour in the dx direction by x.
      focusables.forEach(function (e, i) {
        if (i === fi || +e.dataset.r !== cr) return;
        var b = e.getBoundingClientRect();
        var ex = b.left + b.width / 2;
        if (dx > 0 && ex <= cx) return;
        if (dx < 0 && ex >= cx) return;
        var score = Math.abs(ex - cx);
        if (score < bestScore) { bestScore = score; best = i; }
      });
    }
    if (best >= 0) { fi = best; paintFocus(); }
  }
  function activate() {
    var e = focusables[fi];
    if (e && e._action) e._action();
  }
  function goBack() {
    var modal = document.getElementById("modal");
    if (modal && modal.classList.contains("on")) { closeModal(); return; }
    if (nav.length > 1) { nav.pop(); nav[nav.length - 1](); }
  }
  // ---- modal layer (add-to-playlist picker / on-screen keyboard) ----
  function openModal(buildFn) {
    var sheet = document.getElementById("modal-sheet");
    sheet.innerHTML = "";
    buildFn(sheet);
    document.getElementById("modal").classList.add("on");
    fi = 0; collectFocus();
  }
  function closeModal() {
    document.getElementById("modal").classList.remove("on");
    var sh = document.getElementById("modal-sheet");
    sh.innerHTML = "";
    sh.classList.remove("osk-sheet");
    fi = 0; collectFocus();
  }
  function toast(msg) {
    var t = el("div", null, msg);
    t.style.cssText = "position:absolute;left:50%;bottom:calc(var(--bar) + 30px);"
      + "transform:translateX(-50%);background:var(--accent);color:var(--accent-fg);"
      + "font-weight:800;padding:14px 28px;border-radius:999px;font-size:22px;z-index:60";
    document.getElementById("stage").appendChild(t);
    setTimeout(function () { t.remove(); }, 2200);
  }
  // d-pad on-screen keyboard. cb(text) on Done; Back/Cancel aborts.
  function oskPrompt(title, initial, cb) {
    var buf = initial || "";
    openModal(function (sheet) {
      sheet.classList.add("osk-sheet");
      sheet.appendChild(el("h2", null, title));
      var field = el("div", "osk-field", buf || " ");
      sheet.appendChild(field);
      // Physical-keyboard layout: uniform keys, staggered rows, a
      // wide spacebar + Shift/⌫. d-pad nav is geometric (see move())
      // so up/down lands on the key visually above/below regardless
      // of how many keys a row has.
      var grid = el("div", "osk");
      var caps = false;
      var letterKeys = [];
      function refresh() { field.textContent = buf || " "; }
      function applyCaps() {
        letterKeys.forEach(function (o) {
          o.el.textContent = caps ? o.k.toUpperCase() : o.k;
        });
      }
      function addKey(rowEl, label, r, cls, action) {
        var kb = el("div", "osk-key f" + (cls ? " " + cls : ""), label);
        kb.dataset.r = r; kb.dataset.c = rowEl.children.length;
        kb._action = action;
        rowEl.appendChild(kb);
        return kb;
      }
      function letterRow(rowStr, r, rowCls) {
        var rowEl = el("div", "osk-row" + (rowCls ? " " + rowCls : ""));
        rowStr.split("").forEach(function (k) {
          var kb = addKey(rowEl, k, r, null, function () {
            buf += caps && k >= "a" && k <= "z" ? k.toUpperCase() : k;
            refresh();
          });
          if (k >= "a" && k <= "z") letterKeys.push({ el: kb, k: k });
        });
        grid.appendChild(rowEl);
      }
      letterRow("1234567890", 0);
      letterRow("qwertyuiop", 1);
      letterRow("asdfghjkl", 2, "r-asdf");
      var r3 = el("div", "osk-row");
      var sh = addKey(r3, "⇧ Shift", 3, "k-shift shiftkey", function () {
        caps = !caps; sh.classList.toggle("on", caps); applyCaps();
      });
      "zxcvbnm".split("").forEach(function (k) {
        var kb = addKey(r3, k, 3, null, function () {
          buf += caps ? k.toUpperCase() : k; refresh();
        });
        letterKeys.push({ el: kb, k: k });
      });
      addKey(r3, "⌫", 3, "k-back", function () {
        buf = buf.slice(0, -1); refresh();
      });
      grid.appendChild(r3);
      var r4 = el("div", "osk-row");
      addKey(r4, "Cancel", 4, "k-act", function () { closeModal(); });
      addKey(r4, "space", 4, "k-space", function () {
        buf += " "; refresh();
      });
      addKey(r4, "Done", 4, "k-act go", function () {
        var v = buf.trim();
        if (v) { closeModal(); cb(v); }
      });
      grid.appendChild(r4);
      sheet.appendChild(grid);
    });
  }
  document.addEventListener("keydown", function (ev) {
    switch (ev.key) {
      case "ArrowUp": move(0, -1); ev.preventDefault(); break;
      case "ArrowDown": move(0, 1); ev.preventDefault(); break;
      case "ArrowLeft": move(-1, 0); ev.preventDefault(); break;
      case "ArrowRight": move(1, 0); ev.preventDefault(); break;
      case "Enter": activate(); ev.preventDefault(); break;
      case "Backspace": case "Escape": goBack(); ev.preventDefault(); break;
    }
  });

  // ---- screen plumbing ------------------------------------------------
  function showScreen(id) {
    ["s-home", "s-list", "s-detail", "s-np"].forEach(function (s) {
      document.getElementById(s).classList.toggle("on", s === id);
    });
    // Full Now Playing replaces the mini bar — hide it while s-np
    // is up; it returns when you back out to any other screen.
    document.getElementById("bar").style.display =
      (id === "s-np") ? "none" : "";
  }
  function rowsFromGrid(container, cols, startRow) {
    // assign data-r/data-c to .f children for 2D nav
    var items = container.querySelectorAll(".f");
    items.forEach(function (e, i) {
      e.dataset.r = startRow + Math.floor(i / cols);
      e.dataset.c = i % cols;
    });
    return startRow + Math.ceil(items.length / cols);
  }
  function tagBarFocus(baseRow) {
    var b = document.querySelectorAll("#bar .fb");
    b.forEach(function (e, i) { e.dataset.r = baseRow; e.dataset.c = i; });
  }

  // ---- HOME -----------------------------------------------------------
  async function renderHome() {
    showScreen("s-home");
    var h = new Date().getHours();
    var greet = h < 12 ? "Good morning" : h < 18 ? "Good afternoon" : "Good evening";
    setCrumbs("Home");
    var s = document.getElementById("s-home");
    s.innerHTML = "";
    s.appendChild(el("h1", null, greet));
    var g = el("div", "grid g-home");
    function tile(icon, label, sub, cls, act) {
      var c = el("div", "card home-tile f " + cls);
      c.appendChild(el("div", "big", icon));
      var t = el("div"); t.appendChild(document.createTextNode(label));
      var sp = el("span", "sub", " " + sub); t.appendChild(el("br"));
      t.appendChild(sp); c.appendChild(t);
      c._action = act; return c;
    }
    var counts = { artists: "", albums: "", playlists: "" };
    var recent = [];
    var libraryEmpty = false;
    try {
      var a = await jget("/library/music/artists?limit=1");
      var b = await jget("/library/music/albums?limit=1");
      counts.artists = (a.total || 0) + " artists";
      counts.albums = (b.total || 0) + " albums";
      libraryEmpty = !(a.total || 0) && !(b.total || 0);
      var pl = await jget("/library/music/playlists");
      var pn = (pl.playlists || []).length;
      counts.playlists = pn + (pn === 1 ? " playlist" : " playlists");
      var rj = await jget("/library/music/recent");
      recent = ((rj && rj.recent) || []).slice(0, 4);
    } catch (e) {}
    g.appendChild(tile("♫", "Artists", counts.artists, "ht1", openArtists));
    g.appendChild(tile("▦", "Albums", counts.albums, "ht2", openAlbums));
    g.appendChild(tile("☰", "Playlists", counts.playlists || "your mixes",
      "ht3", openPlaylists));
    s.appendChild(g);
    // A new install has no music yet (this channel exists from the
    // first start): say what to do instead of showing three zeroes.
    if (libraryEmpty) {
      s.appendChild(el("div", "loading",
        "No music in the library yet. On the server's web page, open " +
        "Library Admin and add your music folder — it shows up here " +
        "after the next library scan."));
    }
    var r = rowsFromGrid(g, 3, 0);
    if (recent.length) {
      s.appendChild(el("h2", null, "Recently played"));
      var rg = el("div", "grid g-cards");
      recent.forEach(function (it, i) {
        var c = el("div", "card f");
        c.appendChild(artBox(it.art, i, it.kind === "artist"));
        c.appendChild(el("div", "ttl", it.title));
        c.appendChild(el("div", "meta",
          it.kind === "artist" ? "Artist" : "Playlist"));
        c._action = function () {
          if (it.kind === "artist") openArtist(it.ref);
          else openPlaylist(Number(it.ref));
        };
        rg.appendChild(c);
      });
      s.appendChild(rg);
      r = rowsFromGrid(rg, 4, r);
    }
    tagBarFocus(r);
    fi = 0; collectFocus();
  }

  // ---- NOW PLAYING (full-art view; same controls as the bar) -------
  function openNowPlaying() {
    showScreen("s-np");
    setCrumbs("Now Playing");
    var s = document.getElementById("s-np");
    s.innerHTML = "";
    var art = el("div"); art.id = "npx-art";
    var t = el("div"); t.id = "npx-t";
    var a = el("div"); a.id = "npx-a";
    var scrub = el("div"); scrub.id = "npx-scrub";
    var cur = el("span", null, "0:00"); cur.id = "npx-cur";
    var bar = el("div"); bar.id = "npx-bar";
    var fill = document.createElement("i"); fill.id = "npx-fill";
    bar.appendChild(fill);
    var dur = el("span", null, "0:00"); dur.id = "npx-dur";
    scrub.appendChild(cur); scrub.appendChild(bar); scrub.appendChild(dur);
    var ctrls = el("div"); ctrls.id = "npx-ctrls";
    function k(id, cls, action) {
      var e = el("div", "npx-k f" + (cls ? " " + cls : ""));
      if (id) e.id = id;
      e._action = action;
      return e;
    }
    var shuf = k("npx-shuf", null, toggleShuffle);
    var prev = k(null, null, musicPrev);
    var playb = k("npx-btn", "npx-play", togglePause);
    var next = k(null, null, musicNext);
    var rep = k("npx-rep", null, cycleRepeat);
    setIco(prev, "prev"); setIco(next, "next");
    [shuf, prev, playb, next, rep].forEach(function (e, i) {
      e.dataset.r = 1; e.dataset.c = i; ctrls.appendChild(e);
    });
    s.appendChild(art); s.appendChild(t); s.appendChild(a);
    s.appendChild(scrub); s.appendChild(ctrls);
    paintNowPlaying(); paintShuffle(); paintRepeat();
    tagBarFocus(2);
    fi = 2; collectFocus();  // default focus = play/pause
  }

  // ---- SEARCH ---------------------------------------------------------
  function openSearch() {
    oskPrompt("Search music", "", function (q) { runSearch(q); });
  }
  function searchTrackObj(t) {
    return {
      path: t.realpath, title: t.track_title || "Untitled",
      artist: t.artist, album: t.album, art: t.album_art_url,
      entry_id: t.id != null ? t.id : t.entry_id,
      track_number: t.track_number, duration: t.duration
    };
  }
  async function runSearch(q) {
    listLoading();
    var data;
    try {
      data = await jget("/library/music/search?q=" +
        encodeURIComponent(q) + "&limit=40");
    } catch (e) { return errScreen("Search failed."); }
    setCrumbs("Home › <b>Search</b> · “" + esc(q) + "”");
    var s = document.getElementById("s-list"); s.innerHTML = "";
    s.appendChild(el("h1", null, "Results for “" + q + "”"));
    var artists = data.artists || [], albums = data.albums || [],
        tracks = data.tracks || [];
    if (!artists.length && !albums.length && !tracks.length) {
      s.appendChild(el("div", "loading",
        "No matches for “" + q + "”. Press Back and try again."));
      fi = 0; collectFocus(); return;
    }
    var row = 0;
    if (artists.length) {
      s.appendChild(el("h2", null, "Artists"));
      var ga = el("div", "grid g-cards");
      artists.forEach(function (a, i) {
        var c = el("div", "card f");
        c.appendChild(artBox(a.poster_url, i, true));
        c.appendChild(el("div", "ttl", a.artist || a.artist_key || "Unknown"));
        c.appendChild(el("div", "meta", (a.album_count || 0) + " albums"));
        c._action = function () { openArtist(a.artist || a.artist_key); };
        ga.appendChild(c);
      });
      s.appendChild(ga);
      row = rowsFromGrid(ga, 4, row);
    }
    if (albums.length) {
      s.appendChild(el("h2", null, "Albums"));
      var gb = el("div", "grid g-cards");
      albums.forEach(function (a, i) {
        var c = el("div", "card f");
        c.appendChild(artBox(a.poster_url, i, false));
        c.appendChild(el("div", "ttl", a.album || "Unknown"));
        c.appendChild(el("div", "meta", a.artist || ""));
        c._action = function () {
          openArtist(a.artist || a.artist_key, a.album_raw || a.album);
        };
        gb.appendChild(c);
      });
      s.appendChild(gb);
      row = rowsFromGrid(gb, 4, row);
    }
    if (tracks.length) {
      s.appendChild(el("h2", null, "Songs"));
      var plays = tracks.map(searchTrackObj);
      var tl = el("div", "tracks");
      plays.forEach(function (t, i) {
        var wrap = el("div", "trkwrap");
        var r = el("div", "trk f");
        r.appendChild(el("div", "n", String(t.track_number || (i + 1))));
        var mid = el("div", null, t.title);
        if (t.artist) {
          mid.appendChild(el("div", "meta",
            t.artist + (t.album ? " · " + t.album : "")));
        }
        r.appendChild(mid);
        r.appendChild(el("div", "d", t.duration ? fmt(t.duration) : ""));
        r._action = function () { play(plays, i); };
        var add = el("div", "rowbtn f", "＋");
        add._action = function () {
          if (t.entry_id != null) openAddPicker([t.entry_id], t.title);
        };
        r.dataset.r = row + i; r.dataset.c = 0;
        add.dataset.r = row + i; add.dataset.c = 1;
        wrap.appendChild(r); wrap.appendChild(add);
        tl.appendChild(wrap);
      });
      s.appendChild(tl);
      row += plays.length;
    }
    tagBarFocus(row);
    fi = 0; collectFocus();
  }

  // ---- LIST (artists / albums) ---------------------------------------
  function listLoading() {
    showScreen("s-list");
    var s = document.getElementById("s-list");
    s.innerHTML = "<h1>Loading…</h1><div class='loading'>Fetching your library…</div>";
  }
  async function openArtists() {
    listLoading();
    var data;
    try { data = await jget("/library/music/artists?limit=120"); }
    catch (e) { return errScreen("Couldn't load artists."); }
    setCrumbs("Home › <b>Artists</b>");
    var s = document.getElementById("s-list"); s.innerHTML = "";
    s.appendChild(el("h1", null, "Artists"));
    var g = el("div", "grid g-cards");
    (data.artists || []).forEach(function (a, i) {
      var c = el("div", "card f");
      c.appendChild(artBox(a.poster_url, i, true));
      c.appendChild(el("div", "ttl", a.artist || a.artist_key || "Unknown"));
      c.appendChild(el("div", "meta", (a.album_count || 0) + " albums"));
      c._action = function () { openArtist(a.artist || a.artist_key); };
      g.appendChild(c);
    });
    s.appendChild(g);
    var r = rowsFromGrid(g, 4, 0); tagBarFocus(r);
    fi = 0; collectFocus();
  }
  async function openAlbums() {
    listLoading();
    var data;
    try { data = await jget("/library/music/albums?limit=120"); }
    catch (e) { return errScreen("Couldn't load albums."); }
    setCrumbs("Home › <b>Albums</b>");
    var s = document.getElementById("s-list"); s.innerHTML = "";
    s.appendChild(el("h1", null, "Albums"));
    var g = el("div", "grid g-cards");
    (data.albums || []).forEach(function (a, i) {
      var c = el("div", "card f");
      c.appendChild(artBox(a.poster_url, i, false));
      c.appendChild(el("div", "ttl", a.album || "Unknown"));
      c.appendChild(el("div", "meta", a.artist || ""));
      c._action = function () {
        openArtist(a.artist || a.artist_key, a.album_raw || a.album);
      };
      g.appendChild(c);
    });
    s.appendChild(g);
    var r = rowsFromGrid(g, 4, 0); tagBarFocus(r);
    fi = 0; collectFocus();
  }

  // ---- PLAYLISTS ------------------------------------------------------
  async function openPlaylists() {
    listLoading();
    var data;
    try { data = await jget("/library/music/playlists"); }
    catch (e) { return errScreen("Couldn't load playlists."); }
    setCrumbs("Home › <b>Playlists</b>");
    var s = document.getElementById("s-list"); s.innerHTML = "";
    s.appendChild(el("h1", null, "Playlists"));
    var g = el("div", "grid g-cards");
    var pls = data.playlists || [];
    pls.forEach(function (p, i) {
      var c = el("div", "card f");
      c.appendChild(artBox(p.poster_url, i, false));
      c.appendChild(el("div", "ttl", p.name));
      c.appendChild(el("div", "meta",
        (p.track_count || 0) + (p.track_count === 1 ? " song" : " songs")));
      c._action = function () { openPlaylist(p.id); };
      g.appendChild(c);
    });
    var nw = el("div", "card f");
    var box = artBox(null, 1, false);
    box.style.fontSize = "44px"; box.textContent = "＋";
    c_center(box);
    nw.appendChild(box);
    nw.appendChild(el("div", "ttl", "New playlist"));
    nw.appendChild(el("div", "meta", "name it on screen"));
    nw._action = function () {
      oskPrompt("Name the playlist", "", async function (name) {
        await jpost("/library/music/playlists", { name: name });
        openPlaylists();
      });
    };
    g.appendChild(nw);
    s.appendChild(g);
    var r = rowsFromGrid(g, 4, 0); tagBarFocus(r);
    fi = 0; collectFocus();
  }
  function c_center(box) {
    box.style.alignItems = "center";
    box.style.justifyContent = "center";
  }

  async function openPlaylist(pid) {
    listLoading();
    var d;
    try { d = await jget("/library/music/playlists/" + pid); }
    catch (e) { return errScreen("Couldn't load that playlist."); }
    setCrumbs("Playlists › <b>" + esc(d.name) + "</b>");
    var s = document.getElementById("s-detail"); s.innerHTML = "";
    showScreen("s-detail");
    var tracks = (d.tracks || []).map(function (t) {
      return {
        path: t.realpath, title: t.track_title || "Untitled",
        artist: t.artist, album: t.album, art: t.art,
        entry_id: t.entry_id, duration: t.duration,
        position: t.position
      };
    });
    var head = el("div", "albhead");
    head.appendChild(artBox(d.tracks && d.tracks[0] && d.tracks[0].art, 0, false));
    var info = el("div", "info");
    info.appendChild(el("div", "sub", "PLAYLIST"));
    info.appendChild(el("h1", null, d.name));
    info.appendChild(el("div", "sub", tracks.length +
      (tracks.length === 1 ? " song" : " songs")));
    var br = el("div", "btnrow");
    var pb = playButton();
    pb._action = function () {
      if (tracks.length) {
        play(tracks, 0);
        recordRecent("playlist", pid, d.name,
          d.tracks && d.tracks[0] && d.tracks[0].art);
      } else { toast("Playlist is empty"); }
    };
    var rn = el("button", "btn sec f", "✎ Rename");
    rn._action = function () {
      oskPrompt("Rename playlist", d.name, async function (name) {
        await jput("/library/music/playlists/" + pid, { name: name });
        openPlaylist(pid);
      });
    };
    var dl = el("button", "btn sec f", "🗑 Delete");
    dl._action = async function () {
      await jdel("/library/music/playlists/" + pid);
      toast("Deleted “" + d.name + "”");
      goBack();
    };
    br.appendChild(pb); br.appendChild(rn); br.appendChild(dl);
    info.appendChild(br); head.appendChild(info); s.appendChild(head);

    var tl = el("div", "tracks");
    if (!tracks.length) {
      tl.appendChild(el("div", "loading",
        "Empty — add songs from an album or track."));
    }
    tracks.forEach(function (t, i) {
      var wrap = el("div", "trkwrap");
      var row = el("div", "trk f");
      row.appendChild(el("div", "n", String(i + 1)));
      row.appendChild(el("div", null,
        t.title + (t.artist ? "  ·  " + t.artist : "")));
      row.appendChild(el("div", "d", t.duration ? fmt(t.duration) : ""));
      row._action = function () { play(tracks, i); };
      var rm = el("div", "rowbtn f", "－");
      rm._action = async function () {
        await jdel("/library/music/playlists/" + pid +
          "/tracks/" + t.position);
        openPlaylist(pid);
      };
      row.dataset.r = 1 + i; row.dataset.c = 0;
      rm.dataset.r = 1 + i; rm.dataset.c = 1;
      wrap.appendChild(row); wrap.appendChild(rm);
      tl.appendChild(wrap);
    });
    s.appendChild(tl);
    pb.dataset.r = 0; pb.dataset.c = 0;
    rn.dataset.r = 0; rn.dataset.c = 1;
    dl.dataset.r = 0; dl.dataset.c = 2;
    tagBarFocus(1 + tracks.length);
    fi = 0; collectFocus();
  }

  // ---- DETAIL (artist → albums; or jump to one album) ----------------
  async function openArtist(name, focusAlbumRaw) {
    listLoading();
    var d;
    try { d = await jget("/library/music/artists/" + encodeURIComponent(name)); }
    catch (e) { return errScreen("Couldn't load " + name + "."); }
    if (focusAlbumRaw) {
      var alb = (d.albums || []).filter(function (x) {
        return (x.album_raw || x.album) === focusAlbumRaw;
      })[0] || (d.albums || [])[0];
      return renderAlbum(d, alb);
    }
    setCrumbs("Artists › <b>" + esc(d.artist) + "</b>");
    var s = document.getElementById("s-detail"); s.innerHTML = "";
    showScreen("s-detail");
    var head = el("div", "albhead");
    head.appendChild(artBox(d.poster_url, 0, true));
    var info = el("div", "info");
    info.appendChild(el("div", "sub", "ARTIST"));
    info.appendChild(el("h1", null, d.artist));
    info.appendChild(el("div", "sub",
      (d.album_count || 0) + " albums · " + (d.track_count || 0) + " songs"));
    var br = el("div", "btnrow");
    var allTracks = [];
    (d.albums || []).forEach(function (al) {
      (al.tracks || []).forEach(function (t) {
        allTracks.push(trackObj(t, d.artist, al.album, al.album_art_url));
      });
    });
    var pb = playButton();
    pb._action = function () {
      play(allTracks, 0);
      recordRecent("artist", d.artist || d.artist_key, d.artist,
        d.poster_url);
    };
    br.appendChild(pb);
    info.appendChild(br);
    head.appendChild(info);
    s.appendChild(head);
    s.appendChild(el("h2", null, "Albums"));
    var g = el("div", "grid g-cards");
    (d.albums || []).forEach(function (al, i) {
      var c = el("div", "card f");
      c.appendChild(artBox(al.album_art_url, i, false));
      c.appendChild(el("div", "ttl", al.album));
      c.appendChild(el("div", "meta", (al.tracks || []).length + " songs"));
      c._action = function () {
        // Push the album view so Back returns to THIS artist's
        // album list (not all-artists). renderAlbum stays unwrapped
        // so the jump-straight-to-album path isn't double-pushed.
        nav.push(function () { renderAlbum(d, al); });
        renderAlbum(d, al);
      };
      g.appendChild(c);
    });
    s.appendChild(g);
    // row 0 = play button; albums grid starts row 1
    pb.dataset.r = 0; pb.dataset.c = 0;
    var r = rowsFromGrid(g, 4, 1); tagBarFocus(r);
    fi = 0; collectFocus();
  }

  function renderAlbum(d, al) {
    showScreen("s-detail");
    setCrumbs("Artists › " + esc(d.artist) + " › <b>" + esc(al.album) + "</b>");
    var s = document.getElementById("s-detail"); s.innerHTML = "";
    var tracks = (al.tracks || []).map(function (t) {
      return trackObj(t, d.artist, al.album, al.album_art_url);
    });
    var head = el("div", "albhead");
    head.appendChild(artBox(al.album_art_url, 0, false));
    var info = el("div", "info");
    info.appendChild(el("div", "sub", "ALBUM"));
    info.appendChild(el("h1", null, al.album));
    info.appendChild(el("div", "sub",
      d.artist + " · " + tracks.length + " songs"));
    var br = el("div", "btnrow");
    var pb = playButton();
    pb._action = function () { play(tracks, 0); };
    var ab = el("button", "btn sec f", "＋ Add to playlist");
    ab._action = function () {
      openAddPicker(tracks.map(function (t) { return t.entry_id; })
        .filter(function (x) { return x != null; }),
        al.album);
    };
    br.appendChild(pb); br.appendChild(ab); info.appendChild(br);
    head.appendChild(info); s.appendChild(head);
    var tl = el("div", "tracks");
    tracks.forEach(function (t, i) {
      var wrap = el("div", "trkwrap");
      var row = el("div", "trk f");
      row.appendChild(el("div", "n", String(t.track_number || (i + 1))));
      row.appendChild(el("div", null, t.title));
      row.appendChild(el("div", "d", t.duration ? fmt(t.duration) : ""));
      row._action = function () { play(tracks, i); };
      var add = el("div", "rowbtn f", "＋");
      add._action = function () {
        if (t.entry_id != null) openAddPicker([t.entry_id], t.title);
      };
      row.dataset.r = 1 + i; row.dataset.c = 0;
      add.dataset.r = 1 + i; add.dataset.c = 1;
      wrap.appendChild(row); wrap.appendChild(add);
      tl.appendChild(wrap);
    });
    s.appendChild(tl);
    pb.dataset.r = 0; pb.dataset.c = 0;
    ab.dataset.r = 0; ab.dataset.c = 1;
    tagBarFocus(1 + tracks.length);
    fi = 0; collectFocus();
  }

  // ---- add-to-playlist picker ----------------------------------------
  function openAddPicker(entryIds, label) {
    if (!entryIds || !entryIds.length) { toast("Nothing to add"); return; }
    openModal(function (sheet) {
      sheet.appendChild(el("h2", null, "Add " +
        (entryIds.length === 1 ? "“" + (label || "track") + "”"
          : entryIds.length + " songs") + " to…"));
      var nw = el("div", "pl-row f");
      nw.appendChild(el("div", null, "＋ New playlist"));
      nw.appendChild(el("div", "pm", "name it"));
      nw._action = function () {
        oskPrompt("Name the playlist", "", async function (name) {
          var r = await jpost("/library/music/playlists", { name: name });
          var pid = r && r.playlist && r.playlist.id;
          if (pid) {
            await jpost("/library/music/playlists/" + pid + "/tracks",
              { entry_ids: entryIds });
            toast("Added to " + name);
          } else { toast("Couldn't create playlist"); }
        });
      };
      sheet.appendChild(nw);
      jget("/library/music/playlists").then(function (d) {
        (d.playlists || []).forEach(function (p) {
          var row = el("div", "pl-row f");
          row.appendChild(el("div", null, p.name));
          row.appendChild(el("div", "pm", (p.track_count || 0) + " songs"));
          row._action = async function () {
            var res = await jpost(
              "/library/music/playlists/" + p.id + "/tracks",
              { entry_ids: entryIds });
            toast(res && res.added
              ? "Added to " + p.name
              : "Already in " + p.name);
            closeModal();
          };
          sheet.appendChild(row);
        });
        var items = sheet.querySelectorAll(".f");
        items.forEach(function (e, i) { e.dataset.r = i; e.dataset.c = 0; });
        collectFocus();
      });
    });
  }

  function trackObj(t, artist, album, art) {
    return {
      path: t.realpath, title: t.track_title || t.title || "Untitled",
      artist: artist, album: album, art: art,
      entry_id: t.id != null ? t.id : t.entry_id,
      track_number: t.track_number, duration: t.duration
    };
  }
  function esc(x) {
    return String(x == null ? "" : x).replace(/[&<>]/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;" }[c];
    });
  }
  function errScreen(msg) {
    showScreen("s-list");
    document.getElementById("s-list").innerHTML =
      "<h1>Hmm.</h1><div class='loading'>" + esc(msg) +
      " Press Back and try again.</div>";
    fi = 0; collectFocus();
  }

  // ---- playback -------------------------------------------------------
  // Recently played is master-global (artists + playlists you hit
  // Play on). Fire-and-forget; clicking a recent entry navigates
  // there (not auto-play).
  function recordRecent(kind, ref, title, art) {
    if (!ref || !title) return;
    jpost("/library/music/recent", {
      kind: kind, ref: String(ref), title: title, art: art || null
    });
  }
  async function play(tracks, startIndex) {
    queue = tracks;
    await jpost("/player/music/play", {
      tracks: tracks.map(function (t) {
        return { path: t.path, title: t.title, artist: t.artist, album: t.album };
      }),
      start_index: startIndex || 0
    });
    npPos = startIndex || 0;
    paintNowPlaying();
    openNowPlaying();   // hitting Play jumps straight to the full view
  }
  function setNP(artId, tId, aId, t) {
    var artEl = document.getElementById(artId);
    if (!artEl) return;
    artEl.innerHTML = "";
    document.getElementById(tId).textContent =
      t ? t.title : "Nothing playing";
    document.getElementById(aId).textContent = t
      ? ((t.artist || "") + (t.album ? " — " + t.album : ""))
      : "Pick a song to start";
    if (t && t.art) {
      var img = new Image(); img.src = t.art;
      img.onerror = function () { img.remove(); };
      artEl.appendChild(img);
    }
  }
  function paintNowPlaying() {
    var t = queue[npPos];
    setNP("np-art", "np-t", "np-a", t);          // bar
    setNP("npx-art", "npx-t", "npx-a", t);       // Now Playing screen
  }
  document.getElementById("np-btn").addEventListener("click", togglePause);
  function togglePause() { jpost("/player/music/pause"); }
  function musicPrev() { jpost("/player/music/prev"); }
  function musicNext() { jpost("/player/music/next"); }
  var shufOn = false, repMode = "off";
  var REP_NEXT = { off: "all", all: "one", one: "off" };
  function toggleShuffle() {
    shufOn = !shufOn; paintShuffle();
    jpost("/player/music/shuffle", { on: shufOn });
  }
  function cycleRepeat() {
    repMode = REP_NEXT[repMode] || "off"; paintRepeat();
    jpost("/player/music/repeat", { mode: repMode });
  }
  function paintShuffle() {
    ["np-shuf", "npx-shuf"].forEach(function (id) {
      var e = document.getElementById(id);
      if (!e) return;
      setIco(e, "shuffle");
      e.classList.toggle("on", shufOn);
    });
  }
  function paintRepeat() {
    ["np-rep", "npx-rep"].forEach(function (id) {
      var e = document.getElementById(id);
      if (!e) return;
      setIco(e, repMode === "one" ? "repeat1" : "repeat");
      e.classList.toggle("on", repMode !== "off");
    });
  }
  // bar controls focusable for d-pad
  (function () {
    var ctr = document.querySelector("#bar .ctrls");
    var spans = ctr.querySelectorAll("span");
    setIco(spans[0], "prev"); setIco(spans[1], "next");
    setIco(document.getElementById("np-btn"), "pause");
    var shuf = document.getElementById("np-shuf");
    var rep = document.getElementById("np-rep");
    paintShuffle(); paintRepeat();
    var npOpen = document.getElementById("np-open");
    npOpen._a = function () { openNowPlaying(); };
    shuf.classList.add("fb"); shuf._a = toggleShuffle;
    spans[0].className = "fb"; spans[0]._a = musicPrev;
    var btn = document.getElementById("np-btn"); btn.classList.add("fb");
    btn._a = togglePause;
    spans[1].className = "fb"; spans[1]._a = musicNext;
    rep.classList.add("fb"); rep._a = cycleRepeat;
    [npOpen, shuf, spans[0], btn, spans[1], rep].forEach(function (e) {
      e._action = function () { e._a(); };
    });
  })();

  async function pollStatus() {
    try {
      var st = await jget("/player/music/status");
      if (st && st.ok && !st.idle) {
        if (typeof st.pos === "number" && st.pos !== npPos &&
            st.pos >= 0 && st.pos < queue.length) {
          npPos = st.pos; paintNowPlaying();
        }
        var pct = st.duration ? (st.time / st.duration * 100) : 0;
        pct = Math.max(0, Math.min(100, pct));
        var setTxt = function (id, v) {
          var e = document.getElementById(id); if (e) e.textContent = v;
        };
        var setW = function (id) {
          var e = document.getElementById(id); if (e) e.style.width = pct + "%";
        };
        setTxt("np-cur", fmt(st.time)); setTxt("np-dur", fmt(st.duration));
        setTxt("npx-cur", fmt(st.time)); setTxt("npx-dur", fmt(st.duration));
        setW("np-fill"); setW("npx-fill");
        var pIco = st.paused ? "play" : "pause";
        setIco(document.getElementById("np-btn"), pIco);
        var npxB = document.getElementById("npx-btn");
        if (npxB) setIco(npxB, pIco);
        if (typeof st.shuffle === "boolean" && st.shuffle !== shufOn) {
          shufOn = st.shuffle; paintShuffle();
        }
        if (typeof st.repeat === "string" && st.repeat !== repMode) {
          repMode = st.repeat; paintRepeat();
        }
      }
    } catch (e) {}
  }
  setInterval(pollStatus, 1000);

  // ---- clock ----------------------------------------------------------
  function tickClock() {
    var d = new Date(), h = d.getHours(), m = d.getMinutes();
    var ap = h >= 12 ? "PM" : "AM"; var hh = h % 12; if (hh === 0) hh = 12;
    document.getElementById("clock").textContent =
      hh + ":" + (m < 10 ? "0" : "") + m + " " + ap;
  }
  tickClock(); setInterval(tickClock, 15000);

  // ---- boot -----------------------------------------------------------
  function pushHome() { nav = [renderHome]; renderHome(); }
  // Header search icon: fill the glyph + wire it to open search.
  (function () {
    var hs = document.getElementById("hdr-search");
    if (!hs) return;
    setIco(hs.querySelector(".ico-s") || hs, "search");
    hs._action = function () { openSearch(); };
  })();
  // wrap navigations to maintain a simple back stack
  var _oa = openArtists, _oal = openAlbums, _oar = openArtist;
  var _opls = openPlaylists, _opl = openPlaylist;
  var _rs = runSearch;
  var _onp = openNowPlaying;
  openNowPlaying = function () { nav.push(_onp); return _onp(); };
  openArtists = function () { nav.push(_oa); return _oa(); };
  openAlbums = function () { nav.push(_oal); return _oal(); };
  openArtist = function (n, f) {
    nav.push(function () { _oar(n, f); }); return _oar(n, f);
  };
  runSearch = function (q) {
    nav.push(function () { _rs(q); }); return _rs(q);
  };
  openPlaylists = function () { nav.push(_opls); return _opls(); };
  openPlaylist = function (id) {
    nav.push(function () { _opl(id); }); return _opl(id);
  };
  pushHome();
})();
