"""Start the image, connect clients, break it, restart it and roll it back.

Usage: python3 docker/check.py IMAGE SILERO_MODEL [REPORT.json]
Needs Docker with Compose, and nothing but Python's standard library.
"""

import hashlib
import json
import os
import platform
import subprocess
import sys
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
IMAGE, MODEL = "", Path()
REPORT = {}
SOCKET = "/run/koetaba/vad.sock"


def docker(*arguments, check=True, **options):
    done = subprocess.run(
        ["docker", *map(str, arguments)],
        check=False,
        capture_output=True,
        text=True,
        **options,
    )
    if check and done.returncode:
        raise AssertionError(f"docker {arguments[0]} failed: {done.stderr}")
    return done


def scores(output):
    return json.loads(output.strip().splitlines()[-1])


class Image(unittest.TestCase):
    def setUp(self):
        self.name = f"koetaba-check-{uuid.uuid4().hex[:8]}"
        docker("volume", "create", self.name)
        self.addCleanup(docker, "volume", "rm", "--force", self.name)

    def run_container(self, *arguments, options=(), socket=None, check=True):
        return docker(
            "run", "--rm", "--network=none", "--read-only", "--cap-drop=ALL",
            f"--volume={socket or self.name}:/run/koetaba", *options, IMAGE, *arguments,
            check=check,
        )  # fmt: skip

    def client(self, seed, *local):
        options = [f"--volume={HERE}/client.py:/client.py:ro", "--entrypoint=python"]
        if local:
            options.append(f"--volume={MODEL}:/models/silero_vad.onnx:ro")
        return scores(
            self.run_container("/client.py", seed, *local, options=options).stdout
        )

    def start(self, suffix="", *arguments):
        name = self.name + suffix
        self.addCleanup(docker, "rm", "--force", name, check=False)
        docker(
            "run", "--detach", "--name", name, "--network=none", "--read-only",
            "--cap-drop=ALL", "--cpus=1", "--memory=256m",
            f"--volume={self.name}:/run/koetaba",
            f"--volume={MODEL}:/models/silero_vad.onnx:ro", IMAGE, *arguments,
        )  # fmt: skip
        return name

    def wait(self, name, wanted="healthy"):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            state = json.loads(docker("inspect", name).stdout)[0]["State"]
            if state.get("Health", {}).get("Status") == wanted:
                return
            if not state["Running"]:
                break
            time.sleep(0.1)
        self.fail(f"not {wanted}: {docker('logs', name).stderr}")

    def status(self, name):
        output = docker("exec", name, "koetaba", "status", SOCKET, "--json").stdout
        return json.loads(output)

    def test_contents(self):
        image = json.loads(docker("image", "inspect", IMAGE).stdout)[0]
        machine = {"x86_64": "amd64", "aarch64": "arm64"}
        self.assertEqual(
            image["Architecture"], machine.get(platform.machine(), platform.machine())
        )
        self.assertEqual(image["Config"]["User"], "10001:10001")
        self.assertFalse(image["Config"].get("ExposedPorts"))
        found = self.run_container(
            "-c",
            "find / -xdev \\( -name '*.onnx' -o -name '*.raw' -o -name '*.wav' "
            "-o -name '.env' -o -name 'koetaba*.whl' \\) ! -path '/proc/*' "
            # ONNX Runtime brings three tiny examples of its own.
            "! -path '*/onnxruntime/datasets/*' 2>/dev/null; "
            "stat -c '%u %g %a' /run/koetaba; pip list --format=json; "
            "dpkg-query -W -f '${Package}=${Version}\\n'",
            options=["--entrypoint=sh"],
        ).stdout.splitlines()
        self.assertEqual(found[0], "10001 10001 700", "an unexpected file in the image")
        REPORT["python packages"] = {
            p["name"]: p["version"] for p in json.loads(found[1])
        }
        REPORT["system packages"] = dict(line.split("=", 1) for line in found[2:])
        REPORT["image"] = {k: image[k] for k in ("Id", "Architecture", "Size")}
        REPORT["model sha256"] = hashlib.sha256(MODEL.read_bytes()).hexdigest()

    def test_two_clients_score_like_a_local_model(self):
        begun = time.monotonic()
        worker = self.start()
        self.wait(worker)
        REPORT["seconds to ready"] = round(time.monotonic() - begun, 2)
        with ThreadPoolExecutor() as threads:
            shared = list(threads.map(self.client, (1, 2)))
            local = list(
                threads.map(
                    lambda s: self.client(s, "--local", "/models/silero_vad.onnx"),
                    (1, 2),
                )
            )
        for ours, theirs in zip(shared, local, strict=True):
            self.assertEqual(len(ours), 60)
            for a, b in zip(ours, theirs, strict=True):
                self.assertAlmostEqual(a, b, delta=1e-6)
        # One worker scored both clients, and one window before it was ready.
        stats = self.status(worker)
        self.assertEqual(stats["pool"]["succeeded"], 121)
        self.assertEqual((stats["clients"], stats["refused"]), (0, 0))

    def test_the_client_limit(self):
        worker = self.start(
            "", "serve", SOCKET, "--model", "/models/silero_vad.onnx", "--max-clients=1"
        )
        self.wait(worker)
        code = f"""
import asyncio
from koetaba import QueueFull
from koetaba.shared import RemotePool
async def main():
    pool = RemotePool("{SOCKET}")
    first, second = pool.stream(), pool.stream()
    await first.score(bytes(1024))
    try:
        await second.score(bytes(1024))
    except QueueFull:
        await first.score(bytes(1024))
        print("refused", (await pool.stats()).refused)
asyncio.run(main())
"""
        output = self.run_container("-c", code, options=["--entrypoint=python"]).stdout
        self.assertEqual(output, "refused 1\n")

    def test_startup_errors_say_what_to_do(self):
        done = self.run_container(check=False)
        self.assertEqual(done.returncode, 1)
        self.assertIn("/models/silero_vad.onnx", done.stderr)
        self.assertNotIn("Traceback", done.stderr)
        # A bind mount keeps the owner and mode of the host.
        model = [f"--volume={MODEL}:/models/silero_vad.onnx:ro"]
        done = self.run_container(options=model, socket="/tmp", check=False)
        self.assertEqual(done.returncode, 1)
        self.assertIn("mode 0700", done.stderr)
        self.assertNotIn("Traceback", done.stderr)

    def test_sigterm_stops_in_time_and_removes_the_socket(self):
        worker = self.start()
        self.wait(worker)
        begun = time.monotonic()
        docker("stop", "--time=10", worker)
        REPORT["seconds to stop"] = round(time.monotonic() - begun, 2)
        state = json.loads(docker("inspect", worker).stdout)[0]["State"]
        self.assertEqual(state["ExitCode"], 0)
        self.assertIn("Stopped", docker("logs", worker).stdout)
        done = self.run_container("status", SOCKET, check=False)
        self.assertEqual(done.returncode, 1)
        self.assertIn("No such file", done.stderr)

    def test_a_killed_worker_leaves_nothing_to_the_next(self):
        first = self.start()
        self.wait(first)
        before = self.client(1)
        # A second worker must not take over the socket of a live one.
        second = self.start("-second")
        self.assertEqual(docker("wait", second).stdout.strip(), "1")
        self.assertIn("already listens", docker("logs", second).stderr)
        self.assertEqual(self.client(1), before)

        # The path outlives the process, so its existence proves nothing.
        docker("kill", first)
        done = self.run_container("status", SOCKET, check=False)
        self.assertEqual(done.returncode, 1)
        self.assertIn("refused", done.stderr)
        # Roll back or forward: another image takes the same volume.
        third = self.start("-third")
        self.wait(third)
        stats = self.status(third)
        self.assertEqual((stats["clients"], stats["pool"]["succeeded"]), (0, 1))
        self.assertEqual(self.client(1), before)

    def test_compose_example(self):
        compose = ["compose", "-f", HERE / "compose.yaml", "-p", self.name]
        environment = os.environ | {"KOETABA_IMAGE": IMAGE, "SILERO_MODEL": str(MODEL)}
        self.addCleanup(
            docker, *compose, "down", "--volumes", "--timeout=10", env=environment
        )
        docker(*compose, "up", "--detach", "--wait", "worker", env=environment)
        for client in ("client-a", "client-b"):
            output = docker(*compose, "run", "--rm", client, env=environment).stdout
            self.assertEqual(len(scores(output)), 60)
        output = docker(
            *compose, "exec", "worker", "koetaba", "status", SOCKET, "--json",
            env=environment,
        ).stdout  # fmt: skip
        self.assertEqual(json.loads(output)["pool"]["succeeded"], 121)


if __name__ == "__main__":
    IMAGE, MODEL = sys.argv[1], Path(sys.argv[2]).resolve()
    result = unittest.main(argv=sys.argv[:1], exit=False, verbosity=2).result
    REPORT["passed"] = result.wasSuccessful()
    REPORT["tests"] = result.testsRun
    if len(sys.argv) > 3:
        Path(sys.argv[3]).write_text(json.dumps(REPORT, indent=2) + "\n")
    sys.exit(not result.wasSuccessful())
