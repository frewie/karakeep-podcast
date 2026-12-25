#!/usr/bin/env python3
"""karakeep-podcast: Karakeep bookmarks -> speech-ready text (LLM) -> Qwen3-TTS -> private podcast feed.

Run periodically (systemd timer). Each run processes at most one new bookmark
so a long article never blocks the feed rebuild for everything else.
Stdlib only. Configuration: podcast.env next to this file (see podcast.env.example).
"""
import datetime as dt
import difflib
import email.utils
import fcntl
import html
import json
import math
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from xml.sax.saxutils import escape

BASE = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.path.join(BASE, "podcast.env")
DATA = os.path.join(BASE, "data")
STATE_FILE = os.path.join(DATA, "state.json")


def _read_env_file():
    """podcast.env (KEY=value lines) provides defaults for os.environ; real env vars win."""
    values = {}
    if os.path.exists(ENV_FILE):
        with open(ENV_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    values[k.strip()] = v.strip()
    for k, v in values.items():
        if k == "FEED_TOKEN" and not os.environ.get(k):
            os.environ[k] = v
        else:
            os.environ.setdefault(k, v)


_read_env_file()
KARAKEEP = os.environ.get("KARAKEEP_URL", "http://127.0.0.1:3005")
LIST_NAME = os.environ.get("PODCAST_LIST", "Podcast")
PUBLIC_URL = os.environ.get("PODCAST_PUBLIC_URL", "").rstrip("/")
FEED_TITLE = os.environ.get("PODCAST_TITLE", "Karakeep vorgelesen")
# TTS runs on a GPU machine: an ssh host alias, or "local" to run tts/tts.py on this machine
TTS_HOST = os.environ.get("PODCAST_TTS_HOST") or "local"
TTS_DIR = os.environ.get("PODCAST_TTS_DIR", "podcast-tts")       # relative to $HOME on the TTS host
TTS_PY = os.environ.get("PODCAST_TTS_PYTHON", "python3")         # python with qwen-tts installed
TTS_BATCH = os.environ.get("PODCAST_TTS_BATCH", "")
TTS_MODEL = os.environ.get("PODCAST_TTS_MODEL", "")
MAX_ATTEMPTS = 3
# items that failed MAX_ATTEMPTS times get another round of attempts after this many hours (transient
# problems: TTS host rebooting, LLM quota, crawl not finished); at most RETRY_ROUNDS extra rounds
RETRY_HOURS = float(os.environ.get("PODCAST_RETRY_HOURS", "12"))
RETRY_ROUNDS = int(os.environ.get("PODCAST_RETRY_ROUNDS", "3"))
MIN_FREE_GB = float(os.environ.get("PODCAST_MIN_FREE_GB", "2"))
# fail fast instead of hanging forever on a dead connection; never prompt for passwords
SSH_OPTS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=20", "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=4"]
# voice = reference clip name in <TTS_DIR>/ref/<name>.wav + .txt; set per language in podcast.env
VOICE_KEYS = {"German": "VOICE_DE", "English": "VOICE_EN"}
VOICE_DEFAULTS = {"German": "de_thorsten", "English": "en_hifi9136"}


class Deferred(Exception):
    """Item can't be processed yet (e.g. no voice configured for its language)."""
CHUNK_CHARS = 380


def log(*a):
    print(*a, flush=True)


def load_env():
    # The token may have been created by another process before we acquired the lock.
    _read_env_file()
    env = os.environ.copy()
    if not env.get("FEED_TOKEN"):
        # A generated token must survive later polls and reboots.
        env["FEED_TOKEN"] = secrets.token_urlsafe(24)
        fd = os.open(ENV_FILE, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(f"\nFEED_TOKEN={env['FEED_TOKEN']}\n")
    return env


def api(env, path):
    req = urllib.request.Request(KARAKEEP + "/api/v1" + path,
                                 headers={"Authorization": "Bearer " + env["KARAKEEP_API_KEY"]})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def list_bookmarks(env):
    lists = api(env, "/lists")["lists"]
    lst = next((l for l in lists if l["name"].strip().lower() == LIST_NAME.lower()), None)
    if not lst:
        log(f"list {LIST_NAME!r} not found")
        return []
    out, cursor = [], None
    while True:
        q = "?limit=100" + (f"&cursor={urllib.parse.quote(cursor)}" if cursor else "")
        page = api(env, f"/lists/{lst['id']}/bookmarks{q}")
        out += page["bookmarks"]
        cursor = page.get("nextCursor")
        if not cursor:
            return out


INCLUDE_FAVOURITES = os.environ.get("PODCAST_INCLUDE_FAVOURITES", "1") not in ("0", "false", "no", "")


def favourites(env):
    out, cursor = [], None
    while True:
        q = "?favourited=true&limit=100" + (f"&cursor={urllib.parse.quote(cursor)}" if cursor else "")
        page = api(env, f"/bookmarks{q}")
        out += [b for b in page["bookmarks"] if b.get("favourited")]
        cursor = page.get("nextCursor")
        if not cursor:
            return out


def candidates(env, state):
    """Bookmarks in the podcast list + all favourites."""
    items = {b["id"]: b for b in list_bookmarks(env)}
    if INCLUDE_FAVOURITES:
        for b in favourites(env):
            items.setdefault(b["id"], b)
    return list(items.values())


# ---------------------------------------------------------------- text prep

BLOCK = {"p", "div", "section", "article", "main", "blockquote", "li", "h1", "h2", "h3",
         "h4", "h5", "h6", "br", "tr", "dd", "dt", "figcaption", "header"}
SKIP = {"script", "style", "noscript", "svg", "nav", "footer", "form", "button",
        "iframe", "figure", "video", "audio", "aside", "template", "select"}
VOID = {"img", "br", "hr", "input", "meta", "link", "source", "wbr", "area", "col", "embed", "track", "base", "param"}
PLACEHOLDER = {"pre": "Hier folgt ein Codebeispiel, das ich auslasse.",
               "table": "Hier folgt eine Tabelle, die ich auslasse."}
JUNK_ATTR = re.compile(r"comment|sidebar|related|share|social|cookie|consent|newsletter|advert|promo|breadcrumb|disqus|footer|menu", re.I)


class TextExtractor(HTMLParser):
    """HTML -> list of text blocks.

    keep_raw=True keeps code/tables as marked raw text (for the LLM to describe),
    otherwise they become a spoken placeholder. Blocks inside <article>/<main>
    are also collected separately so a full page can be narrowed to its content.
    """

    def __init__(self, keep_raw=False):
        super().__init__(convert_charrefs=True)
        self.keep_raw = keep_raw
        self.blocks, self.main_blocks, self.cur = [], [], []
        self.skip = []      # stack of open tags inside a skipped subtree
        self.raw = None     # (tag, depth, parts) while capturing pre/table
        self.main_depth = 0

    def _emit(self, t):
        self.blocks.append(t)
        if self.main_depth:
            self.main_blocks.append(t)

    def flush(self):
        t = re.sub(r"\s+", " ", "".join(self.cur)).strip()
        if t:
            self._emit(t)
        self.cur = []

    def handle_starttag(self, tag, attrs):
        if self.skip:
            if tag not in VOID:
                self.skip.append(tag)
            return
        if self.raw:
            if tag == self.raw[0]:
                self.raw[1] += 1
            if tag in ("tr", "br", "li", "div", "p"):
                self.raw[2].append("\n")
            elif tag in ("td", "th"):
                self.raw[2].append(" | ")
            return
        a = " ".join(v or "" for k, v in attrs if k in ("class", "id", "role"))
        if tag in SKIP or (tag not in ("body", "html", "main", "article") and a and JUNK_ATTR.search(a)
                           and not re.search(r"\b(content|entry|post|article)\b", a, re.I)):
            if tag not in VOID:
                self.flush()
                self.skip.append(tag)
            return
        if tag in ("article", "main"):
            self.flush()
            self.main_depth += 1
        if tag in PLACEHOLDER:
            self.flush()
            if self.keep_raw:
                self.raw = [tag, 1, []]
            else:
                self._emit(PLACEHOLDER[tag])
                self.skip.append(tag)
        elif tag in BLOCK:
            self.flush()

    def handle_endtag(self, tag):
        if self.skip:
            if tag == self.skip[-1]:
                self.skip.pop()
            return
        if self.raw:
            if tag == self.raw[0]:
                self.raw[1] -= 1
                if self.raw[1] == 0:
                    body = re.sub(r"[ \t]+", " ", "".join(self.raw[2])).strip()[:1500]
                    kind = "CODE" if self.raw[0] == "pre" else "TABELLE"
                    if body:
                        self._emit(f"[{kind}]\n{body}\n[/{kind}]")
                    self.raw = None
            return
        if tag in BLOCK:
            self.flush()
        if tag in ("article", "main") and self.main_depth:
            self.main_depth -= 1

    def handle_data(self, data):
        if self.skip:
            return
        if self.raw:
            self.raw[2].append(data)
        else:
            self.cur.append(data)


URL_RE = re.compile(r"https?://\S+|www\.\S+")
SENT_RE = re.compile(r"(?<=[.!?…:;])\s+(?=[\"„»(A-ZÄÖÜ0-9])")


def clean_block(t):
    t = URL_RE.sub("(Link)", t)
    t = t.replace("&", " und ") if re.search(r"\s&\s", t) else t
    t = re.sub(r"\s+", " ", t).strip()
    if t and t[-1] not in ".!?…:;\"“”»)":
        t += "."
    return t


def split_chunks(par):
    """Split a paragraph into TTS-sized chunks at sentence (then comma) boundaries."""
    out, cur = [], ""
    for s in SENT_RE.split(par):
        pieces = [s] if len(s) <= CHUNK_CHARS else re.split(r"(?<=[,–—])\s+", s)
        for piece in pieces:
            while len(piece) > CHUNK_CHARS:  # pathological: no punctuation at all
                cut = piece.rfind(" ", 0, CHUNK_CHARS)
                cut = cut if cut > 0 else CHUNK_CHARS
                out.append(piece[:cut]); piece = piece[cut:].strip()
            if cur and len(cur) + 1 + len(piece) > CHUNK_CHARS:
                out.append(cur); cur = piece
            else:
                cur = f"{cur} {piece}".strip()
    if cur:
        out.append(cur)
    return out


def detect_lang(text):
    words = re.findall(r"[a-zäöüß]+", text.lower())[:2000]
    de = sum(w in {"der", "die", "und", "ist", "nicht", "mit", "ein", "eine", "auf", "für", "das", "sie", "ich", "wir"} for w in words)
    en = sum(w in {"the", "and", "is", "not", "with", "a", "of", "to", "for", "that", "you", "we", "it", "this"} for w in words)
    if words and (de + en) / len(words) < 0.04:
        return "Other"
    return "English" if en > de * 1.3 else "German"


def html_blocks(html_text, keep_raw=False, prefer_main=False):
    p = TextExtractor(keep_raw)
    p.feed(html_text or "")
    p.close(); p.flush()
    if prefer_main and sum(len(x.split()) for x in p.main_blocks) >= 150:
        return p.main_blocks
    return p.blocks


def pdf_blocks(text):
    """PDF text from Karakeep: re-flow hard-wrapped lines into ~paragraph blocks."""
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"(\w)-\n(\w)", r"\1\2", text)          # de-hyphenate line breaks
    blocks = []
    for para in re.split(r"\n\s*\n", text):
        cur, n = [], 0
        for line in para.split("\n"):
            line = line.strip()
            if not line:
                continue
            cur.append(line); n += len(line.split())
            if n >= 120 and re.search(r"[.!?:]$", line):
                blocks.append(" ".join(cur)); cur, n = [], 0
        if cur:
            blocks.append(" ".join(cur))
    return blocks


def cap_words(blocks, limit):
    out, n = [], 0
    for b in blocks:
        w = len(b.split())
        if n + w > limit:
            return out, True
        out.append(b); n += w
    return out, False


def fetch_page(url):
    """Fallback when Karakeep's crawl failed: fetch the page ourselves."""
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130 Safari/537.36",
        "Accept-Language": "de,en;q=0.8"})
    with urllib.request.urlopen(req, timeout=60) as r:
        raw = r.read(5_000_000)
        charset = r.headers.get_content_charset() or "utf-8"
    return raw.decode(charset, "replace")


