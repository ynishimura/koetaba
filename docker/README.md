# Run the shared worker in a container

This image runs [`koetaba serve`](../docs/shared-worker.md) for other containers
on the same Linux host. They share a Unix socket in a Docker volume, so the
worker needs no network and opens no port. It is experimental and comes out
with version 0.1.1.

One worker is only useful if several calls connect to it. A worker next to every
call loads as many models as before and cannot batch.

## Start it

The image has no model. [Download `silero_vad.onnx`](../docs/models.md#with-python-only),
compare its SHA-256 with the [tested versions](../docs/models.md#tested-versions),
and pass its path.

```sh
export KOETABA_IMAGE=ghcr.io/ynishimura/koetaba:0.1.1
export SILERO_MODEL="$PWD/silero_vad.onnx"
docker compose -f docker/compose.yaml up --detach --wait worker
docker compose -f docker/compose.yaml run --rm client-a
docker compose -f docker/compose.yaml exec worker koetaba status /run/koetaba/vad.sock
docker compose -f docker/compose.yaml down
```

[`compose.yaml`](compose.yaml) has one worker and two clients that score
generated audio. Replace the clients with your own containers. They need
`koetaba`, the volume and the same user, and neither the model nor ONNX Runtime.

| Setting | Value | Reason |
| --- | --- | --- |
| User | `10001:10001` in every container | Both sides refuse a socket directory that another user can enter. |
| Volume | `/run/koetaba` | An empty Docker volume takes the owner and mode 0700 from the image. For a bind mount, set them on the host. |
| Model | Read-only at `/models/silero_vad.onnx` | Only the worker needs it. |
| Network, root file system, capabilities | None, read-only, none | The worker uses none of them. |
| CPU and memory | 1 CPU and 256 MiB in the example | Measure your own load before you change them. |

Pass other [options](../docs/shared-worker.md#start-the-worker) after the image
name. Repeat the default command, because Docker replaces it:

```sh
docker run ... "$KOETABA_IMAGE" serve /run/koetaba/vad.sock \
  --model /models/silero_vad.onnx --max-clients 128
```

## Ready, stopped and restarted

The worker listens only after the model has scored a window. The image's health
check runs `koetaba status`, which connects and speaks the protocol. The socket
file proves nothing, because it outlives a killed worker.

`docker stop` lets accepted windows finish and ends within the worker's
`--timeout` of 5 seconds. Allow at least that long before Docker kills it. Calls
get `StreamClosed` and have to open a new stream, which starts without history.
After a crash, the next worker replaces the socket. It refuses to replace one
that still runs, so stop the old container first.

## Update and roll back

Pin the digest instead of the tag. Each GitHub release lists it in `image.txt`,
with the packages of both images in `image-amd64.json` and `image-arm64.json`.

```sh
gh attestation verify oci://ghcr.io/ynishimura/koetaba@sha256:... --repo ynishimura/koetaba
export KOETABA_IMAGE=ghcr.io/ynishimura/koetaba@sha256:...
docker compose -f docker/compose.yaml up --detach --wait worker
```

To roll back, set the previous digest and run the last command again. The volume
holds nothing but the socket. Keep the clients on the same Koetaba version.

## Build and check it yourself

Put a wheel for your platform in `dist`, for example from
`pip download --no-deps --dest dist koetaba`.

```sh
docker build --tag koetaba:local --file docker/Dockerfile .
python3 docker/check.py koetaba:local silero_vad.onnx report.json
```

The check compares two clients with a local model, tries a full worker, a missing
model and a directory with the wrong owner, then stops, kills and replaces the
worker. Every pull request runs it on x86_64 and ARM64.
