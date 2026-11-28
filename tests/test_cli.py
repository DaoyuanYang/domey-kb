"""CLI 全链路：init → scan → scan → edit → scan → report。"""

from __future__ import annotations

import json
from pathlib import Path

from kb.cli import main
from conftest import write_files


def test_full_chain(tmp_path, capsys):
    root = str(tmp_path)

    # init
    assert main(["-r", root, "init"]) == 0
    assert (tmp_path / ".kb" / "index.db").exists()
    assert (tmp_path / ".kb" / "config.toml").exists()
    capsys.readouterr()  # 清空 init 输出

    # 首扫：全部 added
    write_files(tmp_path, {
        "notes/a.md": "# A\n\npara one\n\npara two\n",
        "notes/b.md": "# B\n\nkeep\n",
    })
    assert main(["-r", root, "scan", "--json"]) == 0
    out = capsys.readouterr().out
    data = json.loads(out)
    assert data["status"] == "ok"
    assert data["totals"]["changed"] > 0
    assert any(c["kind"] == "added" and c["leaf"] for c in data["changes"])

    # 二扫幂等
    assert main(["-r", root, "scan", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["changes"] == []

    # 改一段
    write_files(tmp_path, {"notes/a.md": "# A\n\npara one EDITED\n\npara two\n"})
    assert main(["-r", root, "scan", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    leaves = [c for c in data["changes"] if c["leaf"]]
    assert len(leaves) == 1
    assert leaves[0]["kind"] == "changed"

    # report（从 DB 回看）
    assert main(["-r", root, "report"]) == 0
    text = capsys.readouterr().out
    assert "【动了什么】" in text
    assert "【为什么动】" in text
    assert "【哪些没动】" in text

    # status
    assert main(["-r", root, "status", "--json"]) == 0
    info = json.loads(capsys.readouterr().out)
    assert info["counts"]["files"] == 2
    assert info["counts"]["units"] > 2
    assert info["last_scan"]["status"] == "ok"


def test_scan_before_init_fails(tmp_path, capsys):
    rc = main(["-r", str(tmp_path), "scan"])
    assert rc == 1
    assert "init" in capsys.readouterr().err


def test_reindex_requires_yes(tmp_path, capsys):
    main(["-r", str(tmp_path), "init"])
    rc = main(["-r", str(tmp_path), "reindex"])
    assert rc == 1
    assert "--yes" in capsys.readouterr().err
    assert main(["-r", str(tmp_path), "reindex", "--yes"]) == 0


def test_doctor_clean(tmp_path, capsys):
    main(["-r", str(tmp_path), "init"])
    write_files(tmp_path, {"a.md": "# A\n\nx\n"})
    main(["-r", str(tmp_path), "scan"])
    capsys.readouterr()
    assert main(["-r", str(tmp_path), "doctor"]) == 0
    assert "未发现问题" in capsys.readouterr().out


def test_dry_run_flag(tmp_path, capsys):
    main(["-r", str(tmp_path), "init"])
    capsys.readouterr()
    write_files(tmp_path, {"a.md": "# A\n\nx\n"})
    assert main(["-r", str(tmp_path), "scan", "--dry-run", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["changes"]  # 算出来了
    # 未落盘：再正常 scan 应仍是全量 added
    assert main(["-r", str(tmp_path), "scan", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert all(c["kind"] == "added" for c in data["changes"])
