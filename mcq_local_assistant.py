#!/usr/bin/env python3
"""Minimal full-screen MCQ overlay using a local Ollama vision model."""
import atexit, base64, hashlib, io, json, os, re, signal, subprocess, sys, threading, time, urllib.error, urllib.request
import gi
gi.require_version('Gtk', '3.0')
gi.require_version('Gdk', '3.0')
gi.require_version('GtkLayerShell', '0.1')
from gi.repository import Gdk, GLib, Gtk, GtkLayerShell, Pango
try:
    from PIL import Image
except ImportError:
    Image = None

APP_NAME = 'Local MCQ Assistant'
MODEL = os.getenv('MCQ_VISION_MODEL', 'qwen2.5vl:3b')
TEXT_MODEL = os.getenv('MCQ_TEXT_MODEL', 'qwen3:4b-instruct')
OLLAMA_URL = os.getenv('MCQ_OLLAMA_URL', 'http://127.0.0.1:11434')

def warm_models():
    """Keep models loaded in VRAM with infinite keep_alive while assistant is active."""
    for m in (MODEL, TEXT_MODEL):
        try:
            req = urllib.request.Request(
                f'{OLLAMA_URL}/api/generate',
                data=json.dumps({'model': m, 'keep_alive': -1}).encode(),
                headers={'Content-Type': 'application/json'}
            )
            with urllib.request.urlopen(req, timeout=15) as resp: resp.read()
        except Exception: pass

def unload_models():
    """Instantly flush models from VRAM when assistant is closed or toggled off."""
    for m in (MODEL, TEXT_MODEL):
        try:
            req = urllib.request.Request(
                f'{OLLAMA_URL}/api/generate',
                data=json.dumps({'model': m, 'keep_alive': 0}).encode(),
                headers={'Content-Type': 'application/json'}
            )
            with urllib.request.urlopen(req, timeout=5) as resp: resp.read()
        except Exception: pass

atexit.register(unload_models)

def _sig_handler(sig, frame):
    unload_models()
    sys.exit(0)

try:
    signal.signal(signal.SIGTERM, _sig_handler)
    signal.signal(signal.SIGINT, _sig_handler)
except Exception: pass

TRANSCRIBE_SYSTEM = '''You transcribe multiple-choice questions from screenshots. Return ONLY JSON with exactly these keys, in this order: transcription (the question and ALL its visible options, transcribed exactly and completely, nothing else), complete (true only if the question and every option are fully readable). Do not answer the question. Do not invent missing text.'''
TRANSCRIBE_PROMPT = 'Read this full-screen image. Locate the multiple-choice question (the one nearest the center if several are visible). Transcribe the question and every visible option exactly. Ignore sidebars, navigation, chat history, and the overlay control.'
SOLVER_SYSTEM = '''You solve multiple-choice questions. Reason concisely directly establishing the correct option. Return ONLY JSON with exactly these keys, in this order: reasoning (one or two concise sentences explaining the correct option), answer (the exact option label and text, or null), status (verified or uncertain), concerns (empty string or a concise limitation). Use uncertain and answer null if the question is ambiguous or you genuinely cannot establish the answer. You may use general knowledge. Never claim external sources were checked.'''
SOLVE_PROMPT = 'Solve this multiple-choice question. Consider each option before deciding.\n\n'
VERIFY_SYSTEM = '''You double-check multiple-choice questions. Work out the correct option directly on your own, ignoring any answers seen elsewhere. Return ONLY JSON with exactly these keys, in this order: reasoning (one or two concise sentences explaining the correct option), answer (the exact option label and text, or null), status (verified whenever you can establish an answer, otherwise uncertain), concerns (empty string or a concise limitation). Evaluate "All of the above" and "None of the above" options literally like any other option. You may use general knowledge. Never claim external sources were checked.'''
VERIFY_PROMPT = 'Double-check this multiple-choice question. Work out the correct option yourself.\n\n'
FREE_SOLVE_SYSTEM = '''You solve multiple-choice questions. Think step by step: evaluate every option briefly and explicitly, then decide. End your response with a final line exactly of the form: Final answer: X'''
CSS = b'''
#mcq-box { background-color: rgba(18, 28, 45, 0.95); border-radius: 10px; padding: 10px 16px; }
#mcq-label { color: white; font-size: 13px; font-weight: 500; }
'''

