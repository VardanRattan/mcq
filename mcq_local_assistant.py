#!/usr/bin/env python3
"""Minimal full-screen MCQ overlay using a local Ollama vision model."""
import base64, hashlib, io, json, os, re, subprocess, sys, tempfile, threading, time, urllib.error, urllib.request
from pathlib import Path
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
TRANSCRIBE_SYSTEM = '''You transcribe multiple-choice questions from screenshots. Return ONLY JSON with exactly these keys, in this order: transcription (the question and ALL its visible options, transcribed exactly and completely, nothing else), complete (true only if the question and every option are fully readable). Do not answer the question. Do not invent missing text.'''
TRANSCRIBE_PROMPT = 'Read this full-screen image. Locate the multiple-choice question (the one nearest the center if several are visible). Transcribe the question and every visible option exactly. Ignore sidebars, navigation, chat history, and the overlay control.'
SOLVER_SYSTEM = '''You solve multiple-choice questions. Reason briefly about each option before deciding. Return ONLY JSON with exactly these keys, in this order: reasoning (one or two concise sentences comparing the options), answer (the exact option label and text, or null), status (verified or uncertain), concerns (empty string or a concise limitation). Use uncertain and answer null if the question is ambiguous or you genuinely cannot establish the answer. You may use general knowledge. Never claim external sources were checked.'''
SOLVE_PROMPT = 'Solve this multiple-choice question. Consider each option before deciding.\n\n'
VERIFY_SYSTEM = '''You double-check multiple-choice questions. Work out the correct option entirely on your own, step by step, ignoring any answers you may have seen elsewhere. Return ONLY JSON with exactly these keys, in this order: reasoning (one or two concise sentences comparing the options), answer (the exact option label and text, or null), status (verified whenever you can establish an answer, otherwise uncertain), concerns (empty string or a concise limitation). Evaluate "All of the above" and "None of the above" options literally like any other option. You may use general knowledge. Never claim external sources were checked.'''
VERIFY_PROMPT = 'Double-check this multiple-choice question. Work out the correct option yourself.\n\n'
FREE_SOLVE_SYSTEM = '''You solve multiple-choice questions. Think step by step: evaluate every option briefly and explicitly, then decide. End your response with a final line exactly of the form: Final answer: X'''
CSS = b'''
#mcq-box { background-color: rgba(18, 28, 45, 0.93); border-radius: 9px; padding: 8px 14px; }
#mcq-label { color: white; font-size: 13px; font-weight: 500; }
'''

def parse_json(text):
    text = text.strip()
    if text.startswith('```'):
        text = text.split('\n', 1)[1] if '\n' in text else text
        text = text.rsplit('```', 1)[0].strip()
    try: data = json.loads(text)
    except json.JSONDecodeError as exc: raise RuntimeError('Model returned malformed JSON.') from exc
    if not isinstance(data, dict): raise RuntimeError('Model returned an invalid response schema.')
    return data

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

def answer_label(answer):
    match = re.match(r'^\s*\(?([A-Za-z])', answer or '')
    return match.group(1).upper() if match else None

def strip_label(text):
    text = re.sub(r'^\s*\(?[A-Za-z]\)?[\).:\-]?\s*', '', text)
    return re.sub(r'\s+', ' ', text).strip().lower().rstrip('.')

def option_line(transcription, label):
    for line in transcription.splitlines():
        if answer_label(line) == label and line.strip():
            return line.strip()
    return None

def resolve_label(answer, transcription):
    """Map a model's answer to an option label, by letter or by matching option text."""
    if not isinstance(answer, str) or not answer.strip(): return None
    lines = [line for line in transcription.splitlines() if answer_label(line)]
    lab = answer_label(answer)
    if lab:
        for line in lines:
            if answer_label(line) == lab:
                rest, opt = strip_label(answer), strip_label(line)
                return lab if (not rest or not opt or rest in opt or opt in rest) else None
        return None
    a = strip_label(answer)
    if a:
        for line in lines:
            opt = strip_label(line)
            if opt and (a in opt or opt in a):
                return answer_label(line)
    return None

def ollama(prompt, system, image_b64=None, model=None, raw=False, temperature=0, num_predict=None):
    options = {'temperature': temperature, 'num_ctx': 4096}
    if num_predict: options['num_predict'] = num_predict
    payload = {'model': model or (MODEL if image_b64 else TEXT_MODEL), 'system': system, 'prompt': prompt, 'stream': False, 'options': options}
    if not raw: payload['format'] = 'json'
    if image_b64: payload['images'] = [image_b64]
    request = urllib.request.Request(f'{OLLAMA_URL}/api/generate', data=json.dumps(payload).encode(), headers={'Content-Type':'application/json'})
    try:
        with urllib.request.urlopen(request, timeout=300) as response: body = json.loads(response.read())
    except urllib.error.URLError as exc: raise RuntimeError(f'Cannot reach local Ollama at {OLLAMA_URL}.') from exc
    if body.get('error'): raise RuntimeError(str(body['error']))
    text = body.get('response', '')
    return text if raw else parse_json(text)

