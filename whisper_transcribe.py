"""Transcribe one audio file with OpenAI Whisper and print JSON to stdout.

Run as a subprocess by krypton_server/routes/control.py's /api/voice/transcribe,
under whichever Python actually has `whisper` installed (the server's own
.venv may not) -- see KRYPTON_WHISPER_PYTHON there.

    python whisper_transcribe.py <audio-file> [model]
"""

import json
import math
import sys


def main():
    path = sys.argv[1]
    model_name = sys.argv[2] if len(sys.argv) > 2 else "base"
    import whisper
    model = whisper.load_model(model_name)
    result = model.transcribe(path, fp16=False, language="en")
    segs = result.get("segments") or []
    # avg_logprob per segment -> a 0..1 confidence, weighted by segment length.
    if segs:
        total = sum(max(s["end"] - s["start"], 0.01) for s in segs)
        conf = sum(math.exp(s.get("avg_logprob", -1.0)) * max(s["end"] - s["start"], 0.01)
                   for s in segs) / total
    else:
        conf = 0.0
    print(json.dumps({"transcript": result.get("text", "").strip(),
                      "confidence": round(min(max(conf, 0.0), 1.0), 3),
                      "model": model_name}))


if __name__ == "__main__":
    main()
