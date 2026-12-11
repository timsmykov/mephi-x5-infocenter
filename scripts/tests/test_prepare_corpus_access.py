"""Check which tracked policy the batch preparation command selects."""
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "prepare-corpus-access.py"
SPEC = spec_from_file_location("prepare_corpus_access", SCRIPT)
prepare = module_from_spec(SPEC)
SPEC.loader.exec_module(prepare)


class BatchDefaultsTests(unittest.TestCase):
    def test_selects_policy_and_source_for_requested_batch(self):
        for batch, source in (("B01", "b01-pilot"), ("B02", "corpus-pilot"), ("B36", "corpus-pilot")):
            with self.subTest(batch=batch), patch.object(prepare, "prepare") as run:
                prepare.main(["corpus", "output", "runtime.json", "--batch", batch])
                self.assertEqual(run.call_args.args[3:], (batch, source, prepare.ACCESS_DOCS / f"{batch}-policy.json"))

    def test_explicit_policy_and_source_take_precedence(self):
        with patch.object(prepare, "prepare") as run:
            prepare.main(["corpus", "output", "runtime.json", "--batch", "b02",
                          "--source", "sandbox", "--policy", "custom.json"])
            self.assertEqual(run.call_args.args[3:], ("B02", "sandbox", Path("custom.json")))
