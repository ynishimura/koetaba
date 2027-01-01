"""Compare decisions with stock Pipecat on varied speech, lines and noise.

Synthesizes the clips once into .audio/voices, which stays out of Git.
"""

import asyncio
import functools
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
from compatibility import stream

RATE = 16000
PARTS = 6
SPEAKING = 3  # VADState.SPEAKING
CLIPS = Path(__file__).parent / ".audio" / "voices"
# A sentence, then a short answer. Kana, because espeak-ng cannot read kanji.
# Delete .audio/voices after changing the texts or speakers.
TEXTS = {
    "ja": ("おでんわありがとうございます。ごよやくのへんこうですね。", "はい"),
    "en": ("Thank you for calling. Would you like to change your booking?", "Yeah"),
}
SPEAKERS = {
    "say": ("Kyoko", "Samantha", "Daniel", "Karen", "Rishi", "Eddy", "Grandma"),
    "espeak-ng": ("ja", "ja+f3", "ja+m7", "en-us", "en-gb", "en-us+f4", "en-us+croak"),
}
# Largest difference from stock Pipecat. The native backend rounds differently.
LIMITS = {"onnxruntime": 1e-5, "native": 1e-4}
# Pipecat's defaults, then settings that also react to noise and quiet speech.
SETTINGS = ({}, {"confidence": 0.5, "min_volume": 0.0, "stop_secs": 0.8})


def speakers():
    """Yield (name, language, command prefix) for the installed synthesizer."""
    if sys.platform != "darwin":
        for voice in SPEAKERS["espeak-ng"]:
            yield voice, voice[:2], ["espeak-ng", "-v", voice, "-w"]
        return
    installed = subprocess.check_output(["say", "-v", "?"], text=True)
    for voice, language in re.findall(
        r"^(.+?)\s+(ja|en)_[A-Z]{2}\s+#", installed, re.MULTILINE
    ):
        name = voice.split(" (")[0]
        if name in SPEAKERS["say"]:
            yield f"{language}-{name}", language, ["say", "-v", voice, "-o"]


def convert(source, target):
    command = [
        "ffmpeg",
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        *source,
        "-ac",
        1,
        *target,
    ]
    subprocess.run([str(arg) for arg in command], check=True)


def prepare():
    if CLIPS.is_dir():
        return
    synthesizer = "say" if sys.platform == "darwin" else "espeak-ng"
    if not (shutil.which(synthesizer) and shutil.which("ffmpeg")):
        raise SystemExit(f"Install {synthesizer} and ffmpeg to synthesize the voices")
    partial = CLIPS.with_suffix(".partial")
    shutil.rmtree(partial, ignore_errors=True)
    partial.mkdir(parents=True)
    for name, language, synthesize in speakers():
        for kind, text in zip(("sentence", "answer"), TEXTS[language], strict=True):
            source = partial / ("clip.aiff" if sys.platform == "darwin" else "clip.wav")
            subprocess.run([*synthesize, source, text], check=True)
            clip = partial / f"{name}.{kind}"
            convert(["-i", source], ["-ar", RATE, "-f", "s16le", f"{clip}.wide"])
            # What a server receives after decoding a G.711 call.
            coded = partial / "coded"
            convert(["-i", source], ["-ar", 8000, "-f", "mulaw", coded])
            line = ["-f", "mulaw", "-ar", 8000, "-i", coded]
            convert(line, ["-ar", RATE, "-f", "s16le", f"{clip}.phone"])
            coded.unlink()
            source.unlink()
    partial.rename(CLIPS)


def level(audio):
    return np.sqrt(np.mean(np.square(audio))) + 1e-9