# ---------------------------------------------------------------- LLM polish

# models tried in order: opencode model ids (e.g. your ChatGPT subscription) or "ollama/<model>"; empty = no polishing
LLM_MODELS = [m.strip() for m in os.environ.get("PODCAST_LLM_MODELS", "openai/gpt-6.1-terra,openai/gpt-6-luna").split(",") if m.strip()]
LLM_SEGMENT_WORDS = 4500
# "local" mode: bookmarks with one of these Karakeep tags never leave the LAN -> Ollama
LOCAL_TAGS = {t.strip().lower() for t in os.environ.get("PODCAST_LOCAL_TAGS", "pod-local").split(",")}
# "translate" mode: any language -> German
TRANSLATE_TAGS = {t.strip().lower() for t in os.environ.get("PODCAST_TRANSLATE_TAGS", "pod-translate").split(",")}
# "summary" mode: a spoken summary instead of the full text
SUMMARY_TAGS = {t.strip().lower() for t in os.environ.get("PODCAST_SUMMARY_TAGS", "pod-summary").split(",")}
SUMMARY_MAX_WORDS = 40000          # summaries may digest much longer texts than full readings
SUMMARY_SINGLE_WORDS = 12000       # above this (ChatGPT) / OLLAMA_SEGMENT_WORDS (local): notes per part first
OLLAMA_URL = os.environ.get("PODCAST_OLLAMA_URL", "http://127.0.0.1:11434")
OLLAMA_MODEL = os.environ.get("PODCAST_OLLAMA_MODEL", "qwen3:14b")
OLLAMA_SEGMENT_WORDS = 2500
OLLAMA_CTX = 16384
MAX_WORDS = int(os.environ.get("PODCAST_MAX_WORDS", "15000"))  # ~1.7 h audio
LLM_PROMPT = """Du bist Hörbuch-Redakteur. Du machst aus dem angehängten Text ein Skript, das eine Text-to-Speech-Stimme in einem privaten Podcast vorliest. Der Hörer sieht nichts, er hört nur zu.
Metadaten (können unsauber sein, z. B. Dateinamen): Titel: {title} | Quelle: {source}
{part}
INHALT
- Gib den Inhalt VOLLSTÄNDIG und in der Reihenfolge des Originals wieder. Nicht zusammenfassen, nichts weglassen, was Inhalt ist, nichts hinzuerfinden, keine eigenen Kommentare.
- Entferne alles, was kein Inhalt ist: Navigation, Menüpunkte, Werbung, Link- und Affiliate-Listen, Cookie- und Newsletter-Hinweise, Share-Buttons, Kommentare, Bildnachweise, Inhaltsverzeichnisse, Kopf- und Fußzeilen, Seitenzahlen, Aktenzeichen, Versions- und Dateiinformationen, Literaturverzeichnis, Danksagungen, Autoren-Affiliationen, Zitationsnummern wie [12], Fußnotenzeichen, Querverweise wie „siehe Abbildung 3“ oder „Abschnitt 2.1“.
- Den Titel des Dokuments NICHT im Text wiederholen, auch nicht als Überschrift oder Untertitel – er wird separat angesagt. Gleiche oder fast gleiche Überschriften nur einmal.

SPRECHBARKEIT
- Abkürzungen ausschreiben (z.B. -> zum Beispiel, bzw. -> beziehungsweise, ca. -> circa, Nr. -> Nummer); bekannte Akronyme, die man als Wort oder Buchstaben spricht (KI, PDF, USB), dürfen bleiben.
- Zahlen, Einheiten, Symbole, Datumsangaben und Uhrzeiten so schreiben, wie man sie spricht (5 V -> fünf Volt, 10 % -> zehn Prozent, 26.03.2025 -> sechsundzwanzigster März zweitausendfünfundzwanzig, v1.26 -> Version eins Punkt sechsundzwanzig, & -> und, € -> Euro, -> -> zu).
- Gendersternchen, Doppelpunkte und Binnen-I aussprechbar auflösen (Studierende*r -> Studierende, Lehrer:innen -> Lehrerinnen und Lehrer).
- Klammern, Schrägstriche und Gedankenstriche in normale Satzteile umformen. Sehr lange Schachtelsätze in zwei oder drei Sätze teilen, ohne den Inhalt zu ändern.
- URLs, E-Mail-Adressen und Dateipfade weglassen oder kurz umschreiben (zum Beispiel „auf der Webseite der Universität“).
- Aufzählungen und Tabellen ([TABELLE]…[/TABELLE]) als natürliche Sätze formulieren; große Tabellen knapp zusammenfassen. Codeblöcke ([CODE]…[/CODE]), Befehle und Konfigurationen nicht vorlesen, sondern in einem Satz sagen, was sie tun. Formeln nur kurz in Worten beschreiben.
- Überschriften als eigene kurze Absätze behalten, damit man die Gliederung hört. Getrennte Wörter und PDF-Zeilenumbrüche reparieren.
- {language_rule}

AUSGABE
{header}Dann nur der fertige Vorlesetext als reiner Fließtext, Absätze durch eine Leerzeile getrennt. Kein Markdown, keine Aufzählungszeichen, keine Einleitung, keine Anmerkungen, keine Tools benutzen."""
LANG_KEEP = "Behalte die Sprache des Originals bei (deutscher Text bleibt deutsch, englischer bleibt englisch)."
LANG_TRANSLATE = ("ÜBERSETZE den gesamten Text vollständig und sinngetreu ins Deutsche – flüssig und natürlich, wie ein "
                  "professioneller Übersetzer für Hörbücher, nicht Wort für Wort. Fachbegriffe, die auf Deutsch üblicherweise "
                  "englisch bleiben (z. B. Git, Branch, Commit), dürfen bleiben. Titel und Quelle ebenfalls auf Deutsch.")
