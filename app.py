"""Video -> MP3 (ffmpeg) -> transcript (openai-whisper), in a small Tk window."""

import importlib.util
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

APP_DIR = os.path.dirname(os.path.abspath(__file__))
FFMPEG = os.path.join(APP_DIR, "ffmpeg.exe")
if not os.path.isfile(FFMPEG):
    FFMPEG = shutil.which("ffmpeg") or "ffmpeg"

# Whisper runs as a child process; it needs a console python, not pythonw.
PYTHON = sys.executable
if os.path.basename(PYTHON).lower() == "pythonw.exe":
    PYTHON = os.path.join(os.path.dirname(PYTHON), "python.exe")

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

MODELS = ["tiny", "base", "small", "medium", "large-v3", "turbo"]
LANGUAGES = ["auto", "en", "es", "fr", "de", "it", "pt", "nl", "ru", "uk", "pl",
             "tr", "ar", "hi", "zh", "ja", "ko", "vi", "id"]
FORMATS = ["txt", "srt", "vtt", "tsv", "json", "all"]
VIDEO_TYPES = [("Video files", "*.mp4 *.mkv *.mov *.avi *.webm *.wmv *.flv *.m4v"),
               ("All files", "*.*")]
AUDIO_TYPES = [("Audio files", "*.mp3 *.wav *.m4a *.flac *.ogg *.aac"), ("All files", "*.*")]

PROGRESS_KEY = re.compile(r"^\w+=")              # ffmpeg -progress lines, e.g. out_time_us=123
SEGMENT_END = re.compile(r"-->\s*([\d:.]+)\]")   # whisper verbose lines, e.g. [00:01.000 --> 00:04.500]


def parse_time(text):
    """'1:02:03.5', '02:03' or '123.5' -> seconds."""
    parts = text.strip().split(":")
    if len(parts) > 3:
        raise ValueError(text)
    seconds = 0.0
    for part in parts:
        seconds = seconds * 60 + float(part)
    return seconds


def format_time(seconds):
    """Seconds -> 'HH:MM:SS' (with fractional part only when needed)."""
    h, rem = divmod(round(seconds, 3), 3600)
    m, s = divmod(rem, 60)
    return f"{int(h):02d}:{int(m):02d}:{s:06.3f}".rstrip("0").rstrip(".")


def probe_duration(path):
    """Return (duration_seconds, has_audio) using ffmpeg's input summary."""
    result = subprocess.run([FFMPEG, "-hide_banner", "-nostdin", "-i", path],
                            stdin=subprocess.DEVNULL, capture_output=True,
                            creationflags=NO_WINDOW)
    match = re.search(rb"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", result.stderr)
    if not match:
        raise RuntimeError("ffmpeg could not read the file's duration.")
    h, m, s = match.groups()
    has_audio = re.search(rb"Stream #.*Audio:", result.stderr) is not None
    return int(h) * 3600 + int(m) * 60 + float(s), has_audio


