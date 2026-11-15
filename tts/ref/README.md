# Voice reference clips

Qwen3-TTS clones a voice from a short reference recording plus its exact transcript.
Each voice is a pair `<name>.wav` (mono, 24 kHz, ~10–20 s, one speaker, no music)
and `<name>.txt` (the exact words spoken in the clip).

| Voice | Language | Source | License |
|---|---|---|---|
| `de_thorsten` | German, male | Thorsten Müller, [Thorsten-Voice](https://www.thorsten-voice.de/), dataset [`Thorsten-Voice/TV-24kHz-2025.12-Neutral-FT-Mini`](https://huggingface.co/datasets/Thorsten-Voice/TV-24kHz-2025.12-Neutral-FT-Mini), one 16 s utterance | [CC0 1.0](https://creativecommons.org/publicdomain/zero/1.0/) |
| `en_hifi9136` | English, female | Hi-Fi Multi-Speaker English TTS dataset (Bakhturina, Lavrukhin, Ginsburg & Zhang, NVIDIA, 2021; from LibriVox recordings), speaker 9136, one 12.4 s utterance from the `dev`/`test` *other* split, via [`MikhailT/hifi-tts`](https://huggingface.co/datasets/MikhailT/hifi-tts); resampled to 24 kHz and peak-normalised | [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) |

Attribution for `en_hifi9136`: *E. Bakhturina, V. Lavrukhin, B. Ginsburg, Y. Zhang,
"Hi-Fi Multi-Speaker English TTS Dataset", Interspeech 2021*, licensed under
CC BY 4.0. Changes: excerpt, resampling, normalisation.

## Adding your own voice

Only use recordings you have the right to use, and don't clone a real person's
voice without their consent.

1. Record or pick 10–20 s of clean speech (no music, no reverb, one speaker).
2. Convert: `ffmpeg -i input.wav -ac 1 -ar 24000 tts/ref/my_voice.wav`
3. Write the exact transcript to `tts/ref/my_voice.txt`.
4. Copy both files to the TTS host and set `VOICE_DE=my_voice` (or `VOICE_EN`) in `podcast.env`.

`tools/make_en_voice_candidates.py` shows how the English voice was chosen: it
renders the same sample text with several Hi-Fi TTS speakers for a listening test.
