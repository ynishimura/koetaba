<div align="center" markdown>

# ![Koetaba（声束・こえたば）](docs/assets/banner.svg)

**Pipecat の同時通話で Silero VAD の CPU 時間とメモリを節約する**<br>
Rust、Python（asyncio）、[Pipecat](https://github.com/pipecat-ai/pipecat) から使えます。[Go と LiveKit](#go-と-livekit) の連携は実験段階です。

[![PyPI](https://img.shields.io/pypi/v/koetaba?color=23805a)](https://pypi.org/project/koetaba/) [![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-23805a)](#対応環境)
[![MIT ライセンス](https://img.shields.io/badge/license-MIT-23805a)](LICENSE)

[English](README.md) · [ドキュメント](docs/guide.md) · [インストール](#インストール) · [使い方](#使い方) · [計測結果](docs/benchmarks.md) · [変更履歴](CHANGELOG.md)

</div>

Koetaba（こえたば）は、複数の通話の音声を Rust でまとめて推論します。
Pipecat の `SileroVADAnalyzer` を通話ごとに作ると、通話数に応じてモデルのメモリ使用量が増えます。
Koetaba は **ONNX Runtime のセッションを共有し、音声の履歴と判定状態は通話ごとに分けます**。

## まずは標準版と比較する

[uv](https://docs.astral.sh/uv/) で公開版を一時環境に入れ、合成音声で 8 通話と 32 通話を比較します。
録音や API キーは不要です。レポートを保存するため、空のディレクトリで実行してください。

```sh
uv run --isolated --no-project --python 3.13 --with 'koetaba[pipecat]==0.1.1' \
  koetaba benchmark --calls 8,32 --json result.json --html report.html
```

`report.html` で負荷ごとの CPU 時間、ピークメモリ、応答 p99、発話判定の一致を確認します。
`keep the current analyzer` と出た負荷では標準版を維持してください。[推奨条件](docs/benchmarks.md#what-it-suggests)

| 構成 | 最初に試すこと |
| --- | --- |
| 1 つのイベントループに複数の通話 | [プールを共有し、通話ごとにアナライザーを作る](#pipecat) |
| 同じホストで通話ごとに別プロセス | [ワーカー共有](docs/shared-worker.md)とプロセス間通信の負荷を比較する |
| LiveKit Agents の内蔵 VAD | まず内蔵版を使う。[実ルームの 4〜48 通話](examples/livekit-agents/ROOMS.md)で `koetaba serve` は CPU 時間が 5〜17% 増加 |

[移行前後の動作を比較](examples/pipecat/README.md) · [導入判断と戻し方](docs/adoption.md) · [AI エージェント向け手順](skills/optimize-voice-agent/SKILL.md)

## 128 通話を 1 時間再生した結果

Pipecat 標準版に比べて **サーバー CPU 時間は 57.8%、ピーク RSS は 77.3% 減少**し、発話判定は一致しました。
バッチを最大 3 ms 待ったため、応答 p99 は **4.6 ms から 6.8 ms** に延びました。
Linux ARM64 の 8 vCPU、4 プロセスで各構成 1 回の測定です。上の短時間の比較とは条件が異なります。

![128 通話を 1 時間処理したときのサーバー負荷。平均 CPU 使用量は Pipecat 標準が 3.2 コア、Koetaba が 1.3 コア。ピークメモリは 2,726 MiB と 618 MiB。応答時間の 99 パーセンタイルは 4.6 ms と 6.8 ms](docs/assets/results-ja.svg)

[結果と制約](docs/benchmarks.md)（英語）も確認してください。Koetaba はアルファ版です。1.0 までは、マイナーバージョンの更新で API が変わることがあります。
内容に差がある場合は[英語版](README.md)を優先してください。

## インストール

```sh
python -m pip install "koetaba[pipecat]"
python -m koetaba
```

`OK  2 windows on two streams` と出れば成功です。合成した無音を処理するだけなので、マイク、音声ファイル、API キーは不要です。`pipecat` を付けると、Silero モデルを含む Pipecat と ONNX Runtime も入ります。
CPython 3.11〜3.14 で、Linux、Windows x86_64、Apple silicon の macOS 14 以降なら、コンパイラは要りません。それ以外は[対応環境](#対応環境)を参照してください。

**先に試す。** [uv](https://docs.astral.sh/uv/) を使うと、手元の環境を変えずに同じ確認ができます。

```sh
uv run --no-project --isolated --python 3.13 --with "koetaba[pipecat]" python -m koetaba
```

**Pipecat なしで使う。** `koetaba` と ONNX Runtime を入れ、[モデルをダウンロード](docs/models.md#with-python-only)してください。

**Rust から使う。** 推論には[実行ライブラリとモデル](docs/models.md)も必要です。

```sh
cargo add koetaba
```

**リリース前のソースを入れる。** Git と [Rust 1.92 以降](https://rustup.rs/)が必要です。コミットを固定するには、`#subdirectory` の直前に `@<コミットの完全な SHA>`、Cargo では末尾に `--rev <コミットの完全な SHA>` を加えます。Rust を mise で入れている場合は、Python 版のビルド時に `PATH` の先頭に `~/.cargo/bin` を置いてください。mise の shim は、取得した `mise.toml` を信頼済みでないとして止まります。

```sh
python -m pip install "koetaba[pipecat] @ git+https://github.com/ynishimura/koetaba.git#subdirectory=bindings/python"
cargo add koetaba --git https://github.com/ynishimura/koetaba.git
```

## 使い方

### Pipecat

[既存の SileroVADAnalyzer からの移行差分](docs/silero-memory.md) · [AI 向け資料一覧](llms.txt)

プールを 1 つ共有し、通話ごとにアナライザーを作ります。

```python
import asyncio
from koetaba import VadPool

async def main():
    with VadPool() as pool:
        calls = [pool.analyzer() for _ in range(2)]
        try:
            states = await asyncio.gather(*(c.analyze_audio(bytes(1024)) for c in calls))
            print([state.name for state in states])  # ['QUIET', 'QUIET']
        finally:
            await asyncio.gather(*(c.cleanup() for c in calls))

asyncio.run(main())
```

既存のアプリでは、`SileroVADAnalyzer()` を渡していた箇所に `pool.analyzer()` を渡します。再接続時はプールを維持し、前の通話の履歴を引き継がないようにアナライザーを作り直します。[組み込み方](docs/guide.md#pipecat)と[移行前後のサンプル](examples/pipecat/README.md)も参照してください。

### Python だけで使う

```python
import asyncio
from koetaba import VadPool

async def main():
    with VadPool(model_path="silero_vad.onnx") as pool:
        a, b = pool.stream(), pool.stream()
        print(await asyncio.gather(a.score(bytes(1024)), b.score(bytes(1024))))

asyncio.run(main())
```

1 回に渡す音声は、ちょうど 32 ms（512 サンプル、1,024 バイト）です。端数の保持と、発話の開始・終了の判定はアプリ側で行います。[LiveKit の例](examples/livekit/README.md)に両方の実装があります。

### Rust

[英語版のサンプル](README.md#rust)と [examples/pcm.rs](examples/pcm.rs) を参照してください。10 ms や 20 ms のパケットは、通話ごとに用意した [`PcmFramer`](src/framing.rs) で 32 ms にまとめられます。

## 向いている用途

1 プロセスで数十以上の通話の Silero 推論を行う場合や、同じホストで複数のエージェントがプロセスごとにモデルを読み込む場合に向いています。

次の場合は、ほかの方法を検討してください。

- 同時通話が数件だけの場合。削減できる処理が少なく、バッチを待つ設定では遅延が増えることがあります。
- LiveKit Agents のジョブで内蔵の検出器を使っている場合。[実際のルームでの試験](examples/livekit-agents/ROOMS.md)では、4〜48 通話で `koetaba serve` の CPU 時間が 5〜17% 多くなりました。
- 音声を 16 kHz または [8 kHz](docs/models.md#8-khz-audio) のモノラル PCM16LE に変換できない場合。
- GPU で推論したい場合。Koetaba は CPU だけを使います。
- 話者交代の判定、話者分離、文字起こしが必要な場合。Koetaba が返すのは発話確率か、Pipecat の発話状態です。

| ほかの選択肢 | 違い |
| --- | --- |
| [silero-vad](https://github.com/snakers4/silero-vad) | モデル公式の Python パッケージ。ファイルや少数の音声なら最も手軽。PyTorch が必要で、状態の管理とバッチ処理は自分で行う |
| Pipecat の `SileroVADAnalyzer` | Pipecat に組み込み済み。通話ごとに ONNX Runtime のセッションを作る |
| [py-webrtcvad](https://github.com/wiseman/py-webrtcvad) | ニューラルネットワークを使わない軽量な検出器。8〜48 kHz の音声を 10、20、30 ms ごとに有無だけ判定する |

## 仕組み

![Pipecat 標準は通話ごとにセッションを作る。Koetaba は 1 つのセッションを共有し、状態は通話ごとに持つ](docs/assets/overview-ja.svg)

音声の履歴とモデルの内部状態は通話ごとに分けて持つため、スコアは 1 通話だけで処理した場合と一致します。
Rust のスレッドが、待っている音声を最大 8 通話ぶん集めて 1 回で推論します。[バッチの作り方](docs/how-it-works.md)（英語）で詳しく説明しています。
手元で動きを見られる[デモ](examples/demo/README.md#日本語)もあります（0.1.1 以降）。

### 行列演算モデルを試す

推論にかかる CPU 時間が大きい場合は、[Silero v6.2.3 を事前に変換・検証](docs/models.md#optional-matrix-model)し、`VadPool(model_path="matrix.onnx")` で指定できます。既定では標準モデルを使います。

Apple M2 Max で [Pipecat の 8 ストリームを処理した試験](docs/benchmarks.md#matrix-model-on-eight-streams)では、バッチ待ちなしで Koetaba のモデルだけを切り替えて比較しました。8 組中 7 組でプロセスの CPU 時間が減り、削減率の中央値は 11.7% でした。導入前に利用環境でスコアと処理時間を確認してください。

## Go と LiveKit

- 実験段階の [Go SDK](bindings/go/README.md#install) は `go get github.com/ynishimura/koetaba/bindings/go` で追加できます。cgo でビルドし、実行時にビルド済みの共有ライブラリを読み込むので、Rust は不要です。[Go の例](examples/go/README.md#feed-short-frames-from-an-rtc-track)では、10 ms・20 ms の PCM をトラックごとにまとめます。
- 既存の LiveKit ルームから受け取った Opus パケットを [Go アダプター](integrations/livekit-go/README.md#install)に渡せます。`go get github.com/ynishimura/koetaba/integrations/livekit-go` で追加でき、libopus が必要です。単独でルームに接続する[サンプル](examples/livekit-go/README.md)もあります。
  同じ RTP 送信元が復帰したら、`track.ResetAudio()` で Opus デコーダーをそのまま初期化し、古い判定結果を破棄します。別の送信元がトラックを引き継ぐ場合は、以前の読み取り処理を止めてから [`track.Reset()`](integrations/livekit-go/README.md#loss-pauses-and-reconnects) を呼びます。
  [ローカルルームでの接続試験](examples/livekit-go/LOOPBACK.md)では、シグナリング再接続、パケット欠落、Opus DTX 有効時の無音からの復帰を確認できます。
- [LiveKit Agents 用のプラグイン](examples/livekit-agents/README.md)は Python 3.13 の `AgentSession` で使えます。`python -m pip install 'koetaba-livekit-agents[silero]'` で入れ、`python -m livekit.plugins.koetaba` で認証情報なしで動作を確認できます。
  別プロセスのジョブで共有する場合は、Koetaba 0.1.1 以降を入れ、非公開のディレクトリを用意して `koetaba serve ~/.koetaba/vad.sock --livekit` を起動します。各ジョブでは [`KoetabaVAD.shared(path, on_error=failed)`](examples/livekit-agents/README.md#share-a-worker-across-jobs) を使います。[`fallback=True`](examples/livekit-agents/README.md#when-the-worker-fails) を付けると、ワーカーが停止しても LiveKit 内蔵の Silero に切り替えて通話を続けます。
  `shared` と `silero_defaults` は既定で公式プラグインの発話判定に合わせます。Agents 1.9.7 の内蔵 VAD に合わせる場合は `policy="builtin"` を指定します。
  1 ジョブ 1 通話なら、別ワーカーが不要な [`KoetabaVAD.inline(on_error=failed)`](examples/livekit-agents/README.md#reuse-the-bundled-model) も使えます。導入前にイベントループの遅延を確認してください。


### LiveKit の構成別の測定結果

**LiveKit Agents ではジョブごとにプロセスを分けたまま**、[親のイベントループ上のワーカー](examples/livekit-agents/EQUAL.md#use-the-shared-worker)で SDK 内蔵の Silero を共有できます。通話ごとに履歴を分け、1 通話目からすべての推論を Unix ソケット経由でワーカーに送ります。

[内蔵 Silero との Linux 比較](examples/livekit-agents/STREAMING.md)では、親、ジョブ、forkserver、リソーストラッカーを集計しました。VAD 専用に双方でモデル先読みを無効にし、ヒープの返却処理は入れていません。
uvloop を使った 4.16 秒の試験で、2・4・8・16・32・64 通話では実行順を入れ替えても CPU 時間とピーク PSS がともに減りました。64 通話の削減量は中央値で **CPU 時間が 18.6%、ピーク PSS が 143 MiB** でした。長時間の収容能力はこの試験からは推定できません。

[長い発話がある 1 通話](examples/livekit-agents/STREAMING.md#one-long-turn-in-one-job)では、標準の asyncio と 1 vCPU を使い、途中でリセットせずに 24.96 秒ずつ測りました。4 組の中央値で CPU 時間が 11.9%、ピーク PSS が 0.82 MiB 減り、両方が減ったのは 4 組中 3 組でした。両側とも発話終了時の音声を後続処理用に保持した別の 2 組でも両方が減りました。

[1 通話で短い発話を 6 回繰り返した試験](examples/livekit-agents/SHORT.md)では、更新後の共有ワーカーを 1 vCPU で 24.96 秒ずつ測りました。4 組の中央値で **CPU 時間が 8.0%、ピーク PSS が 123.5 KiB 減少**しました。ピーク PSS は 4 組すべてで、CPU 時間は 3 組で減りました。イベント遅延の p99 の中央値は 8.57 ms から 8.37 ms になりました。
メモリ差は約 257 MiB のうち 0.05% 程度です。8 vCPU と uvloop で短い発話を 3 回繰り返すと、両方が減ったのは 4 組中 1 組でした。サーバーの容量を決める際には実際の負荷でも確認してください。

以前の比較では[共有スレッド](examples/livekit-agents/SMALL.md)、[明示的な区切り](examples/livekit-agents/EQUAL.md)、[ヒープ返却](examples/livekit-agents/FIRST.md)の影響も測りました。リセットすると発話履歴を失うので、実際に区切りが必要なときだけ使ってください。

障害の影響を分離したい場合は [専用プロセス](examples/livekit-agents/SHARED_SDK.md)も使えます。
Linux の 64 ジョブの短時間試験で、双方とも uvloop と SDK 標準の先読みを使った場合、内蔵版に比べて 4 組すべてで CPU 時間とメモリが減りました。削減率の中央値は CPU 時間が 16.2%、ピーク PSS が 1.40% です。標準の asyncio では 4 組中 3 組で両方が減りました。
uvloop と標準の先読みで各 62.4 秒に延ばした 3 組では、CPU 時間が中央値で 12.9%、ピーク PSS が 0.35% 減りました。CPU 時間のばらつきが大きく、1 組ではピーク PSS が増えました。[全試行の結果と遅延](examples/livekit-agents/SHARED_SDK.md#measurement)も確認できます。

公式 Silero プラグインに対しては、全ジョブで 1 つの [ONNX ワーカー](examples/livekit-agents/LINUX.md#six-rounds-with-version-011)を共有すると、64 ジョブで CPU 時間が 23.9%、ピーク PSS が 37.0% 減りました（0.1.1 を Intel iMac で 6 回測った中央値）。CPU 時間が減るのは 8 ジョブからで、1・2 ジョブでは増えました。内蔵の Silero と比べると、どのジョブ数でもこのワーカーのほうが CPU 時間とメモリを多く使いました。[ジョブ内で推論した場合](examples/livekit-agents/MATCHED.md)と [macOS の測定結果](examples/livekit-agents/JOBS.md)もあります。

## 運用で守ること

Python の `VadPool` を使う場合は、次の点に注意してください。

1. **1 通話につき 1 ストリーム**（またはアナライザー）を作ります。通話間で使い回さないでください。
2. プールは、通話を処理するイベントループの中で作り、同じループで閉じます。別のスレッドからは `pool.loop.call_soon_threadsafe(pool.close)` を使います。
3. 再接続したときやスコアの取得をキャンセルしたときは、新しいストリームを作ります。
4. `QueueFull` は処理が追いついていない合図です。負荷を下げてから再送します。Pipecat では `QueueFull` や `InferenceError` の後に `analyzer.closed` を確認してください。`False` なら同じ入力を再送できます。`True` なら途中まで処理した音声を二重に送らず、新しいアナライザーで次の入力から再開します。
5. `pool.stats()` の `queue_full` と `inference_errors` が増えていないか監視します。

例外の一覧と監視項目は[運用ガイド](docs/guide.md)（英語）にまとめています。

## 対応環境

| | 対応範囲 |
| --- | --- |
| 音声 | 16 kHz、モノラル、PCM16LE。0.1.1 からは [8 kHz](docs/models.md#8-khz-audio) も可 |
| Python | CPython 3.11 以降。`pipecat` 付きは 3.11〜3.14 |
| Rust | 1.92 以降 |
| Pipecat | 1.13〜1.19 |
| ONNX Runtime | 1.24 以降 |
| wheel のビルド対象 | Linux x86_64 / ARM64（glibc 2.28 以降）、Apple シリコンの macOS、Windows x86_64 / ARM64 |

- Alpine Linux、Intel Mac、PyPy、free-threaded 版 Python の wheel はありません。
- macOS 用の ONNX Runtime の wheel は macOS 14 以降が必要です。
- Windows ARM64 では、Pipecat の依存パッケージの一部に wheel がありません。`pipecat` を付けて入れるには、Rust と、Clang を含む Visual Studio の C++ ツールが必要です。Pipecat なしなら、コンパイラは要りません。
- Rust のクレートは `ort` 2.0.0-rc.15 に固定しています。別の版の `ort` を使うアプリには組み込めません。
- 1 つのプロセスで読み込める ONNX Runtime は 1 つだけです。

## 詳しい文書

以下の文書は英語です。[開発ロードマップ](PRODUCT_QUALITY_ROADMAP.md)に検証中の項目をまとめています。

| | |
| --- | --- |
| [運用ガイド](docs/guide.md) | ストリームの扱い、Pipecat への組み込み、例外、監視 |
| [Prometheus・OpenTelemetry 連携](docs/metrics.md) | Python・Rust・Go の監視、Python でのヒストグラム共有、[Grafana ダッシュボード](examples/observability/grafana.json)、アラート |
| [設定の選び方](docs/tuning.md) | 1 プロセスあたりの通話数とバッチの待ち時間 |
| [プロセス間でワーカーを共有する](docs/shared-worker.md) | 同じホストの全プロセスで 1 つのモデルを使う方法。[コンテナイメージ](docker/README.md)もあります |
| [モデルと実行ライブラリ](docs/models.md) | 入手方法、チェックサム、テレメトリー |
| [Python API](docs/api.md)、[Rust API](src/lib.rs) | 公開している名前の一覧 |
| [仕組み](docs/how-it-works.md) | バッチ処理、状態、結果の受け渡し |
| [よくある質問](docs/faq.md) | 精度、8 kHz の音声、データの扱い、制約 |
| [計測結果](docs/benchmarks.md) | データ、方法、制約 |

サンプルは [Pipecat](examples/pipecat/README.md)、[LiveKit](examples/livekit/README.md)、[Rust](examples/pcm.rs)、[Go](examples/go/README.md) があります。

開発への参加と質問は [CONTRIBUTING.md](CONTRIBUTING.md)、脆弱性の報告は [SECURITY.md](SECURITY.md) を参照してください。
質問や不具合の報告は日本語でも構いません。

## ライセンス

Koetaba は [MIT ライセンス](LICENSE)です。Pipecat、ONNX Runtime、Silero のモデルは同梱しておらず、それぞれのライセンスが適用されます。
Koetaba は独立したプロジェクトで、Silero、Pipecat、LiveKit、Microsoft の公式プロジェクトではありません。
