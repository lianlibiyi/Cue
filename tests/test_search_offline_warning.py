"""Frontend copy and Baidu offline warning checks for search resources."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _app_js() -> str:
    return (ROOT / "cinebridge" / "static" / "app.js").read_text(encoding="utf-8")


def test_retry_toast_uses_current_drive_label_not_hardcoded_115():
    src = _app_js()
    assert "已重新提交到 115" not in src
    assert "已重新提交到 ${driveShortLabel()}" in src
    assert "正在入库 115" not in src
    assert "正在入库 ${driveShortLabel()}" in src


def test_baidu_offline_bdmv_disc_warning_rules():
    src = _app_js()
    start = src.index("function isRawDiscName(")
    end = src.index("function normalizeForMatch(")
    snippet = src[start:end]
    probe = snippet + """
const samples = {
  bdmv: "2200.沙丘2.Dune.Part.Two.2024.UHD.BluRay.2160p.HEVC.Atmos-4KSJ【杜比视界】【蓝光原盘BDMV 78.68 GB】",
  folder: "Movie.2020.BluRay.Folder.2160p",
  remux: "Dune.2024.2160p.BluRay.REMUX.HEVC",
  blade: "Blade.Runner.2049.2017.2160p.BluRay.HEVC.TrueHD.7.1.Atmos-TERMiNAL"
};
const out = {};
for (const [key, name] of Object.entries(samples)) {
  out[key] = {
    raw: isRawDiscName(name),
    bdmv: isBdmvFolderResource(name),
    tagsBaidu: extractFeatureTags(name, { baiduOffline: true }),
    tags115: extractFeatureTags(name, { baiduOffline: false })
  };
}
console.log(JSON.stringify(out));
"""
    proc = subprocess.run(["node", "-e", probe], capture_output=True, text=True, check=True)
    out = json.loads(proc.stdout.strip())
    assert out["bdmv"]["raw"] is True and out["bdmv"]["bdmv"] is True
    assert out["bdmv"]["tagsBaidu"][0]["text"] == "BDMV 蓝光文件夹不适用百度网盘离线"
    assert out["bdmv"]["tags115"][0]["text"] == "原盘镜像(需专业播放器)"
    assert out["folder"]["raw"] is True and out["folder"]["bdmv"] is True
    assert out["remux"]["raw"] is False
    assert out["blade"]["raw"] is False
    assert "BDMV 蓝光文件夹 / 蓝光原盘镜像资源不适用百度网盘离线" in src


def test_needs_review_task_is_shown_as_review_not_in_progress():
    src = _app_js()
    assert 'matchedTask.status === "needs_review"' in src
    assert 'primaryBtn = `<span class="badge warn">入库待核对</span>`' in src
    assert 'statusTone = "warn";\n        metaText = `${f.year} · 入库待核对`;' in src
