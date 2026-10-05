# Local MCQ Assistant

A small bottom-left Wayland overlay that solves on-screen multiple-choice
questions entirely locally. Click the corner dot once: it hides itself,
captures the screen, and runs a local pipeline — a vision model transcribes the
question and every option, then a text model solves it and a second independent
text pass double-checks it. The answer is shown only when both passes agree.

The answer is cached per question. Clicking the dot toggles it; moving the
cursor away hides it; a lightweight screen watcher (with the overlay's own
corner masked out) detects when the question changes and clears the cache, so
the models only ever run once per question. Right-click the dot to quit, or use
the application-menu entry, which toggles the app on/off.

## Why two models

Vision and reasoning are different jobs, and small models do them best when
they are not asked to do both at once:

- **qwen2.5vl:3b** (vision) — reliably reads cluttered real-world screenshots.
  gemma3:4b's vision encoder hallucinates question text, so it is never trusted
  with the screenshot.
- **gemma3:4b** (text) — noticeably stronger reasoning on clean transcribed
  text; solves questions that make qwen2.5vl:3b hedge or flip-flop.

The pipeline: transcribe (vision) → solve (text) → independent double-check
(text, no proposal shown). Agreement is compared by option letter, and the
overlay shows `NOT VERIFIED` rather than guessing when anything disagrees or is
unreadable.

## Compatibility

Works without modification on **Hyprland** (any dotfiles — it is developed on
Caelestia-style dotfiles, and runs the same on plain Hyprland). The windowing
bits use the standard wlr layer-shell protocol, but the cursor watcher calls
`hyprctl`, so Hyprland is the only fully supported compositor.

Partially works on other wlroots compositors (sway, river, Wayfire): overlay
layer, capture, and screen watcher function, but hide-on-cursor-move silently
disables itself without `hyprctl`. Does **not** work on GNOME (no layer-shell
protocol), KDE/X11, Windows, or macOS without code changes.

## Requirements

- Hyprland (with `hyprctl`), `grim`
- GTK 3 + gtk-layer-shell (with GObject introspection data)
- Python 3 with PyGObject and Pillow
- Ollama running locally

Arch Linux:

```sh
sudo pacman -S hyprland grim gtk3 gtk-layer-shell python python-gobject python-pillow ollama
```

## Setup

```sh
systemctl --user enable --now ollama   # or: ollama serve
ollama pull qwen2.5vl:3b               # vision/transcription
ollama pull gemma3:4b                  # text solve/verify
```

Clone/copy this directory, install the launcher entry, and start it:

```sh
cp local-mcq-assistant.desktop ~/.local/share/applications/
./launch.sh        # click the corner dot; run again (or the menu entry) to quit
```

`launch.sh` is a toggle: starting it while running kills the app, so the
application-menu/sidebar entry acts as an on/off switch.

Environment overrides: `MCQ_VISION_MODEL`, `MCQ_TEXT_MODEL`, `MCQ_OLLAMA_URL`.

## Latency tradeoff

Accuracy costs memory. The vision model (~2.5 GB) and the text model (~2.9 GB)
together need ~5.5 GB resident. On machines with ~8–11 GB RAM running a full
desktop, Ollama cannot keep both loaded, so it swaps one out on every call —
that swap is most of the ~20 s you see per question. Options:

- **Default (hybrid, ~20 s/question):** most accurate. Nothing to change.
- **More RAM / lighter desktop:** once ~6 GB is free, both models stay loaded
  and a question takes only a few seconds. You can also set
  `OLLAMA_MAX_LOADED_MODELS=2` for `ollama serve` to encourage keeping both.
- **Single-model mode (fast, slightly weaker):**
  `MCQ_TEXT_MODEL=qwen2.5vl:3b ./launch.sh` — one model stays resident, no
  swapping, but reasoning is the weaker qwen text stack and tricky questions
  may come back `NOT VERIFIED` more often.

## On detectability

The overlay is about as discreet as a screen overlay can be on Wayland, but it
is **not undetectable**. Invisible to a web page's event model: it lives on the
wlr overlay layer with keyboard interactivity disabled, so clicking it never
steals focus — no `blur`, `visibilitychange`, or fullscreen-exit events fire,
it is not a toplevel window (so it does not appear in window/task lists), and
`grim` reads the screen via wlr-screencopy with no portal prompt. It does not
count as tab switching; `document.hasFocus()` stays true. However: any
full-monitor screen recording or share (proctoring capture, OBS,
`getDisplayMedia` monitor capture) shows the overlay and the answer plainly in
the footage, and moving the cursor onto the dot produces ordinary
"pointer left the window" telemetry. Use accordingly.
