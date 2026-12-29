"""Offline checks for the optional matrix model builder."""

import io
import os
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import convert
import numpy as np
import onnx


class Conversion(unittest.TestCase):
    def test_unknown_model_fails_before_parsing_or_writing(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.onnx"
            dest = Path(tmp) / "candidate.onnx"
            source.write_bytes(b"not Silero")
            with redirect_stderr(io.StringIO()) as error, self.assertRaises(SystemExit):
                convert.main([str(source), str(dest)])
            self.assertIn("SHA-256", error.getvalue())
            self.assertFalse(dest.exists())

    def test_never_overwrites_the_source_or_an_existing_destination(self):
        with TemporaryDirectory() as tmp, patch("convert.convert", return_value=b"new"):
            source = Path(tmp) / "source.onnx"
            other = Path(tmp) / "other.onnx"
            for dest in (source, other):
                dest.write_bytes(b"keep")
                with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    convert.main([str(source), str(dest)])
                self.assertEqual(dest.read_bytes(), b"keep")

    def test_state_drift_is_rejected_even_if_the_scores_match(self):
        class Model:
            def __init__(self, change):
                self.change = change

            def run(self, outputs, inputs):
                n = len(inputs["input"])
                state = inputs["state"].copy()
                if n == 8:
                    state[1, -1, 0] += self.change
                return np.zeros((n, 1), np.float32), state

        with self.assertRaisesRegex(ValueError, "state"):
            convert.verify(Model(0), Model(1))

    @unittest.skipUnless(os.environ.get("KOETABA_TEST_MODEL"), "needs Silero v6.2.3")
    def test_failed_runtime_check_leaves_no_output(self):
        with TemporaryDirectory() as tmp:
            dest = Path(tmp) / "rejected.onnx"
            with (
                patch("convert.verify", side_effect=ValueError("score mismatch")),
                redirect_stderr(io.StringIO()) as error,
                self.assertRaises(SystemExit),
            ):
                convert.main([os.environ["KOETABA_TEST_MODEL"], str(dest)])
            self.assertIn("score mismatch", error.getvalue())
            self.assertFalse(dest.exists())

    @unittest.skipUnless(os.environ.get("KOETABA_TEST_MODEL"), "needs Silero v6.2.3")
    def test_checked_model_keeps_the_rate_switch(self):
        raw = Path(os.environ["KOETABA_TEST_MODEL"]).read_bytes()
        result = convert.convert(raw)
        original = onnx.load_from_string(raw).graph
        model = onnx.load_from_string(result).graph
        self.assertEqual(original.input, model.input)
        self.assertEqual(original.output, model.output)
        before = {a.name: a.g for a in original.node[2].attribute}
        after = {a.name: a.g for a in model.node[2].attribute}
        self.assertEqual(before["else_branch"], after["else_branch"])
        ops = [node.op_type for node in after["then_branch"].node]
        self.assertEqual(ops.count("Gemm"), 5)
        self.assertEqual(ops.count("LSTM"), 1)


if __name__ == "__main__":
    unittest.main()