def parse_json(text):
    if not text or not isinstance(text, str):
        raise RuntimeError('Model returned an empty response.')
    text = text.strip()
    if text.startswith('```'):
        text = text.split('\n', 1)[1] if '\n' in text else text
        text = text.rsplit('```', 1)[0].strip()
    try:
        data = json.loads(text)
        if isinstance(data, dict): return data
    except json.JSONDecodeError:
        pass
    m = re.search(r'(\{[\s\S]*\})', text)
    if m:
        try:
            data = json.loads(m.group(1))
            if isinstance(data, dict): return data
        except json.JSONDecodeError:
            pass
    if text.startswith('{') and not text.endswith('}'):
        for attempt in [text + '"}', text + '}', text.rstrip(', \n\r\t') + '}', text.rstrip(', \n\r\t') + '"}']:
            try:
                data = json.loads(attempt)
                if isinstance(data, dict): return data
            except json.JSONDecodeError:
                pass
    raise RuntimeError('Model returned malformed JSON.')

def coerce(value):
    if value is None: return ''
    if isinstance(value, str): return value
    return json.dumps(value, ensure_ascii=False)

def normalized(data, transcription):
    reasoning, concerns = coerce(data.get('reasoning')), coerce(data.get('concerns'))
    answer = data.get('answer')
    if data.get('status') == 'verified' and isinstance(answer, str) and answer.strip():
        return {'status': 'verified', 'answer': answer.strip(), 'reasoning': reasoning, 'transcription': transcription, 'concerns': concerns}
    return {'status': 'uncertain', 'answer': None, 'reasoning': reasoning, 'transcription': transcription, 'concerns': concerns}

def answer_label(text):
    if not text or not isinstance(text, str):
        return None
    m_opt = re.match(r'^\s*option\s*\(?([A-Za-z])\)?(?:[\).:\-\s]|$)', text, re.IGNORECASE)
    if m_opt:
        return m_opt.group(1).upper()
    m_paren = re.match(r'^\s*[\(\[]([A-Za-z])[\)\]]', text)
    if m_paren:
        return m_paren.group(1).upper()
    m_delim = re.match(r'^\s*([A-Za-z])[\).:\-,]', text)
    if m_delim:
        return m_delim.group(1).upper()
    m_single = re.fullmatch(r'^\s*([A-Za-z])\s*$', text)
    if m_single:
        return m_single.group(1).upper()
    m_space = re.match(r'^\s*([A-Za-z])\s+(?!\s)', text)
    if m_space:
        first_word = text.strip().split()[0]
        if len(first_word) == 1 and first_word.isalpha():
            return first_word.upper()
    return None

def strip_label(text):
    if not text or not isinstance(text, str):
        return ''
    s = re.sub(r'^\s*(?:option\s+)?(?:[\(\[][A-Za-z][\)\]]|[A-Za-z][\).:\-,]|[\(\[][A-Za-z]|(?:[A-Za-z]\s+))[\).:\-,]?\s*', '', text, flags=re.IGNORECASE)
    if s == text:
        m = re.match(r'^\s*(?:option\s+)?[\(\[]?[A-Za-z][\)\]]?[\).:\-,]?\s*$', text, flags=re.IGNORECASE)
        if m:
            s = ''
    return re.sub(r'\s+', ' ', s).strip().lower().rstrip('.')

def option_line(transcription, label):
    for line in transcription.splitlines():
        if answer_label(line) == label and line.strip():
            return line.strip()
    return None

def resolve_label(answer, transcription):
    """Map a model's answer to an option label, by letter or by matching option text."""
    if not isinstance(answer, str) or not answer.strip():
        return None
    lines = [line for line in transcription.splitlines() if answer_label(line)]
    lab = answer_label(answer)
    if lab:
        for line in lines:
            if answer_label(line) == lab:
                rest, opt = strip_label(answer), strip_label(line)
                if not rest or not opt or rest in opt or opt in rest:
                    return lab
        # If lab was not found in lines, fall through to text match
    a = strip_label(answer)
    if a:
        for line in lines:
            opt = strip_label(line)
            if opt and (a in opt or opt in a):
                return answer_label(line)
    return None

def ollama(prompt, system, image_b64=None, model=None, raw=False, temperature=0, num_predict=None, num_ctx=None):
    ctx = num_ctx or (4096 if image_b64 else 2048)
    options = {'temperature': temperature, 'num_ctx': ctx}
    if num_predict: options['num_predict'] = num_predict
    payload = {'model': model or (MODEL if image_b64 else TEXT_MODEL), 'system': system, 'prompt': prompt, 'stream': False, 'options': options, 'keep_alive': -1}
    if not raw: payload['format'] = 'json'
    if image_b64: payload['images'] = [image_b64]
    request = urllib.request.Request(f'{OLLAMA_URL}/api/generate', data=json.dumps(payload).encode(), headers={'Content-Type':'application/json'})
    try:
        with urllib.request.urlopen(request, timeout=300) as response: body = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        err_msg = exc.read().decode('utf-8', errors='replace')
        try:
            err_data = json.loads(err_msg)
            err_msg = err_data.get('error', err_msg)
        except Exception:
            pass
        raise RuntimeError(f'Ollama HTTP {exc.code}: {err_msg}') from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f'Cannot reach local Ollama at {OLLAMA_URL}.') from exc
    if body.get('error'): raise RuntimeError(str(body['error']))
    text = body.get('response', '')
    return text if raw else parse_json(text)

