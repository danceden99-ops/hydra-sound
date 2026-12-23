"""Unit tests for Hydra Sound's REW Web Services client helpers."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

try:
    from app.audio.dba_analyzer import parse_rew_txt
    from app.audio.rew_client import (
        _extract_fr_arrays,
        _normalize_measurements_payload,
        fr_to_rew_txt,
        normalize_rew_base_url,
    )
    _IMPORT_OK = True
except ModuleNotFoundError:
    _IMPORT_OK = False


@unittest.skipUnless(_IMPORT_OK, "httpx or backend dependencies not installed locally")
class TestRewClientHelpers(unittest.TestCase):
    def test_normalize_rew_base_url(self) -> None:
        self.assertEqual(normalize_rew_base_url(""), "http://localhost:4735")
        self.assertEqual(normalize_rew_base_url("192.168.121.50"), "http://192.168.121.50:4735")
        self.assertEqual(normalize_rew_base_url("192.168.121.50:4735"), "http://192.168.121.50:4735")
        self.assertEqual(normalize_rew_base_url("https://rew.local:8443/"), "https://rew.local:8443")

    def test_normalize_measurements_payload_variants(self) -> None:
        as_list = [{"uuid": "abc", "title": "Left + Subs"}, {"id": "def", "name": "Right + Subs"}]
        out_list = _normalize_measurements_payload(as_list)
        self.assertEqual(len(out_list), 2)
        self.assertEqual(out_list[0]["uuid"], "abc")
        self.assertEqual(out_list[1]["uuid"], "def")
        self.assertEqual(out_list[1]["title"], "Right + Subs")

        as_wrapped = {"measurements": {"u1": {"title": "Front"}, "u2": "Rear"}}
        out_wrapped = _normalize_measurements_payload(as_wrapped)
        self.assertEqual([x["uuid"] for x in out_wrapped], ["u1", "u2"])
        self.assertEqual([x["title"] for x in out_wrapped], ["Front", "Rear"])

    def test_extract_fr_arrays_variants(self) -> None:
        f, s, p = _extract_fr_arrays({"frequencies": [20.0, 40.0], "spl": [80.5, 85.0]})
        self.assertEqual(f, [20.0, 40.0])
        self.assertEqual(s, [80.5, 85.0])
        self.assertEqual(p, [0.0, 0.0])

        f2, s2, p2 = _extract_fr_arrays({"frequencyResponse": {"freq": [30, 60], "magnitude": [75, 78], "phase": [-45, 10]}})
        self.assertEqual(f2, [30.0, 60.0])
        self.assertEqual(s2, [75.0, 78.0])
        self.assertEqual(p2, [-45.0, 10.0])

        f3, s3, p3 = _extract_fr_arrays([[25, 82, 12], [50, 84, -15]])
        self.assertEqual(f3, [25.0, 50.0])
        self.assertEqual(s3, [82.0, 84.0])
        self.assertEqual(p3, [12.0, -15.0])

    def test_extract_fr_arrays_decodes_rew_base64(self) -> None:
        # REW's documented example: these bytes are 0.125, 0.25, 0.375, 0.5
        sample = "PgAAAD6AAAA+wAAAPwAAAA=="
        f, s, p = _extract_fr_arrays({"startFreq": 20.0, "ppo": 1, "magnitude": sample, "phase": sample})
        self.assertEqual(s, [0.125, 0.25, 0.375, 0.5])
        self.assertEqual(p, s)
        for got, want in zip(f, [20.0, 40.0, 80.0, 160.0]):
            self.assertAlmostEqual(got, want)

        f2, _, p2 = _extract_fr_arrays({"startFreq": 0.0, "freqStep": 10.0, "magnitude": sample})
        self.assertEqual(f2, [0.0, 10.0, 20.0, 30.0])
        self.assertEqual(p2, [0.0] * 4)

    def test_fr_to_rew_txt_roundtrips_with_dba_parser(self) -> None:
        txt = fr_to_rew_txt([20.0, 40.0, 80.0], [81.2, 86.4, 79.8], [10.0, -25.0, 5.0], title="Left + Subs")
        freqs, spls, phases = parse_rew_txt(txt)
        self.assertEqual(freqs, [20.0, 40.0, 80.0])
        self.assertEqual(spls, [81.2, 86.4, 79.8])
        self.assertEqual(phases, [10.0, -25.0, 5.0])


if __name__ == "__main__":
    unittest.main()