def call(name, line="wide"):
    """Silence, a sentence, a pause, a short answer and a long silence."""
    sentence, answer = (
        np.fromfile(CLIPS / f"{name}.{kind}.{line}", dtype="<i2").astype(np.float32)
        for kind in ("sentence", "answer")
    )
    pause = functools.partial(np.zeros, dtype=np.float32)
    return np.concatenate(
        [pause(RATE // 2), sentence, pause(RATE), answer, pause(5 * RATE // 2)]
    )


def lossy(audio, random):
    """Replace one 20 ms packet in ten with silence."""
    audio = audio.copy()
    for start in range(0, len(audio), RATE // 50):
        if random.random() < 0.1:
            audio[start : start + RATE // 50] = 0
    return audio


def echo(audio):
    delay = RATE // 8
    return audio + 0.4 * np.concatenate([np.zeros(delay, np.float32), audio[:-delay]])


def noisy(audio, noise, decibels):
    speech = level(audio[np.abs(audio) > 100])
    return audio + noise * speech / level(noise) / 10 ** (decibels / 20)


def cases():
    names = sorted({path.name.split(".")[0] for path in CLIPS.iterdir()})
    if not {"ja", "en"} <= {name[:2] for name in names}:
        raise SystemExit(f"No Japanese and English voices in {CLIPS}")
    for index, name in enumerate(names):
        random = np.random.default_rng(index)
        clean = call(name)
        white = random.standard_normal(len(clean)).astype(np.float32)
        others = [np.resize(call(n), len(clean)) for n in names if n != name]
        yield name, "clean", clean
        yield name, "phone line", call(name, "phone")
        yield name, "quiet", clean / 30
        yield name, "clipped", clean * 12
        yield name, "echo", echo(clean)
        yield name, "packet loss", lossy(clean, random)
        yield name, "white noise, 10 dB", noisy(clean, white, 10)
        yield name, "white noise, 0 dB", noisy(clean, white, 0)
        yield name, "other voices, 5 dB", noisy(clean, sum(others), 5)
    seconds = np.arange(8 * RATE) / RATE
    random = np.random.default_rng(99)
    yield "none", "silence", np.zeros(8 * RATE)
    yield "none", "white noise", random.standard_normal(8 * RATE) * 3000
    yield (
        "none",
        "ringback tone",
        np.sin(2 * np.pi * 440 * seconds) * 8000 * (seconds % 3 < 1),
    )


def packets(audio, index):
    """10, 20 and 60 ms packets, and uneven sizes that split samples."""
    data = np.clip(audio, -32768, 32767).astype("<i2").tobytes()
    random = np.random.default_rng(1000 + index)
    fixed = (320, 640, 1920)
    start = 0
    while start < len(data):
        size = fixed[index % 4] if index % 4 < 3 else int(random.integers(1, 2500))
        yield data[start : start + size]
        start += size


def streams(analyzer):
    """Alternate the settings, so that every condition meets both of them."""
    from pipecat.audio.vad.vad_analyzer import VADParams

    for index, (_, _, audio) in enumerate(cases()):
        params = VADParams(**SETTINGS[index % 2])
        yield stream(analyzer(params=params), packets(audio, index))


async def reference(part):
    from pipecat.audio.vad.silero import SileroVADAnalyzer

    results = []
    for index, run in enumerate(streams(SileroVADAnalyzer)):
        if index % PARTS == part:
            results.append(await run)
        else:
            run.close()
    return results


def start_reference():
    """Stock scores one call at a time, so split the calls across processes."""
    command = [sys.executable, __file__, "--reference"]
    return [
        subprocess.Popen([*command, str(part)], stdout=subprocess.PIPE)
        for part in range(PARTS)
    ]


def collect(parts):
    results = [json.loads(part.communicate()[0]) for part in parts]
    return [results[i % PARTS][i // PARTS] for i in range(sum(map(len, results)))]


async def observe(backend):
    from koetaba import VadPool

    with VadPool(max_wait_us=1000, backend=backend) as pool:
        observed = await asyncio.gather(*streams(pool.analyzer))
        return observed, pool.stats()


def compare(observed, expectations, limit):
    rows, different = {}, []
    labels = [
        (name, condition, ("default", "sensitive")[index % 2])
        for index, (name, condition, _) in enumerate(cases())
    ]
    for label, actual, expected in zip(labels, observed, expectations, strict=True):
        if any(actual[key] != expected[key] for key in ("states", "resets")):
            different.append(label)
        pairs = zip(actual["scores"], expected["scores"], strict=True)
        gap = max(abs(a - b) for a, b in pairs)
        heard = SPEAKING in expected["states"]
        if label[1] == "clean" and not heard:
            raise AssertionError(f"Stock hears no speech in {label}")
        row = rows.setdefault(label[1:], [0, 0, 0, 0, 0.0])
        counts = (1, heard, len(expected["scores"]), len(expected["states"]))
        rows[label[1:]] = [
            *(a + b for a, b in zip(row, counts, strict=False)),
            max(row[4], gap),
        ]
    print(f"{'condition':20}{'settings':11}streams speech windows decisions  max gap")
    for names, (count, heard, windows, decisions, gap) in rows.items():
        print("{:20}{:11}".format(*names), end="")
        print(f"{count:7}{heard:7}{windows:8}{decisions:10}  {gap:.1e}")
    if different:
        raise AssertionError(f"Different decisions in {different}")
    if max(row[4] for row in rows.values()) > limit:
        raise AssertionError(f"Scores differ by more than {limit}")


def main():
    if sys.argv[1:2] == ["--reference"]:
        print(json.dumps(asyncio.run(reference(int(sys.argv[2])))))
        return
    prepare()
    parts = start_reference()
    expectations = collect(parts)
    for backend, limit in LIMITS.items():
        observed, stats = asyncio.run(asyncio.wait_for(observe(backend), 120))
        compare(observed, expectations, limit)
        print(
            json.dumps(
                {
                    "backend": backend,
                    "streams": len(observed),
                    "windows": stats.windows,
                    "batches": stats.batches,
                }
            )
        )


if __name__ == "__main__":
    main()
