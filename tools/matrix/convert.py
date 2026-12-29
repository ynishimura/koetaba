"""Prepare an optional matrix-based Silero v6.2.3 model for Koetaba offline."""

import argparse
import hashlib
from pathlib import Path

import numpy as np
import onnx
import onnxruntime as ort
from onnx import helper, numpy_helper

SOURCE_SHA256 = "1a153a22f4509e292a94e67d6f9b85e8deb25b4988682b7e174c65279d8788e3"


def constant(name, value):
    tensor = numpy_helper.from_array(np.asarray(value))
    return helper.make_node("Constant", [], [name], value=tensor)


def pack(conv, index, tensors):
    """Gather patches within each stream, then multiply all streams at once."""
    # Input lengths of the STFT and four encoder layers for a 64+512 sample window.
    length = (640, 4, 4, 2, 1)[index]
    attrs = {a.name: a.ints for a in conv.attribute}
    stride, pad = attrs["strides"][0], attrs["pads"][0]
    weights = numpy_helper.to_array(tensors[conv.input[1]])
    out, channels, kernel = weights.shape
    if length == 1:
        # Both neighbours of the last encoder position are padding.
        weights = weights[:, :, 1:2]
        kernel, pad = 1, 0
    width = length + 2 * pad
    frames = 1 + (width - kernel) // stride
    depth = channels * kernel
    prefix = f"pack{index}."
    nodes = []

    def const(name, value):
        nodes.append(constant(prefix + name, value))
        return prefix + name

    def emit(op, inputs, name, **attrs):
        output = conv.output[0] if name == "output" else prefix + name
        nodes.append(
            helper.make_node(op, inputs, [output], name=prefix + name, **attrs)
        )
        return output

    x = conv.input[0]
    if pad:
        x = emit("Pad", [x, const("padding", [0, 0, pad, 0, 0, pad])], "padded")
    if width == kernel:
        patches = emit("Reshape", [x, const("full", [-1, depth])], "single")
    else:
        # Keep the channel × kernel order used by the original FP32 filters.
        offsets = (
            np.arange(frames)[:, None, None] * stride
            + np.arange(channels)[None, :, None] * width
            + np.arange(kernel)[None, None, :]
        )
        flat = emit("Flatten", [x], "input", axis=1)
        indices = const("index", offsets.reshape(frames, depth))
        patches = emit("Gather", [flat, indices], "patches", axis=1)
    matrix = emit("Reshape", [patches, const("m", [-1, depth])], "matrix")
    args = [const("weights", weights.reshape(out, depth)), matrix]
    if len(conv.input) == 3:
        bias = numpy_helper.to_array(tensors[conv.input[2]])
        args.append(const("bias", bias[:, None]))
    product = emit("Gemm", args, "gemm", transB=1)
    rows = emit("Transpose", [product], "rows", perm=[1, 0])
    if frames == 1:
        emit("Reshape", [rows, const("y", [-1, out, 1])], "output")
    else:
        values = emit("Reshape", [rows, const("y", [-1, frames, out])], "values")
        emit("Transpose", [values], "output", perm=[0, 2, 1])
    return nodes


def then_branch(node):
    return next(a.g for a in node.attribute if a.name == "then_branch")


