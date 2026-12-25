<p align="center">
  <img src="docs/icon.png" alt="karakeep-podcast icon" width="140">
</p>

<h1 align="center">karakeep-podcast</h1>

<p align="center"><b>Your read-later list as a private podcast.</b><br>
Save an article in Karakeep, then listen to it in your podcast app, read by an AI voice running on your own GPU.</p>

<p align="center">
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-1e2a91"></a>
  <img alt="Python 3.10+, stdlib only" src="https://img.shields.io/badge/python-3.10%2B%20·%20stdlib%20only-2f2f78">
  <img alt="TTS: Qwen3-TTS" src="https://img.shields.io/badge/TTS-Qwen3--TTS%201.7B-c8901e">
  <img alt="Works with Karakeep" src="https://img.shields.io/badge/works%20with-Karakeep-473a5c">
</p>

**karakeep-podcast** turns the articles and PDFs you save in [Karakeep](https://karakeep.app) into
episodes of a private podcast. Save something, and a little later it shows up in Apple Podcasts,
Overcast or AntennaPod, read aloud by a natural-sounding voice that runs on your own GPU.

Before anything is spoken, a language model rewrites the text *for the ear*: menus, ads and
cookie banners go, `5 V` becomes "five volts", tables and code blocks get described instead of
read character by character, and the title isn't repeated three times.

> 🎧 **Listen to a sample:** [German voice](docs/samples/sample-de.mp3) · [English voice](docs/samples/sample-en.mp3)
> (about 30 seconds each, rendered with the voices that ship in this repo)

## Features

- **Zero-click:** add a bookmark to the Karakeep list `Podcast`, or just ★ favourite it.
- **Written for listening:** an LLM produces a complete, speakable script and does not summarise
  unless you ask. It uses your ChatGPT subscription through [opencode](https://opencode.ai), or any
  [Ollama](https://ollama.com) model.
- **Articles and PDFs:** reader-mode HTML, Karakeep's PDF text, and a fallback that fetches the page itself.
- **German and English** with a voice for each, detected automatically. Any other language is
  translated into German.
- **Tags change the mode, and you can combine them:**

  | Tag | Effect |
  |---|---|
  | `pod-summary` | A 2–9 minute spoken summary instead of the full text. Long documents are condensed in parts first (map-reduce). |
  | `pod-local` | Sensitive documents: only your local Ollama sees the text. Nothing goes to a cloud LLM. |
  | `pod-translate` | Translate into German, whatever the source language. |

- **Good audio:** Qwen3-TTS 1.7B voice cloning, batched for about 6× speed. Natural pauses between
  paragraphs, loudness-normalised to −16 LUFS, 96 kbit/s mono MP3.
- **Private feed:** standard RSS with iTunes tags behind a secret URL. It is marked `itunes:block`
  and `noindex`, and nginx serves nothing outside the token path.
- **Low-maintenance:** the poller is a single Python file with no dependencies. It runs from a
  systemd timer, handles one bookmark per run oldest first, and retries each one up to 3 times.

## How it works

<p align="center"><img src="docs/workflow.png" alt="Workflow: Karakeep → podcaster.py → LLM script → Qwen3-TTS on a GPU box → feed → nginx → HTTPS → podcast app" width="100%"></p>

1. **Collect.** `podcaster.py` asks the Karakeep API for the bookmarks in the list `Podcast` and
   for all favourites. New ones are queued in `data/state.json`.
2. **Extract.** It takes the reader HTML or PDF text. Comment sections, sidebars and boilerplate
   are dropped, and code blocks and tables are marked so the LLM can describe them.
3. **Write the script.** The text goes to the LLM in segments of about 4,500 words. The model
   returns a speakable title and source, plus the full text rewritten for speech. If a segment
   fails, it is read raw rather than skipped.
4. **Speak.** The script is split into chunks of at most 380 characters at sentence boundaries. It
   is copied to the GPU machine (via ssh, or locally) and rendered by `tts/tts.py` with the voice
   for its language.
5. **Publish.** The MP3 goes into `data/public/<FEED_TOKEN>/ep/` and `feed.xml` is rewritten. A
   tiny nginx container serves that folder, and your reverse proxy or tunnel adds HTTPS.

Each episode starts with a short spoken intro (title, source, and whether it is a summary or a
translation) and ends with an outro, so you always know what you're listening to.

## Requirements

| Part | What you need |
|---|---|
| Server | Linux with Python 3.10+, Docker, systemd (user units), and a running Karakeep with an API key |
| TTS | NVIDIA GPU with CUDA PyTorch and `ffmpeg`. Can be the same machine, or any host reachable by ssh. The model is 4.3 GB; batched rendering of long chunks needs considerably more memory, so lower `TTS_BATCH` on smaller GPUs. |
| LLM (optional) | [opencode](https://opencode.ai) logged in to a provider (e.g. a ChatGPT subscription), **or** an Ollama server. Without an LLM, episodes are read from the raw text. |
| HTTPS | Anything that can proxy a domain to `127.0.0.1:3007`: Caddy, Nginx Proxy Manager, Traefik, Cloudflare Tunnel, or the autossh example in [`examples/`](examples/) |

## Quick start

```bash
git clone https://github.com/<you>/karakeep-podcast.git ~/karakeep-podcast
cd ~/karakeep-podcast
cp podcast.env.example podcast.env && chmod 600 podcast.env
$EDITOR podcast.env          # KARAKEEP_API_KEY, PODCAST_PUBLIC_URL, PODCAST_TTS_HOST, …
```

**1. TTS host.** This is the GPU machine, either the same box or another one reachable by ssh:

```bash
# copy the tts/ folder (script + voices) to ~/podcast-tts on the TTS host
scp -r tts gpu-box:podcast-tts         # or: cp -r tts ~/podcast-tts   with PODCAST_TTS_HOST=local
ssh gpu-box
python3 -m venv ~/venvs/qwen-tts && . ~/venvs/qwen-tts/bin/activate
pip install torch torchaudio            # use the CUDA build for your platform
pip install -r ~/podcast-tts/requirements.txt
cd ~/podcast-tts && echo 'Hallo! Das ist ein Test.' > /tmp/t.txt && python tts.py /tmp/t.txt /tmp/t.mp3 German de_thorsten
```

The first run downloads the model. Then set `PODCAST_TTS_HOST=gpu-box` and
`PODCAST_TTS_PYTHON=~/venvs/qwen-tts/bin/python` in `podcast.env`.

**2. Feed web server.**

```bash
docker compose up -d
curl -s 127.0.0.1:3007/healthz                       # → ok
```

Point your HTTPS reverse proxy for `PODCAST_PUBLIC_URL` at `http://127.0.0.1:3007`.

**3. Poller.**

```bash
python3 podcaster.py                 # one run: queues bookmarks, renders the oldest, writes the feed
mkdir -p ~/.config/systemd/user
cp systemd/podcast-poller.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now podcast-poller.timer
loginctl enable-linger "$USER"       # keep the timer running when you're logged out
```

The unit files assume the repo lives in `~/karakeep-podcast`. Adjust `WorkingDirectory` and
`ExecStart` in the installed service if it doesn't. The user timer triggers a poll after startup
and catches up on missed schedules; each poll checks Karakeep again and processes at most one
bookmark. If you update an already enabled timer, restart it after `daemon-reload` to use the new schedule.
For startup without a login, enable Docker at boot and configure your HTTPS proxy or tunnel
to start automatically too. SSH to a remote renderer or tunnel host must work without prompts.

**4. Subscribe.** Your feed URL is `PODCAST_PUBLIC_URL/<FEED_TOKEN>/feed.xml`. The token is
generated on the first run and written to `podcast.env`.
In Apple Podcasts: *Library → … → Follow a Show by URL*.

## Configuration

Everything is set in `podcast.env`; see [`podcast.env.example`](podcast.env.example) for the full list.

| Variable | Default | Meaning |
|---|---|---|
| `KARAKEEP_API_KEY` | — | Karakeep API key (required) |
| `PODCAST_PUBLIC_URL` | — | Public base URL of the feed (required) |
| `FEED_TOKEN` | generated | Secret path segment of the feed URL |
| `KARAKEEP_URL` | `http://127.0.0.1:3005` | Karakeep base URL |
| `PODCAST_LIST` | `Podcast` | Karakeep list to read |
| `PODCAST_INCLUDE_FAVOURITES` | `1` | Also turn favourites into episodes |
| `PODCAST_TTS_HOST` | `local` | ssh alias of the GPU host, or `local` |
| `PODCAST_TTS_DIR` | `podcast-tts` | `tts/` folder on the TTS host, relative to `$HOME` |
| `PODCAST_TTS_PYTHON` | `python3` | Python interpreter with `qwen-tts` installed |
| `PODCAST_TTS_BATCH` | unset | Override the initial batch size on the TTS host; lower it if the GPU is shared. |
| `PODCAST_TTS_MODEL` | unset | Override the renderer's model ID or use an absolute path to a local model snapshot for offline rendering. |
| `VOICE_DE` / `VOICE_EN` | `de_thorsten` / `en_hifi9136` | Voice per language (`tts/ref/<name>.wav`) |
| `PODCAST_LLM_MODELS` | `openai/gpt-6.1-terra,openai/gpt-6-luna` | Models tried in order: opencode model ids (`opencode models`) or `ollama/<model>`. Leave empty for no polishing. |
| `OPENCODE_BIN` | `~/.opencode/bin/opencode` | Path to opencode |
| `PODCAST_OLLAMA_URL` | `http://127.0.0.1:11434` | Ollama server used by `pod-local` and `ollama/…` models |
| `PODCAST_OLLAMA_MODEL` | `qwen3:14b` | Model used by `pod-local` |
| `PODCAST_SUMMARY_TAGS` / `_LOCAL_TAGS` / `_TRANSLATE_TAGS` | `pod-summary` / `pod-local` / `pod-translate` | Tag names (comma-separated lists) |
| `PODCAST_MAX_WORDS` | `15000` | Longer texts are cut, roughly 1.7 h of audio |
| `PODCAST_TITLE` | `Karakeep vorgelesen` | Podcast title shown in the app |
| `PODCAST_RETRY_HOURS` / `PODCAST_RETRY_ROUNDS` | `12` / `3` | Failed items get another 3 attempts after this cool-down, at most this many times |
| `PODCAST_MIN_FREE_GB` | `2` | Don't render when the disk is this full |
| `TTS_BATCH`, `TTS_DEVICE` (TTS host env) | `8`, `cuda:0` | Initial chunks per batch (reduced on supported GPU allocation errors), torch device |

**Cover art:** on the first run, `docs/cover.png` is copied to `data/public/<FEED_TOKEN>/cover.png`.
Replace that file with your own square PNG (1400×1400 or larger).

## Voices

| Voice | Language | Source | License |
|---|---|---|---|
| `de_thorsten` | German, male | [Thorsten-Voice](https://www.thorsten-voice.de/) | CC0 1.0 |
| `en_hifi9136` | English, female | Hi-Fi TTS dataset (NVIDIA, 2021), speaker 9136 | CC BY 4.0 |

Details, attribution, and how to add your own voice: [`tts/ref/README.md`](tts/ref/README.md).
Only clone voices you have the right to use.

## Operations

```bash
journalctl --user -u podcast-poller.service -f              # live log
systemctl --user list-timers podcast-poller.timer           # next scheduled run
systemctl --user start podcast-poller.service --no-block    # run now
python3 podcaster.py --rebuild-feed                         # only rewrite feed.xml
```

- **Re-render an episode.** First stop the timer **and** the service, because a running poller
  rewrites `state.json`:
  `systemctl --user stop podcast-poller.timer podcast-poller.service`.
  Then delete the bookmark's entry from `data/state.json` and its MP3, and start the timer again.
- **Rotate the feed URL.** Change `FEED_TOKEN`, rename `data/public/<old>` to `data/public/<new>`,
  run `--rebuild-feed`, and re-subscribe.
- **Read along.** The final spoken script of every episode is in `data/texts/<id>.txt`.
- **Failures.** Errors are recorded per item in `data/state.json`, with 3 attempts per round and
  another round after `PODCAST_RETRY_HOURS`. Before an attempt is used up, the poller checks that the
  renderer and its prerequisites are available. An interrupted poll does not spend an attempt.
  Items whose language has no voice are `deferred` and don't use up attempts. A successful poll can still have
  failed bookmarks: the journal reports pending, cooling-down and exhausted counts separately.
- **Robustness.** ssh/scp run with `BatchMode` and keep-alives, every rendering job is bounded by
  `timeout` on the TTS host, a lock file prevents overlapping runs, and the nginx container runs
  read-only with all but four capabilities dropped.

## Good to know

- **Language.** The script prompts are written in German, and translation always targets German.
  Built-in voices exist for German and English. Supporting another target language means adding a
  voice and adapting the prompts.
- **Privacy.** Without `pod-local`, the article text is sent to whichever cloud model opencode
  uses. Audio is always generated locally. The feed is protected only by its secret URL; there is
  no login.
- **Speed.** Rendering is batched, about 6× faster than one chunk at a time. On the development
  machine a 40-minute article is ready in about half an hour; smaller GPUs will be slower.

## Credits

- [Karakeep](https://github.com/karakeep-app/karakeep): the bookmark manager this builds on
- [Qwen3-TTS](https://huggingface.co/Qwen/Qwen3-TTS-12Hz-1.7B-Base) by the Qwen team (Apache 2.0)
- [Thorsten-Voice](https://www.thorsten-voice.de/) by Thorsten Müller (CC0)
- [Hi-Fi Multi-Speaker English TTS Dataset](https://arxiv.org/abs/2104.01497) by NVIDIA (CC BY 4.0)

## License

The code is under the [MIT license](LICENSE). The voice reference clips in `tts/ref/` keep their
own licenses (CC0 / CC BY 4.0), see [`tts/ref/README.md`](tts/ref/README.md).
