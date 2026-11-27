"""Voice input for AIOS using Vosk (fully offline speech recognition).

Design notes (read before changing the grammar behavior):

Krypton/AIOS commands are NOT a closed set — intents like OPEN_APP or
SEARCH_WEB carry free-text slots (an app name, a search query) that can be
almost anything. Vosk's grammar-constrained recognizer only returns words
from a fixed phrase list (or "[unk]"), so constraining everything to a
grammar would break exactly those free-text commands.

So this module defaults to open-vocabulary dictation (the normal Vosk
model, no grammar) so any command works, and only offers a constrained
grammar as an opt-in fast path for the genuinely closed-set commands
(work modes, exit words, yes/no confirmations) where a fixed phrase list
is actually correct and gives a real accuracy/speed win.
"""

import json
import os
import queue
import sys
import time

try:
    import sounddevice as sd
except Exception:
    sd = None

try:
    import vosk
except Exception:
    vosk = None


DEFAULT_MODEL_ENV = "VOSK_MODEL_PATH"
DEFAULT_MODEL_DIRS = [
    os.path.join(os.path.dirname(__file__), "vosk_model"),
    os.path.expanduser("~/.aios/vosk_model"),
]
SAMPLE_RATE = 16000
BLOCK_SIZE = 8000  # ~0.5s of audio per callback at 16kHz

# Closed-set phrases worth an optional grammar fast-path. Free-text slot
# commands (open app X, search Y, find file Z) are deliberately excluded --
# see module docstring.
FAST_PATH_PHRASES = [
    "study mode", "coding mode", "relax mode", "work mode",
    "stop listening", "cancel", "never mind",
    "yes", "no", "confirm", "exit", "quit",
]


class VoiceUnavailable(RuntimeError):
    pass


def _require_deps():
    missing = []
    if sd is None:
        missing.append("sounddevice")
    if vosk is None:
        missing.append("vosk")
    if missing:
        raise VoiceUnavailable(
            "Voice mode needs: pip install " + " ".join(missing)
        )


def _find_model_path():
    env_path = os.environ.get(DEFAULT_MODEL_ENV)
    if env_path and os.path.isdir(env_path):
        return env_path
    for candidate in DEFAULT_MODEL_DIRS:
        if os.path.isdir(candidate):
            return candidate
    return None


_model = None


def _load_model():
    global _model
    if _model is not None:
        return _model
    _require_deps()
    model_path = _find_model_path()
    if not model_path:
        raise VoiceUnavailable(
            "No Vosk model found. Download one (e.g. vosk-model-small-en-us-0.15) "
            "from https://alphacephei.com/vosk/models, unzip it, and either set "
            f"{DEFAULT_MODEL_ENV}=/path/to/model or place it at "
            f"{DEFAULT_MODEL_DIRS[0]}"
        )
    vosk.SetLogLevel(-1)  # silence Kaldi's own logging
    _model = vosk.Model(model_path)
    return _model


def _make_recognizer(use_grammar=False):
    model = _load_model()
    if use_grammar:
        # Fast path for the closed-set commands only -- see module docstring.
        return vosk.KaldiRecognizer(model, SAMPLE_RATE, json.dumps(FAST_PATH_PHRASES))
    return vosk.KaldiRecognizer(model, SAMPLE_RATE)


def listen_once(timeout=8.0, silence_duration=1.2, use_grammar=False, on_partial=None):
    """Capture one utterance from the mic and return the transcribed text.

    Stops on: `silence_duration` seconds with no new partial words, or
    `timeout` seconds total, whichever comes first. Returns "" if nothing
    usable was heard.

    `on_partial` (optional) is called with each live partial-result string,
    useful for printing "Heard so far: ..." while the user is still talking.
    """
    recognizer = _make_recognizer(use_grammar=use_grammar)
    audio_q = queue.Queue()

    def _callback(indata, frames, time_info, status):
        audio_q.put(bytes(indata))

    last_nonempty_partial_at = time.time()
    start = time.time()
    last_partial_text = ""

    with sd.RawInputStream(
        samplerate=SAMPLE_RATE, blocksize=BLOCK_SIZE, dtype="int16",
        channels=1, callback=_callback,
    ):
        while True:
            now = time.time()
            if now - start > timeout:
                break
            try:
                data = audio_q.get(timeout=0.2)
            except queue.Empty:
                if last_partial_text and (now - last_nonempty_partial_at) > silence_duration:
                    break
                continue

            if recognizer.AcceptWaveform(data):
                # A finalized chunk arrived mid-utterance; keep listening
                # briefly in case the user continues, but treat it as our
                # best result so far.
                result = json.loads(recognizer.Result())
                text = result.get("text", "").strip()
                if text:
                    last_partial_text = text
                    last_nonempty_partial_at = now
                    if on_partial:
                        on_partial(text)
            else:
                partial = json.loads(recognizer.PartialResult()).get("partial", "").strip()
                if partial:
                    if partial != last_partial_text:
                        last_nonempty_partial_at = now
                        last_partial_text = partial
                        if on_partial:
                            on_partial(partial)

    final = json.loads(recognizer.FinalResult()).get("text", "").strip()
    return final or last_partial_text


def listen_loop(handle_text, stop_phrases=("stop listening", "exit voice mode")):
    """Continuously listen and call `handle_text(text)` for each utterance.

    Stops when the user says one of `stop_phrases`, or on KeyboardInterrupt.
    `handle_text` should return None/anything; return value is ignored.
    """
    print("Voice mode on. Speak a command, or say 'stop listening' to exit.")
    try:
        while True:
            heard = listen_once(on_partial=lambda t: print(f"\r  ...{t}", end="", flush=True))
            print()
            if not heard:
                print("  (didn't catch that)")
                continue
            if heard.lower().strip(".") in stop_phrases:
                print("Voice mode off.")
                return
            print(f"Heard: {heard}")
            handle_text(heard)
    except KeyboardInterrupt:
        print("\nVoice mode off.")


if __name__ == "__main__":
    # Quick standalone smoke test: `python voice_input.py`
    try:
        text = listen_once()
        print(f"Transcribed: {text!r}")
    except VoiceUnavailable as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
