#!/bin/sh
# Generate speech locally or use a clip supplied by the caller.
set -eu
if [ "$#" -gt 1 ]; then
    echo "Usage: $0 [speech.wav]" >&2
    exit 2
fi
if ! command -v ffmpeg >/dev/null; then
    echo "Install ffmpeg to prepare the Pipecat audio fixture." >&2
    exit 1
fi

audio=$(dirname "$0")/.audio
mkdir -p "$audio"
if [ "$#" -eq 1 ]; then
    source=$1
    if [ ! -s "$source" ] || [ ! -f "$source" ]; then
        echo "Expected a nonempty local speech file: $source" >&2
        exit 1
    fi
elif [ "$(uname -s)" = Darwin ] && command -v say >/dev/null; then
    source="$audio/source.aiff"
    say -v Kyoko -o "$source" 'お電話ありがとうございます。音声の変換を確認しています。'
elif command -v espeak-ng >/dev/null; then
    source="$audio/source.wav"
    espeak-ng -v en-us -w "$source" 'Thank you for calling. We are testing voice activity detection.'
else
    echo "Install espeak-ng or run $0 /path/to/speech.wav to prepare local speech." >&2
    exit 1
fi

# Never leave CI with a new caller track and an old response track.
tmp=$(mktemp -d "$audio/prepare.XXXXXX")
trap 'rm -rf "$tmp"' EXIT
ffmpeg -nostdin -loglevel error -y -i "$source" -ac 1 -ar 8000 -f mulaw "$tmp/in.raw"
ffmpeg -nostdin -loglevel error -y -i "$source" -ac 1 -ar 24000 -f s16le "$tmp/out.raw"
if [ ! -s "$tmp/in.raw" ] || [ ! -s "$tmp/out.raw" ]; then
    echo "No audio decoded from $source. Supply a short speech clip." >&2
    exit 1
fi
mv "$tmp/in.raw" "$tmp/out.raw" "$audio/"
