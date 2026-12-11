"""The alsa_cdsp plugin names packed 24-bit 'S24LE3'; CamillaDSP must get S24_3_LE."""

import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "camilla_cdsp_config.sh"


def _render(tmp_path, fmt):
    (tmp_path / "camilladsp_in.yml").write_text("format: $format$\nrate: $samplerate$\n")
    (tmp_path / "hydrasound.yml").write_text("")
    env = {"HYDRA_CONFIG_PATH": str(tmp_path / "hydrasound.yml"), "PATH": "/usr/bin:/bin"}
    subprocess.run(["bash", str(SCRIPT), fmt, "96000", "2"], check=True, env=env)
    return (tmp_path / "camilladsp.yml").read_text()


def test_alsa_cdsp_format_names_map_to_camilladsp(tmp_path):
    expected = {
        "S24LE3": "S24_3_LE",
        "S24_3LE": "S24_3_LE",
        "S24LE": "S24_4_RJ_LE",
        "S32LE": "S32_LE",
        "S16LE": "S16_LE",
    }
    for raw, want in expected.items():
        assert f"format: {want}\n" in _render(tmp_path, raw), raw
