/* The Krevon keyboard for the TVs' web screens (2026-12-07): one row of
   keys across the screen, the words above it — the same keyboard as the
   Apple TV's (TV/KrevonTV/Common/KrevonKeyboard.swift), so every TV types
   the same way. TV Shows, PPV, Music and Studio put it on their search and
   naming screens.

   It also tells the TV it runs on that it is open (POST /player/typing:
   what is asked for and what is typed), so the phone remote shows a
   typing box, and takes the phone's words from the TV while it is open
   (GET /player/typing/inbox). docs/remote.md.

   Use:
     const kb = KrevonKeyboard.create({
       field: el,        // where the words go (optional)
       row: el,          // where the keys go
       kind: 'search',   // or 'name' (capitals, Done)
       prompt: 'Show title',
       text: '',         // to start with
       numbers: false,   // start on 123 (a PIN)
       capitals: …,      // capital first letters (default: a name)
       doneKey: …,       // a Done key (default: a name)
       secure: false,    // dots for the words (a PIN)
       onText(text) {},  // every change
       onDone(text) {},  // a name: Done (or the phone's Done)
     });
     kb.key(e)        // a keydown: true when the keyboard used it
                      // (◀ ▶ OK, Backspace, typed characters, Play/Pause);
                      // ▲ ▼ and Back are left to the screen
     kb.active(bool)  // the highlight on the keys, or off (the remote is
                      // down in the screen's results)
     kb.mount(field, row)  // a screen that redraws: the keyboard on the
                           // new elements, where it was
     kb.text, kb.setText(t), kb.close()
*/
(function () {
  'use strict';

  const CSS = `
/* One unit: a 1080th of the screen's height, or less on a screen
   narrower than 16:9 (a windowed Mac player), so the row always fits. */
.kk-field,.kk-row{--kku:min(1vh,0.5625vw)}
.kk-field{display:flex;align-items:center;justify-content:center;gap:calc(0.3*var(--kku));min-height:calc(6.5*var(--kku));
  font-size:calc(4.4*var(--kku));font-weight:600;color:#fff;white-space:nowrap;overflow:hidden}
.kk-field .kk-ph{color:rgba(255,255,255,.35);font-weight:500}
.kk-caret{display:inline-block;width:calc(0.28*var(--kku));height:calc(4.4*var(--kku));background:#fff;animation:kkblink 1.05s steps(1) infinite}
@keyframes kkblink{50%{opacity:0}}
.kk-row{display:flex;justify-content:center;align-items:center;gap:calc(0.37*var(--kku));padding:calc(1.2*var(--kku)) 0}
.kk-key{flex:none;height:calc(5.9*var(--kku));min-width:calc(4.26*var(--kku));padding:0 calc(0.4*var(--kku));display:flex;align-items:center;justify-content:center;
  border-radius:calc(0.93*var(--kku));font-size:calc(3.15*var(--kku));font-weight:500;color:rgba(255,255,255,.9);
  transition:transform .12s ease-out,background .12s ease-out;cursor:pointer;user-select:none}
.kk-key.kk-wide{font-size:calc(2.4*var(--kku));background:rgba(255,255,255,.10);padding:0 calc(1.6*var(--kku))}
.kk-row.kk-dim .kk-key{color:rgba(255,255,255,.45)}
.kk-key.kk-on{background:#fff;color:#000;font-weight:700;transform:scale(1.3);
  box-shadow:0 calc(0.6*var(--kku)) calc(1.2*var(--kku)) rgba(0,0,0,.5);position:relative;z-index:1}
`;

  function addStyle() {
    if (document.getElementById('kk-style')) return;
    const st = document.createElement('style');
    st.id = 'kk-style';
    st.textContent = CSS;
    document.head.appendChild(st);
  }

  const LETTERS = 'abcdefghijklmnopqrstuvwxyz'.split('');
  const SIGNS = '1234567890'.split('').concat(['.', ',', "'", '-', '&', ':', '!', '?', '/', '@', '#', '+']);
  const LABEL = { space: 'space', del: '⌫', shift: '⇧', sym: '123', abc: 'abc', done: 'Done' };

  function esc(s) {
    return String(s).replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }

  // ---- the TV this screen runs on: open / typed / closed, and the phone's words
  const relay = {
    seq: 0, timer: null, poll: null, owner: null,
    tell(kb) {
      clearTimeout(this.timer);
      this.timer = setTimeout(() => {
        const body = kb ? { kind: kb.kind, prompt: kb.prompt, secure: kb.secure,
                            text: kb.secure ? '' : kb.text, length: kb.text.length } : {};
        fetch('/player/typing', { method: 'POST', headers: { 'Content-Type': 'application/json' },
                                  body: JSON.stringify(body) }).catch(() => {});
      }, kb ? 150 : 0);
    },
    start(kb) {
      this.owner = kb;
      this.tell(kb);
      clearInterval(this.poll);
      // Start from what is there already: an old word from the phone isn't this screen's.
      fetch('/player/typing/inbox').then(r => r.ok ? r.json() : null)
        .then(j => { if (j && typeof j.seq === 'number') this.seq = j.seq; }).catch(() => {});
      this.poll = setInterval(() => {
        if (this.owner !== kb) return;
        fetch('/player/typing/inbox?after=' + this.seq).then(r => r.ok ? r.json() : null).then(j => {
          if (!j || this.owner !== kb || typeof j.seq !== 'number' || j.seq <= this.seq) return;
          this.seq = j.seq;
          if (typeof j.text === 'string') kb.setText(j.text, true);
          if (j.done && kb.doneKey) kb.done();
        }).catch(() => {});
      }, 400);
    },
    stop(kb) {
      if (this.owner !== kb) return;
      this.owner = null;
      clearInterval(this.poll);
      this.tell(null);
    },
  };

  function create(o) {
    addStyle();
    const kb = {
      kind: o.kind === 'name' ? 'name' : 'search',
      prompt: o.prompt || '',
      secure: !!o.secure,
      text: o.text || '',
      symbols: !!o.numbers,
      shift: false,
      caps: o.capitals !== undefined ? !!o.capitals : o.kind === 'name',
      doneKey: o.doneKey !== undefined ? !!o.doneKey : o.kind === 'name',
      index: 0,
      on: true,
      closed: false,
    };
    kb.shift = kb.caps && !kb.text;

    kb.keys = function () {
      const k = (kb.symbols ? SIGNS : LETTERS).map(c => ({ c }));
      if (kb.caps && !kb.symbols) k.push({ s: 'shift' });
      k.push({ s: 'space' }, { s: 'del' }, { s: kb.symbols ? 'abc' : 'sym' });
      if (kb.doneKey) k.push({ s: 'done' });
      return k;
    };

    kb.render = function () {
      if (o.field) {
        const shown = kb.secure ? '•'.repeat(kb.text.length) : kb.text;
        o.field.className = (o.field.className.replace(/\bkk-field\b/, '') + ' kk-field').trim();
        o.field.innerHTML = kb.text
          ? `<span>${esc(shown)}</span><span class="kk-caret"></span>`
          : `<span class="kk-caret"></span><span class="kk-ph">${esc(kb.prompt)}</span>`;
      }
      const keys = kb.keys();
      kb.index = Math.min(kb.index, keys.length - 1);
      o.row.className = (o.row.className.replace(/\bkk-row\b|\bkk-dim\b/g, '') + ' kk-row' + (kb.on ? '' : ' kk-dim')).trim();
      o.row.innerHTML = keys.map((k, i) => {
        const label = k.c ? (kb.shift ? k.c.toUpperCase() : k.c) : LABEL[k.s];
        return `<div class="kk-key${k.s ? ' kk-wide' : ''}${kb.on && i === kb.index ? ' kk-on' : ''}" data-i="${i}">${esc(label)}</div>`;
      }).join('');
      o.row.querySelectorAll('.kk-key').forEach(el => el.addEventListener('click', () => {
        kb.index = +el.dataset.i;
        kb.press();
      }));
    };

    function changed(fromPhone) {
      kb.render();
      if (!fromPhone) relay.tell(kb);
      if (o.onText) o.onText(kb.text);
    }

    kb.type = function (s) {
      if (!s) return;
      kb.text += (kb.shift && kb.caps) ? s.charAt(0).toUpperCase() + s.slice(1) : s;
      kb.shift = kb.caps && s.slice(-1) === ' ';
      changed();
    };
    kb.del = function () {
      if (!kb.text) return;
      kb.text = kb.text.slice(0, -1);
      kb.shift = kb.caps && (!kb.text || kb.text.slice(-1) === ' ');
      changed();
    };
    kb.setText = function (t, fromPhone) {
      kb.text = String(t || '').slice(0, 200);
      kb.shift = kb.caps && (!kb.text || kb.text.slice(-1) === ' ');
      changed(fromPhone);
    };
    kb.done = function () { if (o.onDone) o.onDone(kb.text); };

    kb.press = function () {
      const k = kb.keys()[kb.index];
      if (!k) return;
      if (k.c) return kb.type(k.c);
      if (k.s === 'space') return kb.type(' ');
      if (k.s === 'del') return kb.del();
      if (k.s === 'shift') { kb.shift = !kb.shift; return kb.render(); }
      if (k.s === 'sym' || k.s === 'abc') {
        kb.symbols = k.s === 'sym';
        kb.index = kb.keys().findIndex(x => x.s === (kb.symbols ? 'abc' : 'sym'));
        return kb.render();
      }
      if (k.s === 'done') return kb.done();
    };

    kb.active = function (on) { kb.on = !!on; kb.render(); };

    kb.mount = function (field, row) {
      o.field = field;
      o.row = row;
      kb.render();
    };

    kb.key = function (e) {
      const k = e.key;
      // Typing reaches the words wherever the highlight is.
      if (k === 'Backspace') { kb.del(); return true; }
      // The remote's Play/Pause (a 'p' the TV sends, not one typed): a
      // letter off, as on the Apple TV.
      if (k === 'p' && e.isTrusted === false && kb.on) { kb.del(); return true; }
      if (k.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey) { kb.type(k); return true; }
      if (!kb.on) return false;
      if (k === 'ArrowLeft') { kb.index = Math.max(0, kb.index - 1); kb.render(); return true; }
      if (k === 'ArrowRight') { kb.index = Math.min(kb.keys().length - 1, kb.index + 1); kb.render(); return true; }
      if (k === 'Enter') { kb.press(); return true; }
      return false;
    };

    kb.close = function () {
      if (kb.closed) return;
      kb.closed = true;
      relay.stop(kb);
    };

    kb.render();
    relay.start(kb);
    return kb;
  }

  window.KrevonKeyboard = { create };
})();