LLM_HEADER = """Erste Zeile: „TITEL: “ gefolgt von einem kurzen, sprechbaren Titel in der Sprache der Ausgabe (aus dem Inhalt abgeleitet; keine Dateinamen, Datumscodes, Versionsnummern oder Unterstriche).
Zweite Zeile: „QUELLE: “ gefolgt vom sprechbaren Namen des Herausgebers oder der Organisation (z. B. „Bundesamt für Sicherheit in der Informationstechnik“ statt „www.bsi.bund.de“), oder leer, wenn unbekannt.
Dann eine Leerzeile. """
LLM_WORKDIR = os.path.join(DATA, "llm-work")
OPENCODE = os.path.expanduser(os.environ.get("OPENCODE_BIN", "~/.opencode/bin/opencode"))


def llm_call(model, prompt, text):
    os.makedirs(LLM_WORKDIR, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", suffix=".txt", dir=LLM_WORKDIR, encoding="utf-8", delete=False) as f:
        f.write(text); path = f.name
    try:
        p = subprocess.run([OPENCODE, "run", "--standalone", "--archived", "--format", "json",
                            "-m", model, "-f", path, prompt],
                           cwd=LLM_WORKDIR, capture_output=True, text=True, timeout=1800)
    finally:
        os.unlink(path)
    out, err = [], None
    for line in p.stdout.splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") == "text":
            out.append(ev["part"].get("text", ""))
        elif ev.get("type") == "error" or "error" in ev:
            err = json.dumps(ev.get("error") or ev)[:300]
    text = "".join(out).strip()
    if p.returncode or err or not text:
        raise RuntimeError(err or (p.stderr.strip()[-300:] or f"no output, exit {p.returncode}"))
    return text


def raw_placeholders(blocks):
    out = []
    for b in blocks:
        if b.startswith("[CODE]"):
            b = PLACEHOLDER["pre"]
        elif b.startswith("[TABELLE]"):
            b = PLACEHOLDER["table"]
        out.append(b)
    return out


def model_call(model, prompt, text):
    if model.startswith("ollama/"):
        return ollama_call(prompt, text, model.split("/", 1)[1])
    return llm_call(model, prompt, text)


def ollama_call(prompt, text, model=None):
    body = json.dumps({"model": model or OLLAMA_MODEL, "stream": False, "think": False,
                       "options": {"num_ctx": OLLAMA_CTX, "temperature": 0.3},
                       "messages": [{"role": "system", "content": prompt},
                                    {"role": "user", "content": "Text:\n\n" + text}]}).encode()
    req = urllib.request.Request(OLLAMA_URL + "/api/chat", body, {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=3600) as r:
        d = json.load(r)
    t = (d.get("message") or {}).get("content", "").strip()
    t = re.sub(r"^<think>.*?</think>\s*", "", t, flags=re.S)
    if not t:
        raise RuntimeError(f"ollama: empty answer ({d.get('error') or d.get('done_reason')})")
    return t


def parse_header(t, meta):
    """Strip 'TITEL:' / 'QUELLE:' lines from the LLM answer into meta."""
    lines = t.lstrip().split("\n")
    while lines and re.match(r"\s*(TITEL|TITLE|QUELLE|SOURCE)\s*:", lines[0], re.I):
        k, v = lines.pop(0).split(":", 1)
        v = v.strip().strip("„“\"").strip()
        meta["title" if k.strip().upper() in ("TITEL", "TITLE") else "source"] = v
    return "\n".join(lines).strip()


def norm(t):
    return re.sub(r"[^a-z0-9äöüß]+", " ", t.lower()).strip()


def dedupe(blocks, title):
    """Drop headings that repeat the title near the start and consecutive duplicates."""
    out, nt = [], norm(title)
    for i, b in enumerate(blocks):
        nb = norm(b)
        if out and nb == norm(out[-1]):
            continue
        if i < 4 and len(nb) < 200 and nt and (nb == nt or difflib.SequenceMatcher(None, nb, nt).ratio() > 0.8
                                              or (len(nb) > 12 and (nb in nt or nt in nb))):
            continue
        out.append(b)
    return out


SUMMARY_PROMPT = """Du bist Podcast-Redakteur. Schreibe zum angehängten Text eine gut hörbare Zusammenfassung, die eine Text-to-Speech-Stimme vorliest. Der Hörer sieht nichts, er hört nur zu.
Metadaten (können unsauber sein, z. B. Dateinamen): Titel: {title} | Quelle: {source}

INHALT
- Länge: etwa {target} Wörter. Erkläre worum es geht, die Kernaussagen und Argumente, wichtige Zahlen, Beispiele und Schlussfolgerungen – in der Reihenfolge, die für Zuhörer am verständlichsten ist.
- Nur was im Text steht; nichts hinzuerfinden, keine eigene Meinung. Navigation, Werbung, Literaturangaben usw. ignorieren.
- Erzählend in ganzen Sätzen und kurzen Absätzen, wie ein guter Podcast-Moderator. Nicht ständig „der Artikel sagt“; höchstens einmal einordnen, woher die Informationen stammen.
- Den Titel nicht wiederholen, er wird separat angesagt. Keine Begrüßung, kein „In dieser Folge“.

SPRECHBARKEIT
{speech_rules}

AUSGABE
{header}Dann nur die Zusammenfassung als reiner Fließtext, Absätze durch eine Leerzeile getrennt. Kein Markdown, keine Aufzählungszeichen, keine Überschriften, keine Anmerkungen, keine Tools benutzen."""
NOTES_PROMPT = """Fasse den angehängten Teil {part} eines längeren Textes (Titel: {title}) in dichten Notizen zusammen: alle Kernaussagen, Argumente, wichtigen Zahlen, Namen und Beispiele, in der Originalreihenfolge, etwa {target} Wörter. {language_rule} Nur die Notizen ausgeben, keine Tools benutzen."""


def speech_rules(language_rule):
    rules = LLM_PROMPT.split("SPRECHBARKEIT\n", 1)[1].split("\n\nAUSGABE", 1)[0]
    return rules.replace("{language_rule}", language_rule)


def llm_summary(title, source, blocks, local=False, translate=False):
    """Spoken summary; raises if no model can do it (a full reading would not be what was asked)."""
    lang_rule = LANG_TRANSLATE if translate else LANG_KEEP
    models = [f"ollama/{OLLAMA_MODEL}"] if local else LLM_MODELS
    seg_words = OLLAMA_SEGMENT_WORDS if local or models[:1] and models[0].startswith("ollama/") else SUMMARY_SINGLE_WORDS
    total = sum(len(b.split()) for b in blocks)
    target = max(250, min(1200, int(total * 0.12)))

    def ask(prompt, text, lo, hi):
        for model in models:
            try:
                t = model_call(model, prompt, text)
            except Exception as e:
                log(f"  llm {model}: {e}")
                continue
            n = len(t.split())
            if lo <= n <= hi:
                log(f"  llm {model}: {len(text.split())} -> {n} words")
                return t
            log(f"  llm {model}: implausible summary length {n} (want {lo}-{hi})")
        raise RuntimeError("summary failed with all models")

    text = "\n\n".join(blocks)
    if total > seg_words:  # map step: dense notes per part, then summarize the notes
        segs, cur, n = [], [], 0
        for b in blocks:
            w = len(b.split())
            if cur and n + w > seg_words:
                segs.append(cur); cur, n = [], 0
            cur.append(b); n += w
        if cur:
            segs.append(cur)
        notes = []
        for i, seg in enumerate(segs):
            seg_text = "\n\n".join(seg)
            nt = max(150, int(len(seg_text.split()) * 0.2))
            notes.append(ask(NOTES_PROMPT.format(part=f"{i + 1} von {len(segs)}", title=title, target=nt,
                                                 language_rule=lang_rule), seg_text, nt // 4, nt * 3))
        text = "\n\n".join(notes)
    prompt = SUMMARY_PROMPT.format(title=title, source=source or "unbekannt", target=target,
                                   speech_rules=speech_rules(lang_rule), header=LLM_HEADER)
    meta = {}
    t = parse_header(ask(prompt, text, target // 3, target * 3), meta)
    return [x.strip() for x in re.split(r"\n\s*\n", t) if x.strip()], meta


def llm_polish(title, source, blocks, local=False, translate=False):
    """Speech-ready paragraphs. Segments the LLM can't handle fall back to raw text.
    Returns (paragraphs, number_of_segments_polished)."""
    segs, cur, n = [], [], 0
    for b in blocks:
        w = len(b.split())
        if cur and n + w > (OLLAMA_SEGMENT_WORDS if local or LLM_MODELS[:1] and LLM_MODELS[0].startswith("ollama/") else LLM_SEGMENT_WORDS):
            segs.append(cur); cur, n = [], 0
        cur.append(b); n += w
    if cur:
        segs.append(cur)
    result, ok, dead, meta = [], 0, set(), {}
    for i, seg in enumerate(segs):
        part = f"Dies ist Teil {i + 1} von {len(segs)} des Textes; setze nahtlos fort, ohne Ein- oder Überleitung." if len(segs) > 1 else ""
        src_text = "\n\n".join(seg)
        readable_words = sum(len(block.split()) for block in raw_placeholders(seg))
        prompt = LLM_PROMPT.format(title=title, source=source or "unbekannt", part=part,
                                   header=LLM_HEADER if i == 0 else "",
                                   language_rule=LANG_TRANSLATE if translate else LANG_KEEP)
        for model in ([f"ollama/{OLLAMA_MODEL}"] if local else LLM_MODELS):
            if model in dead:
                continue
            try:
                t = model_call(model, prompt, src_text)
            except Exception as e:
                log(f"  llm {model}: {e}")
                dead.add(model)  # quota/login problems: don't retry this model for later segments
                continue
            segment_meta = {}
            if i == 0:
                t = parse_header(t, segment_meta)
            in_w, out_w = len(src_text.split()), len(t.split())
            # Full readings may trim clutter and code, but should not collapse into summaries.
            minimum = max(min(15, readable_words), readable_words * (0.3 if translate else 0.4))
            if out_w < minimum or out_w > in_w * (2.0 if translate else 1.6) + 50:
                log(f"  llm {model}: implausible length {out_w} vs {in_w} words, ignored")
                continue
            log(f"  llm {model}: segment {i + 1}/{len(segs)} {in_w} -> {out_w} words")
            meta.update(segment_meta)
            result += [x.strip() for x in re.split(r"\n\s*\n", t) if x.strip()]
            ok += 1
            break
        else:
            if translate:  # never read untranslated foreign text with the German voice; retry next run
                raise RuntimeError(f"translation of segment {i + 1}/{len(segs)} failed")
            log(f"  segment {i + 1}/{len(segs)}: using unpolished text")
            result += raw_placeholders(seg)
    return result, ok, meta


def article_text(b, use_llm=True, voices=None):
    c = b["content"]
    tags = {(t.get("name") or "").strip().lower() for t in b.get("tags") or []}
    local = bool(tags & LOCAL_TAGS)
    translate = bool(tags & TRANSLATE_TAGS)
    summary = bool(tags & SUMMARY_TAGS)
    if summary:
        log("  tag -> summary mode")
    if local:
        log("  tag -> local mode: text stays in the LAN (Ollama)")
    title = b.get("title") or c.get("title") or c.get("fileName") or "Ohne Titel"
    url = c.get("url") or c.get("sourceUrl")
    source = c.get("publisher") or re.sub(r"^www\.", "", urllib.parse.urlparse(url or "").hostname or "")
    title = re.sub(r"^\(\d+\)\s*", "", title)
    if re.search(r"\.pdf$", title, re.I):  # bare file name -> readable title
        title = re.sub(r"[_]+", " ", title[:-4]).strip()
    if source:
        title = re.sub(r"\s*[-|–]\s*" + re.escape(source) + r"\s*$", "", title)
    fetched, kind = False, c.get("type")
    if kind == "text":
        blocks = [x.strip() for x in re.split(r"\n\s*\n", c.get("text") or "") if x.strip()]
    elif kind == "asset" and c.get("assetType") == "pdf":
        blocks = pdf_blocks(c.get("content"))
        kind = "pdf"
    elif kind == "asset":
        log(f"  asset type {c.get('assetType')!r} not supported")
        return None
    else:
        blocks = html_blocks(c.get("htmlContent"), keep_raw=use_llm)
        if sum(len(x.split()) for x in blocks) < 40 and url and use_llm:
            try:
                blocks = html_blocks(fetch_page(url), keep_raw=True, prefer_main=True); fetched = True
                log(f"  karakeep had no text, fetched page directly ({sum(len(x.split()) for x in blocks)} words raw)")
            except Exception as e:
                log(f"  direct fetch failed: {e}")
    blocks = [x for x in blocks if len(x) > 1]
    raw_lang = detect_lang(" ".join(blocks)) if blocks else "German"
    if raw_lang == "Other" and not translate:
        translate = True  # no voice for this language -> German translation is the only sensible output
        log("  language is neither German nor English -> translating to German")
    if (translate or summary) and not use_llm:
        return None
    if translate and raw_lang != "German":
        log("  translate mode: -> German")
    target_lang = "German" if translate else raw_lang
    if voices is not None and blocks and not voices.get(target_lang):
        raise Deferred(f"no voice configured for {target_lang}")
    blocks, truncated = cap_words(blocks, SUMMARY_MAX_WORDS if summary else MAX_WORDS)
    polished = 0
    if summary and blocks:
        blocks, meta = llm_summary(title, source, blocks, local=local,
                                   translate=translate and raw_lang != "German")
        polished = 1
        title, source = meta.get("title") or title, meta.get("source", source)
    elif use_llm and blocks:
        blocks, polished, meta = llm_polish(title, source, blocks, local=local,
                                            translate=translate and raw_lang != "German")
        if meta.get("title"):
            title = meta["title"]
        if "source" in meta:
            source = meta["source"]
        if not polished and (fetched or kind == "pdf"):
            return None  # raw full-page / PDF text without LLM cleanup is too messy to read
    else:
        blocks = raw_placeholders(blocks)
    blocks = [clean_block(x) for x in blocks]
    blocks = [x for x in blocks if len(x) > 1]
    blocks = dedupe(blocks, title)
    words = sum(len(x.split()) for x in blocks)
    if words < 40:
        return None
    lang = "German" if translate else detect_lang(" ".join(blocks))
    if lang == "German":
        intro = clean_block(title) + (f" Quelle: {source}." if source else "") + \
            (" Eine Zusammenfassung." if summary else "") + \
            (" Automatisch übersetzt." if translate and raw_lang != "German" else "")
        outro = ("Ende der Zusammenfassung." if summary else
                 ("Der Text wurde hier aus Längengründen abgeschnitten. " if truncated else "") +
                 ("Ende des Dokuments." if kind == "pdf" else "Ende des Artikels."))
    else:
        intro = clean_block(title) + (f" Source: {source}." if source else "") + (" A summary." if summary else "")
        outro = ("End of summary." if summary else
                 ("The text was cut off here because of its length. " if truncated else "") +
                 ("End of document." if kind == "pdf" else "End of article."))
    paras = [intro] + blocks + [outro]
    body = "\n\n".join("\n".join(split_chunks(p)) for p in paras)
    if summary:
        title = ("Zusammenfassung: " if lang == "German" else "Summary: ") + title
    return {"title": title, "source": source, "url": url, "lang": lang, "summary": summary,
            "words": words, "body": body, "excerpt": " ".join(blocks)[:600],
            "polished": polished, "local": local, "translated": translate and raw_lang != "German"}


# ---------------------------------------------------------------- TTS (local or via ssh)

def run(cmd, **kw):
    return subprocess.run(cmd, check=True, text=True, **kw)


LOCAL_TTS = TTS_HOST.lower() in ("local", "localhost", "")
TTS_PY_COMMAND = "~/" + shlex.quote(TTS_PY[2:]) if TTS_PY.startswith("~/") else shlex.quote(TTS_PY)


def tts_shell(cmd):
    """argv running a shell command in $HOME on the TTS host."""
    return ["bash", "-c", f"cd ~ && {cmd}"] if LOCAL_TTS else ["ssh", *SSH_OPTS, TTS_HOST, cmd]


def tts_available():
    """Check the renderer's prerequisites without loading the model."""
    checks = (f"cd {shlex.quote(TTS_DIR)} && test -r tts.py && command -v {TTS_PY_COMMAND}"
              " && command -v timeout && command -v ffmpeg")
    if TTS_MODEL.startswith("/"):
        checks += f" && test -r {shlex.quote(TTS_MODEL + '/config.json')}"
    try:
        subprocess.run(tts_shell(checks), check=True, timeout=60,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        return True
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        detail = e.stderr if isinstance(e, subprocess.CalledProcessError) else str(e)
        log(f"TTS host {TTS_HOST} not ready: {(detail or '').strip()[:200] or 'missing renderer or prerequisite'}")
        return False


def tts_copy(src, dst, upload):
    """Copy a file to (upload) or from the TTS host; remote paths are relative to $HOME."""
    if LOCAL_TTS:
        home = os.path.expanduser("~")
        a, b = (src, os.path.join(home, dst)) if upload else (os.path.join(home, src), dst)
        shutil.copyfile(a, b)
    else:
        run(["scp", "-q", *SSH_OPTS, src, f"{TTS_HOST}:{dst}"] if upload else ["scp", "-q", *SSH_OPTS, f"{TTS_HOST}:{src}", dst],
            timeout=900)


def synthesize(bid, art, out_mp3, voice):
    with tempfile.NamedTemporaryFile("w", suffix=".txt", encoding="utf-8", delete=False) as f:
        f.write(art["body"]); local_txt = f.name
    job = f"jobs/{secrets.token_hex(16)}"
    remote = f"{TTS_DIR}/{job}"
    tmp = out_mp3 + ".part"
    try:
        run(tts_shell(f"mkdir -p {shlex.quote(TTS_DIR)}/jobs"), timeout=60)
        tts_copy(local_txt, f"{remote}.txt", upload=True)
        log(f"TTS {bid}: {art['words']} words, {art['lang']}, voice {voice}, host {TTS_HOST}")
        limit = math.ceil(1200 + art["words"] * 1.2)
        options = [f"{name}={value}" for name, value in (("TTS_BATCH", TTS_BATCH), ("TTS_MODEL", TTS_MODEL)) if value]
        args = shlex.join([*options, "timeout", "-k", "15s", f"{limit}s"])
        renderer_args = shlex.join(["tts.py", f"{job}.txt", f"{job}.mp3", art["lang"], voice])
        command = f"cd {shlex.quote(TTS_DIR)} && exec env {args} {TTS_PY_COMMAND} {renderer_args} 2>&1"
        p = subprocess.Popen(tts_shell(command),
                             stdout=subprocess.PIPE, text=True)
        timed_out = threading.Event()

        def kill_on_timeout():
            timed_out.set()
            p.kill()

        # Backstop if SSH stays open after the renderer's own deadline.
        watchdog = threading.Timer(limit + 30, kill_on_timeout)
        watchdog.start()
        duration = None
        try:
            with p.stdout:
                for line in p.stdout:
                    line = line.rstrip()
                    if line.startswith("DURATION "):
                        duration = float(line.split()[1])
                    progress = re.search(r"chunk (\d+)/", line)
                    if line.startswith(("model", "DURATION", "total", "Traceback", "Reducing TTS batch")) or "Error" in line \
                            or progress and int(progress.group(1)) % 40 == 0:
                        log("  tts:", line)
            rc = p.wait()
        finally:
            watchdog.cancel()
            if p.poll() is None:
                p.kill()
                p.wait()
        if timed_out.is_set() or rc in (124, 137):
            raise RuntimeError(f"tts.py killed after {limit}s timeout")
        if rc != 0 or duration is None or not math.isfinite(duration) or duration <= 0:
            raise RuntimeError(f"tts.py failed (exit {rc})")
        tts_copy(f"{remote}.mp3", tmp, upload=False)
        if not os.path.getsize(tmp):
            raise RuntimeError("tts.py produced an empty MP3")
        os.replace(tmp, out_mp3)
        return duration
    finally:
        os.unlink(local_txt)
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        try:
            paths = shlex.join([f"{remote}.txt", f"{remote}.mp3"])
            subprocess.run(tts_shell(f"rm -f -- {paths}"), check=True, timeout=30,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.SubprocessError):
            log(f"TTS {bid}: could not remove temporary files on {TTS_HOST}")


# ---------------------------------------------------------------- feed

def fmt_dur(s):
    s = int(round(s))
    return f"{s // 3600}:{s // 60 % 60:02d}:{s % 60:02d}"


def write_feed(state, pubdir, base):
    items = sorted((e for k, e in state.items() if not k.startswith("_") and isinstance(e, dict) and e.get("status") == "done"),
                   key=lambda e: e["published"], reverse=True)
    rows = []
    for e in items:
        mp3 = os.path.join(pubdir, "ep", e["file"])
        if not os.path.exists(mp3):
            continue
        desc = f"{e['excerpt']}…\n\nOriginal: {e.get('url') or ''}"
        rows.append(f"""    <item>
      <title>{escape(e['title'])}</title>
      <description>{escape(desc)}</description>
      <link>{escape(e.get('url') or base)}</link>
      <guid isPermaLink="false">karakeep-{e['id']}-{e['published']}</guid>
      <pubDate>{email.utils.format_datetime(dt.datetime.fromisoformat(e['published']))}</pubDate>
      <enclosure url="{escape(base + 'ep/' + e['file'])}" length="{os.path.getsize(mp3)}" type="audio/mpeg"/>
      <itunes:duration>{fmt_dur(e['duration'])}</itunes:duration>
      <itunes:author>{escape(e.get('source') or 'Karakeep')}</itunes:author>
      <itunes:explicit>false</itunes:explicit>
    </item>""")
    now = email.utils.format_datetime(dt.datetime.now(dt.timezone.utc))
    cover = f'\n    <itunes:image href="{base}cover.png"/>\n    <image><url>{base}cover.png</url><title>{escape(FEED_TITLE)}</title><link>{base}feed.xml</link></image>' \
        if os.path.exists(os.path.join(pubdir, "cover.png")) else ""
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" xmlns:atom="http://www.w3.org/2005/Atom">
  <channel>
    <title>{escape(FEED_TITLE)}</title>
    <link>{base}feed.xml</link>
    <atom:link href="{base}feed.xml" rel="self" type="application/rss+xml"/>
    <description>Artikel aus der Karakeep-Liste „{escape(LIST_NAME)}“, vorgelesen von Qwen3-TTS.</description>
    <language>de</language>
    <lastBuildDate>{now}</lastBuildDate>
    <itunes:author>Karakeep</itunes:author>
    <itunes:block>yes</itunes:block>
    <itunes:explicit>false</itunes:explicit>
    <itunes:category text="Technology"/>{cover}
{chr(10).join(rows)}
  </channel>
</rss>
"""
    tmp = os.path.join(pubdir, "feed.xml.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(xml)
    os.replace(tmp, os.path.join(pubdir, "feed.xml"))


# ---------------------------------------------------------------- main

def process_once(env, state, pubdir, save):
    """Process at most one pending item."""
    now_dt = dt.datetime.now(dt.timezone.utc)
    now = now_dt.isoformat(timespec="seconds")
    for k, e in state.items():  # give failed items another round after a cool-down
        if k.startswith("_") or not isinstance(e, dict) or e.get("status") == "done":
            continue
        if not e.get("failed_at"):
            continue
        if e.get("attempts", 0) >= MAX_ATTEMPTS and e.get("rounds", 0) < RETRY_ROUNDS and \
                now_dt - dt.datetime.fromisoformat(e["failed_at"]) > dt.timedelta(hours=RETRY_HOURS):
            e["attempts"], e["rounds"] = 0, e.get("rounds", 0) + 1
            log(f"{k}: retry round {e['rounds']} after earlier failure: {str(e.get('error'))[:120]}")
    pending = []
    cooling_down = exhausted = 0
    for bookmark in candidates(env, state):
        entry = state.get(bookmark["id"], {})
        if entry.get("status") == "done":
            continue
        # Older versions could leave an exhausted entry without a failure timestamp.
        if entry.get("attempts", 0) < MAX_ATTEMPTS or not entry.get("failed_at"):
            pending.append(bookmark)
        elif entry.get("rounds", 0) < RETRY_ROUNDS:
            cooling_down += 1
        else:
            exhausted += 1
    seen = state.setdefault("_first_seen", {})
    for b in pending:
        seen.setdefault(b["id"], now)
    pending.sort(key=lambda b: (seen[b["id"]], b.get("createdAt") or ""))
    log(f"{len(pending)} pending, {cooling_down} cooling down, {exhausted} out of retries")
    save()  # persists _first_seen even when nothing is processed
    voices = {lang: env.get(key) or VOICE_DEFAULTS.get(lang) for lang, key in VOICE_KEYS.items()}
    free_gb = shutil.disk_usage(pubdir).free / 1e9
    if pending and free_gb < MIN_FREE_GB:
        log(f"only {free_gb:.1f} GB free, not rendering")
        pending = []
    if pending and not tts_available():  # don't burn attempts while the TTS host is down
        pending = []
    for item in pending:  # first item that isn't deferred gets processed, one per run
        bid = item["id"]
        entry = state.setdefault(bid, {"id": bid, "attempts": 0})
        attempts = min(entry.get("attempts", 0) + 1, MAX_ATTEMPTS)
        try:
            art = article_text(api(env, f"/bookmarks/{bid}?includeContent=true"), voices=voices)
            if art is None:
                entry.update(status="failed", error="no readable article text (crawl failed?)", attempts=MAX_ATTEMPTS,
                             failed_at=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"))
                log(f"{bid}: no text, skipped")
            else:
                voice = voices.get(art["lang"])
                if not voice:
                    raise Deferred(f"no voice configured for {art['lang']}")
                os.makedirs(os.path.join(DATA, "texts"), exist_ok=True)
                with open(os.path.join(DATA, "texts", f"{bid}.txt"), "w", encoding="utf-8") as f:
                    f.write(art["body"])
                fname = f"{bid}.mp3"
                dur = synthesize(bid, art, os.path.join(pubdir, "ep", fname), voice)
                entry.update(status="done", file=fname, duration=dur, error=None, voice=voice, attempts=attempts,
                             published=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
                             **{k: art[k] for k in ("title", "source", "url", "lang", "words", "excerpt", "polished", "local", "translated", "summary")})
                entry.pop("failed_at", None)
                log(f"{bid}: done, {fmt_dur(dur)}")
        except Deferred as e:
            entry.update(status="deferred", error=str(e))
            entry.pop("failed_at", None)
            log(f"{bid}: deferred ({e})")
            save()
            continue
        except Exception as e:  # keep going next run; attempts limit stops retry loops
            entry.update(status="failed", error=str(e)[:500], attempts=attempts,
                         failed_at=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"))
            log(f"{bid}: FAILED {e}")
        save()
        break


def main():
    import argparse
    parser = argparse.ArgumentParser(description="karakeep-podcast: Karakeep bookmarks -> podcast")
    parser.add_argument("--rebuild-feed", action="store_true", help="Only rebuild the RSS feed")
    args = parser.parse_args()

    os.makedirs(DATA, exist_ok=True)
    with open(os.path.join(DATA, ".lock"), "a") as lock:
        try:  # a manual run while the timer's run is busy would race on state.json
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("another run is active, exiting")
            return
        poll(args.rebuild_feed)


def poll(rebuild_feed):
    if not PUBLIC_URL:
        sys.exit("PODCAST_PUBLIC_URL is not set (podcast.env), e.g. https://podcast.example.org")
    env = load_env()
    if not rebuild_feed and not env.get("KARAKEEP_API_KEY"):
        sys.exit("KARAKEEP_API_KEY is not set (podcast.env)")
    token = env["FEED_TOKEN"]
    pubdir = os.path.join(DATA, "public", token)
    os.makedirs(os.path.join(pubdir, "ep"), exist_ok=True)
    cover = os.path.join(BASE, "docs", "cover.png")
    if not os.path.exists(os.path.join(pubdir, "cover.png")) and os.path.exists(cover):
        shutil.copyfile(cover, os.path.join(pubdir, "cover.png"))  # replace the file in pubdir to use your own
    base = f"{PUBLIC_URL}/{token}/"
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
    except FileNotFoundError:
        state = {}

    def save():
        with open(STATE_FILE + ".tmp", "w", encoding="utf-8") as f:
            json.dump(state, f, indent=1, ensure_ascii=False)
        os.replace(STATE_FILE + ".tmp", STATE_FILE)

    try:
        if not rebuild_feed:
            process_once(env, state, pubdir, save)
    finally:
        write_feed(state, pubdir, base)


if __name__ == "__main__":
    main()
