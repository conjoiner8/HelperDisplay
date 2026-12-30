"""Static/behavioural checks for the Phase 5 systemd units and installer."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import helperdisplay.app as app_module

ROOT = Path(__file__).resolve().parents[2]
DEPLOY = ROOT / "deploy"


def unit_lines(name: str) -> list[str]:
    return [
        line.strip()
        for line in (DEPLOY / "systemd" / name).read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def test_helperdisplay_service_unit():
    lines = unit_lines("helperdisplay.service")
    text = "\n".join(lines)
    assert "User=helperdisplay" in lines
    assert "Group=helperdisplay" in lines
    assert "SupplementaryGroups=spi gpio" in lines
    assert "RuntimeDirectory=helperdisplay" in lines
    assert "WorkingDirectory=/run/helperdisplay" in lines
    assert "Environment=GPIOZERO_PIN_FACTORY=lgpio" in lines
    assert "ReadWritePaths=/var/lib/helperdisplay /run/helperdisplay" in lines
    assert "EnvironmentFile=-/etc/helperdisplay/secrets.env" in lines
    assert "Restart=always" in lines
    assert "RestartSec=5" in lines
    assert "TimeoutStopSec=25" in lines
    assert "WantedBy=multi-user.target" in lines
    assert "network-online.target" not in text
    after = [line for line in lines if line.startswith("After=")]
    assert after and "network.target" in after[0] and "time-sync.target" in after[0]

    exec_start = next(line for line in lines if line.startswith("ExecStart="))
    assert exec_start.startswith("ExecStart=/opt/helperdisplay/.venv/bin/python -m helperdisplay")
    for token in (
        "--hardware",
        "--live-data",
        "--web",
        "--config /var/lib/helperdisplay/config.json",
        "--state /var/lib/helperdisplay/state.json",
        "--status /var/lib/helperdisplay/status.json",
    ):
        assert token in exec_start
    assert "secrets" not in exec_start


def test_shutdown_service_unit_is_root_and_separate():
    lines = unit_lines("helperdisplay-shutdown.service")
    assert "User=root" in lines
    assert "RuntimeDirectory=helperdisplay-shutdown" in lines
    assert "WorkingDirectory=/run/helperdisplay-shutdown" in lines
    assert "Environment=GPIOZERO_PIN_FACTORY=lgpio" in lines
    assert "Restart=always" in lines
    assert "WantedBy=multi-user.target" in lines
    exec_start = next(line for line in lines if line.startswith("ExecStart="))
    assert "python -m helperdisplay.shutdown_button" in exec_start
    assert "--pin 5" in exec_start
    assert "--hold 3" in exec_start
    assert not any(line.startswith("EnvironmentFile=") for line in lines)


def test_installer_is_complete_and_lf_only():
    script = DEPLOY / "install.sh"
    assert script.exists()
    raw = script.read_bytes()
    assert b"\r\n" not in raw
    text = raw.decode("utf-8")
    assert text.startswith("#!/usr/bin/env bash")
    assert "set -euo pipefail" in text
    for needle in (
        "apt-get update",
        "python3-venv",
        "build-essential swig",
        "liblgpio-dev",
        "ensure_lgpio_linker_name",
        "ln -sf \"$versioned\" \"$libdir/liblgpio.so\"",
        "/opt/helperdisplay",
        "/var/lib/helperdisplay",
        "/etc/helperdisplay/secrets.env",
        "useradd",
        "usermod -aG \"spi,gpio\"",
        "python3 -m venv",
        "pip install --upgrade \"${INSTALL_DIR}[hardware]\"",
        "systemctl daemon-reload",
        "systemctl enable helperdisplay.service helperdisplay-shutdown.service",
        "systemctl restart helperdisplay.service helperdisplay-shutdown.service",
        "dtparam=spi=on",
    ):
        assert needle in text, needle
    # The installer must not embed a real key or write one to the repo/config.
    assert not re.search(r"HELPERDISPLAY_RDM_CONSUMER_KEY\s*=\s*[A-Za-z0-9]{8,}", text)


def test_installer_bash_syntax_when_bash_available():
    bash = shutil.which("bash")
    if bash is None:
        return
    result = subprocess.run(
        [bash, "-n", str(DEPLOY / "install.sh")],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr


def test_phase5_production_paths_and_script_entrypoint():
    assert app_module.PRODUCTION_CONFIG_PATH.as_posix() == "/var/lib/helperdisplay/config.json"
    assert app_module.PRODUCTION_STATE_PATH.as_posix() == "/var/lib/helperdisplay/state.json"
    assert app_module.PRODUCTION_STATUS_PATH.as_posix() == "/var/lib/helperdisplay/status.json"
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'helperdisplay-shutdown = "helperdisplay.shutdown_button:main"' in pyproject
