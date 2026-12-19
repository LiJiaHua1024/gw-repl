from __future__ import annotations

from pathlib import Path

from gw_repl import EOF_SENTINEL
from gw_repl.cli import main as cli_main
from gw_repl.config import load_config, resolve_root, write_default_config
from gw_repl.skill_gen import render_skill_markdown, write_skill_file


def test_resolve_root_priority(tmp_path: Path, monkeypatch) -> None:
    env_dir = tmp_path / "from_env"
    cli_dir = tmp_path / "from_cli"
    monkeypatch.setenv("GW_REPL_ROOT", str(env_dir))
    assert resolve_root(cli_dir) == cli_dir.resolve()
    assert resolve_root(None) == env_dir.resolve()


def test_config_roundtrip(tmp_path: Path) -> None:
    write_default_config(tmp_path, python_exe=r"C:\Python312\python.exe")
    cfg = load_config(cli_root=tmp_path)
    assert cfg.root_dir == tmp_path.resolve()
    assert cfg.python_exe == r"C:\Python312\python.exe"
    assert cfg.sentinel == EOF_SENTINEL


def test_dynamic_skill_generation_has_no_hardcoded_root(tmp_path: Path) -> None:
    skill_path = write_skill_file(tmp_path, python_cmd="py -3")
    text = skill_path.read_text(encoding="utf-8")
    assert str(tmp_path.resolve()) in text
    assert "E:\\gw-repl" not in text
    assert EOF_SENTINEL in text


def test_cli_init_and_doctor(tmp_path: Path, capsys) -> None:
    rc = cli_main(["init", "--root", str(tmp_path)])
    assert rc == 0
    assert (tmp_path / "config.toml").exists()
    assert (tmp_path / "skills" / "gw-repl" / "SKILL.md").exists()
    assert (tmp_path / "inbox").is_dir()

    rc2 = cli_main(["doctor", "--root", str(tmp_path)])
    assert rc2 == 0
    out = capsys.readouterr().out
    assert "gw-repl v" in out
