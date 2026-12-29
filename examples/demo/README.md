# Live demo

See on your own computer which calls speak, which of them share an inference,
and what a longer wait costs. It needs no microphone, account or network.

![Sixteen calls with a latency budget of 10 ms. The upper view shows when each call speaks. The lower view joins the calls that shared an inference.](page.png)

## Start it

From version 0.1.1, in a checkout of this repository:

```sh
uv run --no-project --python 3.13 --with "koetaba[pipecat]>=0.1.1" \
  python examples/demo/demo.py
```

Then open <http://127.0.0.1:8321>. Press Ctrl+C to stop. `--port`, `--calls` and
`--mode` change how it starts.

## Try this

1. Start with one call. A wait only adds delay here, because nobody else can
   join the inference. **Budget 10 ms** does not wait either.
2. Choose 32 calls and **No wait**, then **Budget 10 ms**. Fewer inferences do
   the same work, and the result p99 rises. Compare the rows under "Settings
   you tried".
3. Let one call hang up and rejoin while the others speak. Only its own bar ends.
4. Choose **Stock Pipecat**. Each call then has its own model session. The
   speech bars stay the same.

## What is real

Everything on the page is a live measurement, except a report that you add
yourself. The calls run through Pipecat's analyzer and the same pool that an
application uses. The speech is generated and the same on every machine, so
the events come in the same order every time.

The numbers are not a benchmark. The page's server and the generated calls run
in the same process, other programs disturb them, and one run follows the
other. For a paired comparison save a report, and show it next to the demo:

```sh
koetaba benchmark --json report.json
python examples/demo/demo.py --report report.json
```

The page links to that report as a recording. It is the same page that
`koetaba benchmark --html` writes, with every invalid or missing trial.

## What it does to your computer

- It listens on 127.0.0.1 only and refuses requests from other sites.
- The page loads no script, font or chart from elsewhere and sends no audio.
- It keeps the last ten seconds of events and one minute of numbers, so a long
  run needs no more memory.
- Updates are drawn four times a second, or once with reduced motion. A slow
  page gets fewer of them and does not hold up the audio.

`demo.py` reads the calls of each inference through private methods of
`VadPool`. Do not copy that part into an application. Use
[`pool.stats()`](../../docs/guide.md#monitor-a-pool) there.

`benchmarks/pipecat/live_demo.py` tests the calls, numbers and server.
`check_page.py` uses the page in an installed Chrome.

## 日本語

手元のパソコンだけで、どの通話が話しているか、どの通話が同じ推論を共有したか、
待ち時間を延ばすと何が変わるかを見られます。マイク、アカウント、通信は不要です。

このリポジトリを取得し、次のコマンドを実行します（0.1.1 以降）。

```sh
uv run --no-project --python 3.13 --with "koetaba[pipecat]>=0.1.1" \
  python examples/demo/demo.py
```

<http://127.0.0.1:8321> を開きます。終了は Ctrl+C です。

- 1 通話では待っても遅くなるだけです。**Budget 10 ms** も待ちません。
- 32 通話で **No wait** と **Budget 10 ms** を切り替えると、推論の回数が減り、代わりに結果の p99 が延びます。
- 1 通話だけ切断・再接続しても、ほかの通話の発話区間は変わりません。
- **Stock Pipecat** では通話ごとにモデルを動かします。検出される発話区間は同じです。

表示する値はその場の計測値で、ほかのプログラムの影響を受けます。条件をそろえた比較には `koetaba benchmark` を使ってください。保存した結果は `--report report.json` で「記録」として開けます。