def free_vote(transcription, model):
    text = ollama(transcription, FREE_SOLVE_SYSTEM, model=model, raw=True, temperature=0.6, num_predict=640)
    match = re.findall(r'(?i)\*?\*?final\s+answer\*?\*?:\*?\*?\s*(?:option\s*)?[\(\[]?\s*([A-Za-z])(?:\b|[\)\]\.\:])', text)
    return match[-1].upper() if match else None

def solve_mcq(transcription):
    """Three-pass arbiter first; free-form vote tiebreak when passes disagree."""
    solver = normalized(ollama(SOLVE_PROMPT + transcription, SOLVER_SYSTEM, num_predict=384), transcription)
    checker = normalized(ollama(VERIFY_PROMPT + transcription, VERIFY_SYSTEM, num_predict=384), transcription)
    lab1 = resolve_label(solver['answer'], transcription) if solver['status'] == 'verified' else None
    lab2 = resolve_label(checker['answer'], transcription) if checker['status'] == 'verified' else None
    if lab1 and lab1 == lab2:
        return {'status': 'verified', 'answer': option_line(transcription, lab1) or solver['answer'], 'reasoning': solver['reasoning'], 'transcription': transcription, 'concerns': ''}
    if solver['status'] == 'uncertain' and checker['status'] == 'uncertain':
        return {'status': 'uncertain', 'answer': None, 'reasoning': '', 'transcription': transcription, 'concerns': solver['concerns'] or checker['concerns'] or 'Question or options are unclear.'}
    arbiter = normalized(ollama(VERIFY_PROMPT + transcription, VERIFY_SYSTEM, model=MODEL, num_predict=384), transcription)
    lab3 = resolve_label(arbiter['answer'], transcription) if arbiter['status'] == 'verified' else None
    for lab, vote in ((lab1, solver), (lab2, checker)):
        if lab3 and lab3 == lab:
            return {'status': 'verified', 'answer': option_line(transcription, lab) or vote['answer'], 'reasoning': vote['reasoning'], 'transcription': transcription, 'concerns': ''}
    votes = [free_vote(transcription, TEXT_MODEL) for _ in range(2)] + [free_vote(transcription, MODEL) for _ in range(2)]
    votes = [v for v in votes if v]
    if votes:
        counts = {}
        for v in votes: counts[v] = counts.get(v, 0) + 1
        best, top = max(counts.items(), key=lambda kv: kv[1])
        if top >= 3 and top > len(votes) - top:
            line = option_line(transcription, best)
            if line:
                return {'status': 'verified', 'answer': line, 'reasoning': 'Reached by extended local vote.', 'transcription': transcription, 'concerns': ''}
    return {'status': 'uncertain', 'answer': None, 'reasoning': '', 'transcription': transcription, 'concerns': 'The local verification passes did not agree.'}

def focused_monitor_output():
    try:
        result = subprocess.run(['hyprctl', 'monitors', '-j'], capture_output=True, text=True, timeout=2, check=False)
        if result.returncode == 0:
            monitors = json.loads(result.stdout)
            for m in monitors:
                if m.get('focused'):
                    return m.get('name')
            if monitors:
                return monitors[0].get('name')
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError, KeyError):
        pass
    return None

def capture_screen():
    output = focused_monitor_output()
    cmd = ['grim'] + (['-o', output] if output else []) + ['-']
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError('Full-screen capture failed or timed out.') from exc
    if result.returncode:
        raise RuntimeError(result.stderr.decode('utf-8', errors='replace').strip() or 'Full-screen capture failed.')
    if not result.stdout:
        raise RuntimeError('Full-screen capture was empty.')
    return base64.b64encode(result.stdout).decode('ascii')

def grab_screen(geometry=None):
    output = focused_monitor_output() if not geometry else None
    cmd = ['grim'] + (['-g', geometry] if geometry else (['-o', output] if output else [])) + ['-']
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=15, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode or not result.stdout:
        return None
    return result.stdout