def specialize(graph):
    """Koetaba always supplies a [2, batch, 128] state, even on the first window."""
    by_name = {n.name.split("__Inline_0__")[-1]: n for n in graph.node}
    encoded = by_name["/encoder/3/activation/Relu"].output[0]
    by_name["/decoder/decoder/1/Relu"].input[0] = "features"
    sigmoid = by_name["/decoder/decoder/3/Sigmoid"].output[0]
    recurrent = by_name["/decoder/If_1"].name
    tensors = {
        n.output[0]: n.attribute[0].t for n in graph.node if n.op_type == "Constant"
    }

    nodes = []
    layer = 0
    for node in graph.node:
        if node.op_type == "Conv" and layer < 5:
            nodes.extend(pack(node, layer, tensors))
            layer += 1
        elif node.name == recurrent:
            # Keep the LSTM and all of its weight transforms. Replace only the
            # shape decisions around the single time step and the state pair.
            inner = list(then_branch(node).node)
            cell = next(n for n in inner if n.op_type == "LSTM")
            nodes.extend(inner[: inner.index(cell)])
            cell.input[0] = "sequence"
            cell.input[5:7] = ["prev_h", "prev_c"]
            h, c = cell.output[1:]
            nodes.extend(
                [
                    constant("xt", [1, -1, 128]),
                    helper.make_node("Reshape", [encoded, "xt"], ["sequence"]),
                    helper.make_node("Split", ["state"], ["prev_h", "prev_c"], axis=0),
                    cell,
                    constant("ht", [-1, 128, 1]),
                    helper.make_node("Reshape", [h, "ht"], ["features"]),
                    helper.make_node("Concat", [h, c], ["new_state"], axis=0),
                ]
            )
        else:
            nodes.append(node)
    score, state = graph.output
    score.name, state.name = "trial_out_0", "trial_out_1"
    nodes.extend(
        [
            constant("yt", [-1, 1]),
            helper.make_node("Reshape", [sigmoid, "yt"], ["prediction"]),
            helper.make_node("Identity", ["prediction"], [score.name]),
            helper.make_node("Identity", ["new_state"], [state.name]),
        ]
    )

    # Drop obsolete shape tests and filters replaced by the matrix constants.
    required = {score.name, state.name}
    active = []
    for node in reversed(nodes):
        if required.intersection(node.output):
            active.append(node)
            required.update(node.input)
    del graph.node[:]
    graph.node.extend(reversed(active))


def verify(reference, candidate):
    """Reject a runtime that changes scores or recurrent history at any width."""
    rng = np.random.default_rng(109)
    rate = np.asarray(16000, dtype=np.int64)
    state = np.zeros((2, 8, 128), np.float32)
    history = np.zeros((8, 64), np.float32)
    for width in list(range(1, 9)) * 4:
        ids = rng.permutation(8)[:width]
        pcm = rng.integers(-32768, 32768, (width, 512)).astype(np.float32) / 32768
        pcm[ids == 0] = 0
        x = np.concatenate([history[ids], pcm], axis=1)
        expected = [
            reference.run(
                None, {"input": row[None, :], "state": state[:, i : i + 1], "sr": rate}
            )
            for i, row in zip(ids, x, strict=True)
        ]
        scores, states = zip(*expected, strict=True)
        y, updated = candidate.run(
            None, {"input": x, "state": state[:, ids], "sr": rate}
        )
        if not np.array_equal(y, np.concatenate(scores)):
            raise ValueError(f"score mismatch at batch size {width}")
        if not np.array_equal(updated, np.concatenate(states, axis=1)):
            raise ValueError(f"state mismatch at batch size {width}")
        state[:, ids] = updated
        history[ids] = x[:, -64:]


def convert(raw: bytes) -> bytes:
    if hashlib.sha256(raw).hexdigest() != SOURCE_SHA256:
        raise ValueError(
            f"unsupported model, expected Silero v6.2.3 SHA-256 {SOURCE_SHA256}"
        )
    model = onnx.load_from_string(raw)
    # Keep the sample rate switch and leave its 8 kHz branch untouched.
    specialize(then_branch(model.graph.node[2]))
    onnx.checker.check_model(model)
    result = model.SerializeToString()
    options = ort.SessionOptions()
    options.intra_op_num_threads = options.inter_op_num_threads = 1
    ort.disable_telemetry_events()
    sessions = [
        ort.InferenceSession(data, options, providers=["CPUExecutionProvider"])
        for data in (raw, result)
    ]
    verify(*sessions)
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="original Silero v6.2.3 ONNX model")
    parser.add_argument("dest", type=Path, help="new ONNX model path (must not exist)")
    args = parser.parse_args(argv)
    try:
        result = convert(args.source.read_bytes())
        with args.dest.open("xb") as output:
            output.write(result)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