def read_output(proc, on_line, on_status=None):
    """Stream proc.stdout: '\\n' lines go to on_line, '\\r' updates (progress bars) to on_status."""
    buf = b""
    while True:
        chunk = proc.stdout.read1(4096)
        if not chunk:
            break
        buf += chunk
        while True:
            match = re.search(rb"\r\n|\r|\n", buf)
            # A trailing '\r' may be the first half of '\r\n'; wait for more data.
            if not match or (match.group() == b"\r" and match.end() == len(buf)):
                break
            text = buf[:match.start()].decode("utf-8", "replace")
            buf = buf[match.end():]
            if match.group() == b"\r":
                if on_status and text.strip():
                    on_status(text.strip())
            elif text.strip():
                on_line(text)
    if buf.strip():
        on_line(buf.decode("utf-8", "replace").strip())


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Video to MP3 + Transcribe")
        self.minsize(760, 600)

        self.events = queue.Queue()   # worker threads -> UI thread
        self.proc = None
        self.cancelled = False
        self.duration = None
        self.last_output = None

        self.video = tk.StringVar()
        self.start = tk.StringVar(value="00:00:00")
        self.end = tk.StringVar()
        self.length_text = tk.StringVar(value="")
        self.mp3_out = tk.StringVar()
        self.audio = tk.StringVar()
        self.model = tk.StringVar(value="turbo")
        self.language = tk.StringVar(value="auto")
        self.out_format = tk.StringVar(value="txt")
        self.status = tk.StringVar(value="Choose a video to start.")

        self._build()
        self.after(100, self._poll)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ---------- layout ----------

    def _build(self):
        pad = dict(padx=6, pady=4)

        ttk.Label(self, textvariable=self.status, anchor="w", relief="sunken",
                  padding=(6, 2)).pack(side="bottom", fill="x")

        conv = ttk.LabelFrame(self, text=" 1. Convert video to MP3 ", padding=6)
        conv.pack(fill="x", padx=10, pady=(10, 5))
        conv.columnconfigure(1, weight=1)

        ttk.Label(conv, text="Video:").grid(row=0, column=0, sticky="w", **pad)
        ttk.Entry(conv, textvariable=self.video, state="readonly").grid(row=0, column=1, sticky="ew", **pad)
        self.video_btn = ttk.Button(conv, text="Browse…", command=self.pick_video)
        self.video_btn.grid(row=0, column=2, **pad)

        ttk.Label(conv, text="Range:").grid(row=1, column=0, sticky="w", **pad)
        times = ttk.Frame(conv)
        times.grid(row=1, column=1, columnspan=2, sticky="w", **pad)
        ttk.Label(times, text="Start").pack(side="left", padx=(0, 4))
        ttk.Entry(times, textvariable=self.start, width=13).pack(side="left")
        ttk.Label(times, text="End").pack(side="left", padx=(14, 4))
        ttk.Entry(times, textvariable=self.end, width=13).pack(side="left")
        ttk.Button(times, text="Reset", command=self.reset_range).pack(side="left", padx=14)
        ttk.Label(times, textvariable=self.length_text, foreground="gray").pack(side="left")

        ttk.Label(conv, text="Save as:").grid(row=2, column=0, sticky="w", **pad)
        ttk.Entry(conv, textvariable=self.mp3_out).grid(row=2, column=1, sticky="ew", **pad)
        ttk.Button(conv, text="Browse…", command=self.pick_mp3_out).grid(row=2, column=2, **pad)

        self.convert_btn = ttk.Button(conv, text="Convert to MP3", command=self.convert)
        self.convert_btn.grid(row=3, column=1, sticky="w", **pad)

        tr = ttk.LabelFrame(self, text=" 2. Transcribe audio (Whisper) ", padding=6)
        tr.pack(fill="x", padx=10, pady=5)
        tr.columnconfigure(1, weight=1)

        ttk.Label(tr, text="Audio:").grid(row=0, column=0, sticky="w", **pad)
        ttk.Entry(tr, textvariable=self.audio).grid(row=0, column=1, sticky="ew", **pad)
        ttk.Button(tr, text="Browse…", command=self.pick_audio).grid(row=0, column=2, **pad)

        ttk.Label(tr, text="Options:").grid(row=1, column=0, sticky="w", **pad)
        opts = ttk.Frame(tr)
        opts.grid(row=1, column=1, columnspan=2, sticky="w", **pad)
        for label, var, values, width, state in (
                ("Model", self.model, MODELS, 10, "readonly"),
                ("Language", self.language, LANGUAGES, 8, "normal"),
                ("Output", self.out_format, FORMATS, 6, "readonly")):
            ttk.Label(opts, text=label).pack(side="left", padx=(0, 4))
            ttk.Combobox(opts, textvariable=var, values=values, width=width,
                         state=state).pack(side="left", padx=(0, 14))

        actions = ttk.Frame(tr)
        actions.grid(row=2, column=1, columnspan=2, sticky="w", **pad)
        self.transcribe_btn = ttk.Button(actions, text="Transcribe", command=self.transcribe)
        self.transcribe_btn.pack(side="left")
        self.open_btn = ttk.Button(actions, text="Open output folder", command=self.open_output,
                                   state="disabled")
        self.open_btn.pack(side="left", padx=8)

        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=10, pady=5)
        self.progress = ttk.Progressbar(bar, maximum=100)
        self.progress.pack(side="left", fill="x", expand=True)
        self.cancel_btn = ttk.Button(bar, text="Cancel", command=self.cancel, state="disabled")
        self.cancel_btn.pack(side="left", padx=(8, 0))

        self.output = ScrolledText(self, height=14, wrap="word", state="disabled",
                                   font=("Consolas", 10))
        self.output.pack(fill="both", expand=True, padx=10, pady=(0, 8))

    # ---------- UI helpers ----------

    def ui(self, fn, *args):
        """Schedule fn(*args) on the UI thread (safe to call from workers)."""
        self.events.put((fn, args))

    def _poll(self):
        try:
            while True:
                fn, args = self.events.get_nowait()
                fn(*args)
        except queue.Empty:
            pass
        self.after(100, self._poll)

    def log(self, text):
        self.output.configure(state="normal")
        self.output.insert("end", text + "\n")
        self.output.see("end")
        self.output.configure(state="disabled")

    def _set_progress(self, percent):
        """percent=None shows a moving 'busy' bar when the total is unknown."""
        if percent is None:
            self.progress.configure(mode="indeterminate")
            self.progress.start(15)
            return
        if str(self.progress["mode"]) == "indeterminate":
            self.progress.stop()
            self.progress.configure(mode="determinate")
        self.progress["value"] = max(0, min(percent, 100))

    def _set_busy(self, busy):
        state = "disabled" if busy else "normal"
        for btn in (self.convert_btn, self.transcribe_btn, self.video_btn):
            btn.configure(state=state)
        self.cancel_btn.configure(state="normal" if busy else "disabled")
        if not busy and str(self.progress["mode"]) == "indeterminate":
            self._set_progress(0)

    def _finish(self, message):
        self._set_busy(False)
        self.status.set(message)
        self.log(message)

    def _fail(self, message):
        self._finish(message.splitlines()[0])
        messagebox.showerror("Error", message)

    def _run(self, cmd, on_line, on_status=None, env=None):
        """Run cmd with stdout+stderr streamed to on_line; returns the exit code."""
        self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, env=env, creationflags=NO_WINDOW)
        read_output(self.proc, on_line, on_status)
        return self.proc.wait()

    # ---------- step 1: video -> mp3 ----------

    def pick_video(self):
        path = filedialog.askopenfilename(title="Choose a video", filetypes=VIDEO_TYPES)
        if not path:
            return
        path = os.path.normpath(path)
        self.video.set(path)
        self.mp3_out.set(os.path.splitext(path)[0] + ".mp3")
        self.duration = None
        self.start.set("00:00:00")
        self.end.set("")
        self.length_text.set("reading length…")
        self.status.set("Reading video length…")
        threading.Thread(target=self._probe_video, args=(path,), daemon=True).start()

    def _probe_video(self, path):
        try:
            duration, has_audio = probe_duration(path)
        except Exception as e:
            self.ui(self.length_text.set, "")
            self.ui(self._fail, f"Could not read the video length.\n\n{e}\n\n"
                                "You can still type the end time yourself.")
            return
        self.ui(self._got_duration, path, duration, has_audio)

    def _got_duration(self, path, duration, has_audio):
        if path != self.video.get():   # a different video was picked meanwhile
            return
        self.duration = duration
        self.end.set(format_time(duration))
        self.length_text.set(f"Video length: {format_time(duration)}")
        self.status.set("Ready. Edit the start/end time if you only need part of the video."
                        if has_audio else "Warning: this video has no audio track.")

    def reset_range(self):
        self.start.set("00:00:00")
        self.end.set(format_time(self.duration) if self.duration else "")

    def pick_mp3_out(self):
        current = self.mp3_out.get()
        path = filedialog.asksaveasfilename(
            title="Save MP3 as", defaultextension=".mp3", filetypes=[("MP3", "*.mp3")],
            initialdir=os.path.dirname(current) or None, initialfile=os.path.basename(current))
        if path:
            self.mp3_out.set(os.path.normpath(path))

    def convert(self):
        video, out = self.video.get(), self.mp3_out.get().strip()
        if not video:
            messagebox.showerror("Error", "Choose a video first.")
            return
        try:
            start, end = parse_time(self.start.get()), parse_time(self.end.get())
        except ValueError:
            messagebox.showerror("Error", "Start and end must look like HH:MM:SS, MM:SS or "
                                          "seconds, e.g. 00:05:30 or 330.")
            return
        if self.duration:
            if start >= self.duration:
                messagebox.showerror("Error", "Start time is past the end of the video "
                                              f"({format_time(self.duration)}).")
                return
            end = min(end, self.duration)
        if start < 0 or end <= start:
            messagebox.showerror("Error", "End time must be after start time.")
            return
        if not out:
            messagebox.showerror("Error", "Choose where to save the MP3.")
            return
        if os.path.abspath(out) == os.path.abspath(video):
            messagebox.showerror("Error", "The MP3 path must differ from the video path.")
            return
        if os.path.exists(out) and not messagebox.askyesno(
                "Replace file?", f"{out}\n\nalready exists. Replace it?"):
            return

        self.cancelled = False
        self._set_busy(True)
        self._set_progress(0)
        self.log(f"Converting {format_time(start)} – {format_time(end)} of {video}")
        self.status.set("Converting to MP3…")
        threading.Thread(target=self._run_convert, args=(video, out, start, end), daemon=True).start()

    def _run_convert(self, video, out, start, end):
        length = end - start
        cmd = [FFMPEG, "-hide_banner", "-nostdin", "-y",
               "-ss", f"{start:.3f}", "-i", video, "-t", f"{length:.3f}",
               "-vn", "-c:a", "libmp3lame", "-q:a", "2",
               "-progress", "pipe:1", "-nostats", out]
        errors = []

        def on_line(line):
            key, _, value = line.partition("=")
            if key in ("out_time_us", "out_time_ms"):
                if value.strip().isdigit():
                    self.ui(self._set_progress, int(value) / 1e6 / length * 100)
            elif not PROGRESS_KEY.match(line):
                errors.append(line)

        try:
            code = self._run(cmd, on_line)
        except OSError as e:
            self.ui(self._fail, f"Could not start ffmpeg ({FFMPEG}).\n\n{e}")
            return
        if self.cancelled:
            try:
                os.remove(out)
            except OSError:
                pass
            self.ui(self._finish, "Conversion cancelled.")
        elif code != 0 or not os.path.isfile(out):
            self.ui(self._fail, "ffmpeg failed.\n\n" + "\n".join(errors[-8:]))
        else:
            self.ui(self._converted, out)

    def _converted(self, out):
        self.audio.set(out)
        self.last_output = out
        self.open_btn.configure(state="normal")
        self._set_progress(100)
        self._finish(f"Saved MP3: {out}")

    # ---------- step 2: transcribe ----------

    def pick_audio(self):
        path = filedialog.askopenfilename(title="Choose audio", filetypes=AUDIO_TYPES)
        if path:
            self.audio.set(os.path.normpath(path))

    def transcribe(self):
        audio = self.audio.get().strip()
        if not os.path.isfile(audio):
            messagebox.showerror("Error", "Choose an audio file first (or convert a video).")
            return
        if importlib.util.find_spec("whisper") is None:
            messagebox.showerror(
                "Whisper not installed",
                f"openai-whisper is not installed for this Python:\n{PYTHON}\n\n"
                f"Install it with:\n\"{PYTHON}\" -m pip install -U openai-whisper")
            return
        language = self.language.get().strip() or "auto"

        self.cancelled = False
        self._set_busy(True)
        self.log(f"\nTranscribing {audio} (model: {self.model.get()}, language: {language})")
        self.status.set("Loading Whisper model… (the first run downloads it)")
        threading.Thread(target=self._run_transcribe, daemon=True,
                         args=(audio, self.model.get(), language, self.out_format.get())).start()

    def _run_transcribe(self, audio, model, language, fmt):
        try:
            total, _ = probe_duration(audio)
        except Exception:
            total = None
        self.ui(self._set_progress, 0 if total else None)

        out_dir = os.path.dirname(os.path.abspath(audio))
        cmd = [PYTHON, "-u", "-m", "whisper", audio, "--model", model,
               "--output_dir", out_dir, "--output_format", fmt, "--verbose", "True"]
        if language.lower() != "auto":
            cmd += ["--language", language]
        # Whisper calls "ffmpeg" itself to decode audio, so put ours on PATH.
        env = dict(os.environ, PATH=APP_DIR + os.pathsep + os.environ.get("PATH", ""),
                   PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1", PYTHONWARNINGS="ignore")

        def on_line(line):
            self.ui(self.log, line)
            match = SEGMENT_END.search(line)
            if match and total:
                try:
                    self.ui(self._set_progress, parse_time(match.group(1)) / total * 100)
                except ValueError:
                    pass
            elif line.startswith("Detected language"):
                self.ui(self.status.set, line)

        try:
            code = self._run(cmd, on_line, lambda text: self.ui(self.status.set, text), env)
        except OSError as e:
            self.ui(self._fail, f"Could not start Whisper.\n\n{e}")
            return
        if self.cancelled:
            self.ui(self._finish, "Transcription cancelled.")
        elif code != 0:
            self.ui(self._fail, "Whisper failed. See the log in the window for details.")
        else:
            stem = os.path.splitext(os.path.basename(audio))[0]
            ext = "txt" if fmt == "all" else fmt
            self.ui(self._transcribed, os.path.join(out_dir, f"{stem}.{ext}"))

    def _transcribed(self, path):
        self.last_output = path
        self.open_btn.configure(state="normal")
        self._set_progress(100)
        self._finish(f"Saved transcript: {path}")

    # ---------- misc ----------

    def open_output(self):
        if self.last_output and os.path.exists(self.last_output):
            subprocess.Popen(["explorer", "/select,", self.last_output])
        elif self.last_output:
            os.startfile(os.path.dirname(self.last_output))

    def cancel(self):
        if self.proc and self.proc.poll() is None:
            self.cancelled = True
            self.proc.kill()

    def _on_close(self):
        if self.proc and self.proc.poll() is None:
            if not messagebox.askyesno("Quit", "A job is still running. Stop it and quit?"):
                return
            self.cancel()
        self.destroy()


if __name__ == "__main__":
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)   # crisp text on high-DPI screens
    except Exception:
        pass
    App().mainloop()