def free_vote(transcription, model):
    text = ollama(transcription, FREE_SOLVE_SYSTEM, model=model, raw=True, temperature=0.6, num_predict=640)
    match = re.findall(r'Final answer:\s*\(?([A-Za-z])', text)
    return match[-1].upper() if match else None

def solve_mcq(transcription):
    """Three-pass arbiter first; free-form vote tiebreak when passes disagree."""
    solver = normalized(ollama(SOLVE_PROMPT + transcription, SOLVER_SYSTEM), transcription)
    checker = normalized(ollama(VERIFY_PROMPT + transcription, VERIFY_SYSTEM), transcription)
    lab1 = resolve_label(solver['answer'], transcription) if solver['status'] == 'verified' else None
    lab2 = resolve_label(checker['answer'], transcription) if checker['status'] == 'verified' else None
    if lab1 and lab1 == lab2:
        return {'status': 'verified', 'answer': option_line(transcription, lab1) or solver['answer'], 'reasoning': solver['reasoning'], 'transcription': transcription, 'concerns': ''}
    arbiter = normalized(ollama(VERIFY_PROMPT + transcription, VERIFY_SYSTEM, model=MODEL), transcription)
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

def capture_screen():
    with tempfile.NamedTemporaryFile(suffix='.png', delete=False) as output: path = Path(output.name)
    try:
        result = subprocess.run(['grim', str(path)], capture_output=True, text=True, timeout=15, check=False)
        if result.returncode: raise RuntimeError(result.stderr.strip() or 'Full-screen capture failed.')
        data = path.read_bytes()
        if not data: raise RuntimeError('Full-screen capture was empty.')
        return base64.b64encode(data).decode('ascii')
    finally: path.unlink(missing_ok=True)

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
        self.win.show_all()
        GLib.timeout_add(150, self.cursor_watch)
        GLib.timeout_add(900, self.check_context)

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
            item.connect('activate', Gtk.main_quit)
            menu.append(item)
            menu.show_all()
            menu.popup_at_pointer(event)

    def update_ui(self):
        text = '/' if self.busy else (self.cached_answer if self.answer_visible else '.')
        self.label.set_label(text)
        if len(text) <= 60:
            self.label.set_line_wrap(False)
            self.label.set_size_request(-1, -1)
        else:
            self.label.set_line_wrap(True)
            self.label.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
            self.label.set_size_request(min(1000, len(text) * 7), -1)

    def hide_answer(self):
        self.answer_visible = False
        self.update_ui()

    def start_capture(self):
        self.busy = True
        self.cached_answer = ''
        self.answer_visible = False
        self.update_ui()
        self.win.hide()
        GLib.timeout_add(180, self.capture_after_hide)

    def capture_after_hide(self):
        try:
            image = capture_screen()
            self.screen_hash = self.screen_signature(base64.b64decode(image))
        except Exception as exc:
            self.show_error(str(exc))
            return False
        self.win.show_all()
        threading.Thread(target=self.worker, args=(image,), daemon=True).start()
        return False

    def worker(self, image):
        try:
            raw = ollama(TRANSCRIBE_PROMPT, TRANSCRIBE_SYSTEM, image)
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
        with tempfile.NamedTemporaryFile(suffix='.png', delete=False) as output:
            path = Path(output.name)
        try:
            cmd = ['grim'] + (['-g', geometry] if geometry else []) + [str(path)]
            try:
                result = subprocess.run(cmd, capture_output=True, timeout=15, check=False)
            except (OSError, subprocess.TimeoutExpired):
                return None
            if result.returncode: return None
            return path.read_bytes() or None
        finally:
            path.unlink(missing_ok=True)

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
            img.paste(0, (0, int(h * 0.92), int(w * 0.55), h))
            return img.resize((256, 144)).tobytes()
        monitor = Gdk.Display.get_default().get_primary_monitor().get_geometry()
        w, h = monitor.width, monitor.height
        top, right = int(h * 0.92), int(w * 0.55)
        parts = []
        for geometry in (f'0,0 {w}x{top}', f'{right},{top} {w - right}x{h - top}'):
            chunk = self.grab_screen(geometry)
            if chunk is None: return None
            parts.append(hashlib.sha256(chunk).hexdigest())
        return ''.join(parts)

    @staticmethod
    def signatures_differ(baseline, current):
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
        if not self.cached_answer or self.busy or self.screen_hash is None:
            return True
        current = self.screen_signature()
        if current is None:
            return True
        if self.signatures_differ(self.screen_hash, current):
            self.misses += 1
            if Image is not None or self.misses >= 2:
                self.cached_answer = ''
                self.screen_hash = None
                self.hide_answer()
        else:
            self.misses = 0
        return True

def main():
    Overlay()
    Gtk.main()
    return 0

if __name__ == '__main__': raise SystemExit(main())
