"""English subtitles for foreign-language episodes, translated by the
local LLM from Krevon's own transcript (2026-11-21: Russian
transcripts already exist, so translate them locally — more Russian
shows are planned).

Source: the Whisper transcript, not the file's own subtitles. YouTube's
Russian captions are rolling auto-captions (every line twice, no
punctuation, 10 ms filler cues) — they read fine on screen and badly as
text. The transcript has punctuated sentences with exact timings, and
every transcribed file has one, subtitled or not.

Which files: the show (or film) is spoken in a language other than
English — the majority language of its transcripts, so an English show
with a scene in Russian never qualifies — and the file has no English
subtitle yet: no `.en.` sidecar, no embedded track tagged English, and
no UNTAGGED text track (those are nearly always English; RWBY Ice
Queendom's are). Checked once per file; `subtitle_translations` is the
ledger.

What it writes: `<video>.en.srt`, the sidecar every player already
picks up. Never overwrites a subtitle that's there. Lines are
translated in order, a batch at a time, with the previous lines as
context. So that names come out as names, and the same in every line,
the model is told the programme's name and the names said most often in
its own dialogue. Sound cues ("[музыка]", "СТОНЫ") are dropped — they
don't belong in these subtitles.

What the model is told about the programme: its title and description
from the library (TMDB's, on a library enriched with a TMDB key), and
the names from krevon/dialogue_names.py. TMDB's terms rule out training
a model on their content; TMDB staff have said that simply giving it to
a language model is no issue (2026-09-19, quoted in
THIRD_PARTY_NOTICES.md). Nothing is trained here.

A show that gets its first translated subtitles and has no default
subtitle language set gets English: you'd always want them on for a
show in a language you don't speak.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Sequence, Tuple

_log = logging.getLogger("Krevon.subtitle_translate")

TARGET = "en"
BATCH = 30            # lines per model call (≈7 s on the 4090)
CONTEXT = 6           # earlier lines shown for continuity
LINE = 42             # characters per subtitle line
MAX_LINES = 2
MAX_SECONDS = 7.0     # longest a caption stays up
MIN_SECONDS = 1.0     # shortest (held, never into the next)

_LANG_NAMES = {"ru": "Russian", "uk": "Ukrainian", "ja": "Japanese",
               "ko": "Korean", "zh": "Chinese", "es": "Spanish",
               "fr": "French", "de": "German", "it": "Italian",
               "pt": "Portuguese", "pl": "Polish", "tr": "Turkish"}

_DDL = ("CREATE TABLE IF NOT EXISTS subtitle_translations ("
        "  path TEXT PRIMARY KEY, source_lang TEXT, status TEXT,"
        "  cues INTEGER, model TEXT, file_size INTEGER, note TEXT,"
        "  created_at TEXT)")


class GPUBusy(Exception):
    """Whisper or an encode wants the GPU — stop and come back later."""


def ensure_table(conn) -> None:
    conn.execute(_DDL)


def _conn():
    from krevon.db_util import connect_db
    from krevon.library_io import LibraryIO
    conn = connect_db(LibraryIO().db_path)
    ensure_table(conn)
    return conn


# ---------------------------------------------------------------------
# Which files
# ---------------------------------------------------------------------

def show_languages(conn) -> Dict[str, str]:
    """derived_tag → the language most of its transcripts are in."""
    counts: Dict[str, Dict[str, int]] = {}
    for tag, lang, n in conn.execute(
            "SELECT le.derived_tag, ti.language, COUNT(*) "
            "FROM transcripts_index ti JOIN library_entries le "
            "ON le.realpath = ti.path WHERE ti.status = 'ok' "
            "AND le.derived_tag IS NOT NULL GROUP BY 1, 2"):
        if lang:
            counts.setdefault(tag, {})[lang] = n
    return {t: max(c, key=c.get) for t, c in counts.items()}


def candidates(conn, limit: int = 20) -> List[Tuple[str, str]]:
    """(realpath, source language) for files to look at: the show added
    most recently first — the one being watched now — in episode order.
    Shows go by their majority language; films by their own."""
    langs = show_languages(conn)
    out: List[Tuple[str, str]] = []
    rows = conn.execute(
        "SELECT ti.path, ti.language, le.derived_tag, le.category, "
        "le.created_at, le.season_number, le.episode_number "
        "FROM transcripts_index ti JOIN library_entries le "
        "ON le.realpath = ti.path "
        "LEFT JOIN subtitle_translations st ON st.path = ti.path "
        "WHERE ti.status = 'ok' AND ti.json_path IS NOT NULL "
        "AND st.path IS NULL AND le.category IN ('shows', 'movies') "
        "AND ti.language IS NOT NULL AND ti.language != ?",
        (TARGET,)).fetchall()
    newest: Dict[str, str] = {}
    for r in rows:
        key = r[2] or r[0]
        newest[key] = max(newest.get(key, ""), str(r[4] or ""))
    rows = sorted(rows, key=lambda r: (
        _neg(newest[r[2] or r[0]]), r[2] or r[0],
        r[5] if r[5] is not None else 9999,
        r[6] if r[6] is not None else 9999, r[0]))
    for path, lang, tag, category, _c, _s, _e in rows:
        src = langs.get(tag, lang) if category == "shows" else lang
        if src and src != TARGET:
            out.append((path, src))
            if len(out) >= limit:
                break
    return out


def _neg(ts: str) -> Tuple[int, ...]:
    """Sort key that puts the newest timestamp first."""
    return tuple(-ord(ch) for ch in ts)


def pending_count(conn) -> int:
    return len(candidates(conn, limit=100000))


def has_target_subtitle(realpath: str, lang: str = TARGET) -> bool:
    """An English subtitle is already there: a `.en.`/`.eng.` sidecar,
    an embedded track tagged English, or an untagged text track."""
    from krevon import subtitle_fetch as sf
    d = os.path.dirname(realpath)
    base = os.path.splitext(os.path.basename(realpath))[0]
    try:
        for entry in os.listdir(d):
            eb, ext = os.path.splitext(entry)
            if ext.lower() not in (".srt", ".vtt", ".ass", ".ssa", ".sub"):
                continue
            if eb == base:
                return True      # an untagged sidecar: English, nearly always
            if eb.startswith(base + "."):
                tag = eb[len(base) + 1:].split(".")[0]
                if sf.lang2(tag) == lang or tag.lower() == "english":
                    return True
    except OSError:
        pass
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "s",
             "-show_entries", "stream=codec_name:stream_tags=language,title",
             "-of", "json", realpath],
            capture_output=True, text=True, timeout=30)
        streams = json.loads(r.stdout or "{}").get("streams", [])
    except (OSError, subprocess.SubprocessError, ValueError):
        return True   # can't look: don't write over what might be there
    for s in streams:
        tags = s.get("tags") or {}
        code = (tags.get("language") or "").strip().lower()
        title = (tags.get("title") or "").lower()
        if sf.lang2(code) == lang or "english" in title:
            return True
        if code in ("", "und") and \
                (s.get("codec_name") or "") in sf._TEXT_SUB_CODECS:
            return True
    return False


# ---------------------------------------------------------------------
# Lines to translate
# ---------------------------------------------------------------------

_SOUND_CUE = re.compile(r"^\s*[\[(*♪].*[\])*♪]\s*$")
# Lines Whisper invents over music and credits — learned from the
# subtitle credits of its training data ("Субтитры сделал DimaTorzok",
# "Редактор субтитров А.Синецкая", "Продолжение следует...").
_HALLUCINATION = re.compile(
    r"субтитр|dimatorzok|синецк|корректор|продолжение следует|"
    r"спасибо за просмотр|подписывайтесь|amara\.org|subtitles by|"
    r"thanks for watching|字幕|ご視聴", re.I)


def _is_sound_cue(text: str) -> bool:
    if _SOUND_CUE.match(text):
        return True
    letters = [c for c in text if c.isalpha()]
    # "СТОНЫ", "МУЗЫКА": a lone shouted word is Whisper captioning a sound.
    return bool(letters) and text.upper() == text and len(text.split()) <= 2


def lines_of(segments: Sequence[Dict[str, Any]]) -> List[Tuple[float, float, str]]:
    """The transcript's spoken lines: (start, end, text), without
    silence hallucinations, repeats and sound cues."""
    out: List[Tuple[float, float, str]] = []
    last = None
    for s in segments:
        text = re.sub(r"\s+", " ", (s.get("text") or "")).strip()
        if not text:
            continue
        if (s.get("no_speech_prob") or 0) > 0.6 and len(text) < 40:
            continue
        if text == last or _is_sound_cue(text) or _HALLUCINATION.search(text):
            continue
        last = text
        out.append((float(s["start"]), float(s["end"]), text))
    return out


# ---------------------------------------------------------------------
# The model
# ---------------------------------------------------------------------

def _system_prompt(lang_name: str, show: str, about: str,
                   names: Sequence[str] = ()) -> str:
    """`about` is the programme's description from the library; `names`
    are names heard in its own dialogue, in its own language.

    Each does a different job (measured 2026-11-28 on nine translated
    files, 132 lines). The description gives the setting: without it
    "Шеф" in a kitchen came out "Boss", with it "Chef". The names say
    which words are names: with them 51 of 52 mentions came out as
    names, against 46 without, and none as a different name. "In
    English letters" is there because a name once came back half in
    Cyrillic ("Lёva")."""
    return (
        f"You translate subtitles for a {lang_name}-language TV programme "
        f"into natural, idiomatic English.\n"
        f"Programme: {show}.\n"
        + (f"About it: {about}\n" if about else "")
        + (f"Names that appear in it: {', '.join(names)} (keep each as a "
           f"name, spelled in English letters the same way every time).\n"
           if names else "")
        + "You get numbered lines of dialogue in order. Translate every "
        "numbered line into English, keeping its number: exactly one "
        "output line per input line, nothing merged or skipped. Keep each "
        "short enough to read as a subtitle. Keep names as names "
        "(transliterated), football clubs as clubs. Lines under "
        "'Earlier:' are context only — do not output them. Output only "
        "the numbered English lines, no notes.")


def _chat(system: str, user: str, model: str, endpoint: str,
          retry: bool = True) -> str:
    payload = {
        "model": model,
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
        "stream": False,
        "keep_alive": -1,
        "options": {"temperature": 0.2, "num_ctx": 8192,
                    "num_predict": 3072},
    }
    req = urllib.request.Request(
        endpoint.rstrip("/") + "/api/chat",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        # The runner core-dumps now and then (Xid 31 under contention)
        # and respawns in seconds — once more lands on the fresh one.
        if e.code < 500 or not retry:
            raise
        time.sleep(8)
        return _chat(system, user, model, endpoint, retry=False)
    return (raw.get("message") or {}).get("content") or ""


_NUMBERED = re.compile(r"^\s*(\d+)\s*[.):\-]\s*(.*)$")


def _parse(answer: str, n: int) -> Optional[List[str]]:
    got: Dict[int, str] = {}
    for line in answer.splitlines():
        m = _NUMBERED.match(line)
        if m and 1 <= int(m.group(1)) <= n and int(m.group(1)) not in got:
            got[int(m.group(1))] = m.group(2).strip()
    if len(got) != n:
        return None
    return [got[i] for i in range(1, n + 1)]


def translate_lines(texts: List[str], *, system: str, model: str,
                    endpoint: str, earlier: Sequence[Tuple[str, str]] = (),
                    yield_if=None) -> List[str]:
    """Each text in English, in order. A batch the model answers with
    the wrong number of lines is split in half and asked again, down to
    single lines."""
    if yield_if and yield_if():
        raise GPUBusy()
    ctx = ""
    if earlier:
        ctx = "Earlier:\n" + "\n".join(f"- {s} → {t}" for s, t in earlier) \
            + "\n\nTranslate:\n"
    user = ctx + "\n".join(f"{i}. {t}" for i, t in enumerate(texts, 1))
    got = _parse(_chat(system, user, model, endpoint), len(texts))
    if got is not None:
        return got
    if len(texts) == 1:
        answer = _chat(system, user, model, endpoint)
        line = next((ln for ln in answer.splitlines() if ln.strip()), "")
        m = _NUMBERED.match(line)
        return [(m.group(2) if m else line).strip()]
    half = len(texts) // 2
    a = translate_lines(texts[:half], system=system, model=model,
                        endpoint=endpoint, earlier=earlier, yield_if=yield_if)
    b = translate_lines(texts[half:], system=system, model=model,
                        endpoint=endpoint,
                        earlier=list(zip(texts[:half], a))[-CONTEXT:],
                        yield_if=yield_if)
    return a + b


# ---------------------------------------------------------------------
# Captions
# ---------------------------------------------------------------------

def _clean(text: str) -> str:
    text = re.sub(r"\s*[\[(][^\])]*[\])]\s*", " ", text)   # (laughs)
    return re.sub(r"\s+", " ", text).strip().strip('"«»')


def _wrap(words: List[str]) -> str:
    """One line, or two of about equal length (a break after
    punctuation wins a near-tie) — never a one-word second line."""
    one = " ".join(words)
    if len(one) <= LINE:
        return one
    best = None
    for i in range(1, len(words)):
        a, b = " ".join(words[:i]), " ".join(words[i:])
        if len(a) > LINE or len(b) > LINE:
            continue
        score = abs(len(a) - len(b)) - (6 if a[-1:] in ".?!,;:" else 0)
        if best is None or score < best[0]:
            best = (score, a + "\n" + b)
    if best:
        return best[1]
    from krevon.transcript_subs import _wrap as greedy
    return greedy(words)


def _fits(words: List[str]) -> bool:
    return len(" ".join(words)) <= LINE * MAX_LINES and \
        _wrap(words).count("\n") + 1 <= MAX_LINES


def _pieces(text: str) -> List[str]:
    """The text in captions of at most two 42-character lines, as even
    as they come — never a lone "wine?" left over for a caption of its
    own. Breaks after a sentence or a comma when one is near."""
    words = text.split()
    if not words:
        return []
    if _fits(words):
        return [_wrap(words)]
    n = 2
    while True:
        target = sum(len(w) + 1 for w in words) / n
        out: List[List[str]] = [[]]
        size = 0
        for i, w in enumerate(words):
            if out[-1] and size >= target * 0.8 and len(out) < n:
                # Prefer a break right after punctuation within reach.
                if out[-1][-1][-1:] in ".?!,;:" or size >= target:
                    out.append([])
                    size = 0
            out[-1].append(w)
            size += len(w) + 1
        if all(_fits(p) for p in out) or n >= len(words):
            return [_wrap(p) for p in out if p]
        n += 1


def captions(lines: List[Tuple[float, float, str]],
             english: List[str]) -> List[Tuple[float, float, str]]:
    """(start, end, text) captions: each line's English over its time,
    split by length when it needs more than one caption."""
    caps: List[Tuple[float, float, str]] = []
    for (s, e, _src), en in zip(lines, english):
        en = _clean(en)
        if not en:
            continue
        parts = _pieces(en)
        total = sum(len(p) for p in parts) or 1
        t = s
        for p in parts:
            d = (e - s) * len(p) / total
            caps.append((t, min(t + d, t + MAX_SECONDS), p))
            t += d
    held = []
    for i, (s, e, t) in enumerate(caps):
        nxt = caps[i + 1][0] if i + 1 < len(caps) else e + MIN_SECONDS
        held.append((s, max(min(max(e, s + MIN_SECONDS), nxt - 0.01), s + 0.2), t))
    return held


# ---------------------------------------------------------------------
# One file
# ---------------------------------------------------------------------

def _record(conn, path: str, lang: str, status: str, *, cues: int = 0,
            model: str = "", size: Optional[int] = None,
            note: str = "") -> None:
    conn.execute(
        "INSERT OR REPLACE INTO subtitle_translations (path, source_lang, "
        "status, cues, model, file_size, note, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'))",
        (path, lang, status, cues, model, size, note))
    conn.commit()


# Lines of the show's other episodes read for names: enough to know
# who is in the show, little enough to read in a blink.
_NAME_FILES = 8
ABOUT_CHARS = 600       # of a description: the setting, not the plot


def _show_context(conn, realpath: str) -> Tuple[str, str, Optional[str]]:
    """(programme, its description, the show's tag) as the library has
    them; a file the library does not know goes by its file name."""
    r = conn.execute(
        "SELECT COALESCE(show_title, title), description, derived_tag, "
        "category FROM library_entries WHERE realpath = ?",
        (realpath,)).fetchone()
    if not r:
        return os.path.basename(realpath), "", None
    about = " ".join((r[1] or "").split())[:ABOUT_CHARS]
    return (r[0] or os.path.basename(realpath)), about, \
        (r[2] if r[3] == "shows" else None)


def _other_lines(conn, realpath: str, tag: Optional[str],
                 source_lang: str) -> List[str]:
    """Spoken lines of up to _NAME_FILES other transcribed episodes of
    the show, in path order — the same files every time, so every
    episode is given much the same names."""
    if not tag:
        return []
    try:
        rows = conn.execute(
            "SELECT ti.json_path FROM transcripts_index ti "
            "JOIN library_entries le ON le.realpath = ti.path "
            "WHERE ti.status = 'ok' AND ti.json_path IS NOT NULL "
            "AND ti.language = ? AND le.derived_tag = ? "
            "AND le.category = 'shows' AND ti.path != ? "
            "ORDER BY ti.path LIMIT ?",
            (source_lang, tag, realpath, _NAME_FILES)).fetchall()
    except Exception:  # noqa: BLE001 — names are a help, never a reason to stop
        return []
    out: List[str] = []
    for (json_path,) in rows:
        try:
            with open(json_path) as fh:
                d = json.load(fh)
        except (OSError, TypeError, ValueError):
            continue
        segs = d.get("segments", []) if isinstance(d, dict) else d
        out += [t for _s, _e, t in lines_of(segs)]
    return out


def programme_prompt(conn, realpath: str, source_lang: str,
                     texts: Sequence[str]) -> Tuple[str, Optional[str]]:
    """(the system prompt for this file, the show's tag). `texts` are
    the file's own lines to translate."""
    from krevon import dialogue_names
    show, about, tag = _show_context(conn, realpath)
    names = dialogue_names.names_in(
        texts, source_lang, _other_lines(conn, realpath, tag, source_lang))
    return _system_prompt(_LANG_NAMES.get(source_lang, source_lang),
                          show, about, names), tag


def _default_to_english(conn, tag: str) -> bool:
    """First translated subtitles for a show with no default subtitle
    language: English on, so they show without hunting for CC."""
    if conn.execute("SELECT 1 FROM library_entries WHERE derived_tag = ? "
                    "AND category = 'shows' AND preferred_subtitle_lang "
                    "IS NOT NULL AND preferred_subtitle_lang != '' LIMIT 1",
                    (tag,)).fetchone():
        return False
    n = conn.execute("UPDATE library_entries SET preferred_subtitle_lang = ? "
                     "WHERE derived_tag = ? AND category = 'shows'",
                     (TARGET, tag)).rowcount
    conn.commit()
    if n:
        _log.info("subtitle translate: %s now shows English subtitles by "
                  "default", tag)
    return bool(n)


def translate_file(realpath: str, source_lang: str, *, model: str,
                   endpoint: str, conn=None, yield_if=None) -> str:
    """Write `<video>.en.srt` from the file's transcript. Returns the
    ledger status: ok / has_english / no_lines / gone. GPUBusy leaves
    the file for later (no record)."""
    from krevon import subtitle_fetch as sf
    from krevon.safe_place import move_no_clobber
    from krevon.transcript_subs import to_srt
    own = conn is None
    conn = conn or _conn()
    try:
        if not os.path.exists(realpath):
            _record(conn, realpath, source_lang, "gone")
            return "gone"
        if has_target_subtitle(realpath):
            _record(conn, realpath, source_lang, "has_english")
            return "has_english"
        row = conn.execute("SELECT json_path FROM transcripts_index WHERE "
                           "path = ? AND status = 'ok'", (realpath,)).fetchone()
        try:
            with open(row[0]) as fh:
                d = json.load(fh)
        except (OSError, TypeError, ValueError):
            _record(conn, realpath, source_lang, "no_lines",
                    note="transcript unreadable")
            return "no_lines"
        segs = d.get("segments", []) if isinstance(d, dict) else d
        lines = lines_of(segs)
        if len(lines) < 5:
            _record(conn, realpath, source_lang, "no_lines")
            return "no_lines"
        texts = [t for _s, _e, t in lines]
        system, tag = programme_prompt(conn, realpath, source_lang, texts)
        started = time.monotonic()
        english: List[str] = []
        for i in range(0, len(texts), BATCH):
            batch = texts[i:i + BATCH]
            earlier = list(zip(texts[max(0, i - CONTEXT):i],
                               english[max(0, i - CONTEXT):i]))
            english += translate_lines(batch, system=system, model=model,
                                       endpoint=endpoint, earlier=earlier,
                                       yield_if=yield_if)
        caps = captions(lines, english)
        dest = sf.sidecar_path(realpath, TARGET)
        import tempfile
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(dest),
                                   prefix=os.path.basename(dest) + ".",
                                   suffix=".part")
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(to_srt(caps))
        os.chmod(tmp, 0o644)
        # A real English subtitle that arrived meanwhile wins.
        if not move_no_clobber(tmp, dest):
            os.unlink(tmp)
            _record(conn, realpath, source_lang, "has_english")
            return "has_english"
        _record(conn, realpath, source_lang, "ok", cues=len(caps),
                model=model, size=os.path.getsize(dest))
        _log.info("subtitle translate: %s (%s → en, %d captions, %.0f s)",
                  os.path.basename(dest), source_lang, len(caps),
                  time.monotonic() - started)
        if tag:
            _default_to_english(conn, tag)
        return "ok"
    finally:
        if own:
            conn.close()