class Overlay:
    """Bottom-left layer-shell control with a cached answer; only the first click runs inference."""
    def __init__(self):
        self.busy = False
        self.cached_answer = ''
        self.answer_visible = False
        self.screen_hash = None
        self.misses = 0
        self.cursor = None
        self.last_toggle = 0.0
        self.checking_context = False
        self.win = Gtk.Window(type=Gtk.WindowType.TOPLEVEL)
        self.win.set_title(APP_NAME)
        self.win.set_app_paintable(True)
        screen = self.win.get_screen()
        visual = screen.get_rgba_visual()
        if visual is not None: self.win.set_visual(visual)
        provider = Gtk.CssProvider()
        provider.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_screen(screen, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        GtkLayerShell.init_for_window(self.win)
        GtkLayerShell.set_layer(self.win, GtkLayerShell.Layer.OVERLAY)
        GtkLayerShell.set_namespace(self.win, 'mcq-assistant')
        GtkLayerShell.set_anchor(self.win, GtkLayerShell.Edge.LEFT, True)
        GtkLayerShell.set_anchor(self.win, GtkLayerShell.Edge.BOTTOM, True)
        GtkLayerShell.set_margin(self.win, GtkLayerShell.Edge.LEFT, 0)
        GtkLayerShell.set_margin(self.win, GtkLayerShell.Edge.BOTTOM, 0)
        try: GtkLayerShell.set_keyboard_mode(self.win, GtkLayerShell.KeyboardMode.NONE)
        except AttributeError: GtkLayerShell.set_keyboard_interactivity(self.win, False)
        box = Gtk.Box()
        box.set_name('mcq-box')
        self.label = Gtk.Label(label='.')
        self.label.set_name('mcq-label')
        self.label.set_xalign(0.0)
        box.pack_start(self.label, True, True, 0)
        self.win.add(box)
        self.win.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
        self.win.connect('button-press-event', self.on_button)
        self.win.connect('destroy', Gtk.main_quit)

        display = Gdk.Display.get_default()
        mon = display.get_primary_monitor() if display else None
        if mon is None and display and display.get_n_monitors() > 0:
            mon = display.get_monitor(0)
        if mon:
            geom = mon.get_geometry()
            self.monitor_geom = (geom.width, geom.height)
        else:
            self.monitor_geom = (1920, 1080)

        # Warm models in background so they are resident in VRAM immediately
        threading.Thread(target=warm_models, daemon=True).start()

        self.win.show_all()
        GLib.timeout_add(150, self.cursor_watch)
        GLib.timeout_add(900, self.check_context)

    def on_quit(self, item):
        unload_models()
        Gtk.main_quit()

    def on_button(self, widget, event):
        if event.button == 1:
            if self.busy: return
            if self.cached_answer and not self.cached_answer.startswith('ERROR — '):
                now = time.monotonic()
                if now - self.last_toggle < 0.35: return
                self.last_toggle = now
                self.answer_visible = not self.answer_visible
                if self.answer_visible: self.cursor = self.cursor_position()
                self.update_ui()
            else:
                self.start_capture()
        elif event.button == 3:
            menu = Gtk.Menu()
            item = Gtk.MenuItem(label='Quit')
            item.connect('activate', self.on_quit)
            menu.append(item)
            menu.show_all()
            menu.popup_at_pointer(event)

    def update_ui(self):
        text = '/' if self.busy else (self.cached_answer if self.answer_visible else '.')
        self.label.set_label(text)
        if self.answer_visible and self.cached_answer:
            # Shift upwards from bottom edge so multi-line text is fully visible and comfortable to read
            GtkLayerShell.set_margin(self.win, GtkLayerShell.Edge.BOTTOM, 42)
            GtkLayerShell.set_margin(self.win, GtkLayerShell.Edge.LEFT, 18)
            self.label.set_line_wrap(True)
            self.label.set_line_wrap_mode(Pango.WrapMode.WORD)
            self.label.set_max_width_chars(75)
            self.label.set_size_request(-1, -1)
        else:
            # Reset flush to bottom-left corner for discrete dot
            GtkLayerShell.set_margin(self.win, GtkLayerShell.Edge.BOTTOM, 0)
            GtkLayerShell.set_margin(self.win, GtkLayerShell.Edge.LEFT, 0)
            self.label.set_line_wrap(False)
            self.label.set_size_request(-1, -1)

    def hide_answer(self):
        self.answer_visible = False
        self.update_ui()

    def start_capture(self):
        self.busy = True
        self.cached_answer = ''
        self.answer_visible = False
        self.update_ui()
        self.win.hide()
        GLib.timeout_add(75, self.capture_after_hide)

    def capture_after_hide(self):
        threading.Thread(target=self.worker, daemon=True).start()
        return False

    def on_capture_complete(self, sig):
        self.screen_hash = sig
        self.win.show_all()
        self.update_ui()

    def worker(self):
        try:
            image = capture_screen()
            sig = self.screen_signature(base64.b64decode(image))
            GLib.idle_add(self.on_capture_complete, sig)
            raw = ollama(TRANSCRIBE_PROMPT, TRANSCRIBE_SYSTEM, image, num_predict=1024)
            transcription = coerce(raw.get('transcription')).strip()
            if not transcription or raw.get('complete') is False:
                GLib.idle_add(self.show_result, {'status': 'uncertain', 'answer': None, 'reasoning': '', 'transcription': transcription, 'concerns': 'Could not read the question and every option.'})
                return
            GLib.idle_add(self.show_result, solve_mcq(transcription))
        except Exception as exc:
            GLib.idle_add(self.show_error, str(exc))

    def show_result(self, data):
        self.busy = False
        if data['status'] == 'verified':
            self.cached_answer = f"Answer: {data['answer']} — {data['reasoning']}"
        else:
            self.cached_answer = 'NOT VERIFIED — ' + (data['concerns'] or 'Question or options are unclear.')
        self.answer_visible = True
        self.cursor = self.cursor_position()
        self.update_ui()

    def show_error(self, message):
        self.busy = False
        self.cached_answer = 'ERROR — ' + message
        self.answer_visible = True
        self.win.show_all()
        self.update_ui()

    def grab_screen(self, geometry=None):
        return grab_screen(geometry)

    def screen_signature(self, data=None):
        """Signature of the screen with the overlay's corner masked out, so the
        watcher never needs to hide the overlay and ignores its size/state."""
        if Image is not None:
            if data is None:
                data = self.grab_screen()
            if not data: return None
            try:
                img = Image.open(io.BytesIO(data)).convert('L')
            except Exception:
                return None
            w, h = img.size
            img.paste(0, (0, int(h * 0.84), int(w * 0.65), h))
            return img.resize((256, 144)).tobytes()
        w, h = getattr(self, 'monitor_geom', (1920, 1080))
        top, right = int(h * 0.84), int(w * 0.65)
        parts = []
        for geometry in (f'0,0 {w}x{top}', f'{right},{top} {w - right}x{h - top}'):
            chunk = self.grab_screen(geometry)
            if chunk is None: return None
            parts.append(hashlib.sha256(chunk).hexdigest())
        return ''.join(parts)

    @staticmethod
    def signatures_differ(baseline, current):
        if not baseline or not current:
            return True
        if Image is None or len(baseline) != len(current):
            return baseline != current
        a, b = baseline[::5], current[::5]
        return sum(abs(x - y) for x, y in zip(a, b)) / max(1, len(a)) > 6

    @staticmethod
    def cursor_position():
        try:
            result = subprocess.run(['hyprctl', 'cursorpos', '-j'], capture_output=True, text=True, timeout=2, check=False)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if result.returncode == 0:
            try:
                data = json.loads(result.stdout)
                return (int(data['x']), int(data['y']))
            except (KeyError, TypeError, ValueError, json.JSONDecodeError):
                pass
        return None

    def cursor_watch(self):
        if self.answer_visible and self.cursor:
            current = self.cursor_position()
            if current and abs(current[0] - self.cursor[0]) + abs(current[1] - self.cursor[1]) > 18:
                self.hide_answer()
        return True

    def check_context(self):
        if not self.cached_answer or self.busy or self.screen_hash is None or self.checking_context:
            return True
        self.checking_context = True
        baseline = self.screen_hash
        threading.Thread(target=self._check_context_worker, args=(baseline,), daemon=True).start()
        return True

    def _check_context_worker(self, baseline):
        try:
            current = self.screen_signature()
            differ = False
            if current is not None:
                differ = self.signatures_differ(baseline, current)
            GLib.idle_add(self._on_context_checked, differ, current is not None)
        except Exception:
            GLib.idle_add(self._on_context_checked, False, False)

    def _on_context_checked(self, differ, valid):
        self.checking_context = False
        if not self.cached_answer or self.busy or self.screen_hash is None:
            return
        if valid and differ:
            self.misses += 1
            if self.misses >= 2:
                self.cached_answer = ''
                self.screen_hash = None
                self.hide_answer()
        elif valid:
            self.misses = 0

def main():
    Overlay()
    Gtk.main()
    return 0

if __name__ == '__main__': raise SystemExit(main())
