"""WorkBuddy 原生定时领取与对账队列全量行为测试（合流自 Codex 验收套件并覆盖 CLI / 声纹注入 / 跨目录自动发现）。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest

from voice_review.cli import main as vmr_main
from voice_review.config import load_config, save_config_dict, validate_provider_combo
from voice_review.workbuddy_poller import (
    bind_workbuddy_automation,
    execute_poller_action,
    setup_workbuddy_poller,
)


class TestWorkBuddyPoller(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "transcripts"
        self.source.mkdir()
        self.wb = self.root / "workbuddy.db"
        with sqlite3.connect(self.wb) as c:
            c.execute("CREATE TABLE automation_runs (automation_id TEXT, runs_json TEXT, created_at REAL)")
            c.execute(
                "CREATE TABLE automations (id TEXT, name TEXT, prompt TEXT, status TEXT, deleted_at REAL, updated_at REAL)"
            )
        self.vmr = self.root / "vmr.db"
        with sqlite3.connect(self.vmr) as c:
            c.execute(
                "CREATE TABLE recordings (recording_id TEXT PRIMARY KEY, transcript_path TEXT, status TEXT, analysis_path TEXT, chat_url TEXT, last_error TEXT, updated_at REAL)"
            )
            c.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        self.persona = self.root / "persona.md"
        self.persona.write_text("重视事实和证据。", encoding="utf-8")
        self.template = self.root / "template.md"
        self.template.write_text("---\nid: custom_default\n---\n标明模拟，区分事实和待确认项。", encoding="utf-8")
        self.config_path = self.root / "config.json"
        self.cfg = {
            "source_dir": str(self.source),
            "state_db": str(self.root / "queue.sqlite"),
            "workbuddy_db": str(self.wb),
            "vmr_state_db": str(self.vmr),
            "persona_path": str(self.persona),
            "template_path": str(self.template),
            "analysis_dir": str(self.root / "results"),
            "automation_id": "wb-test",
            "min_stable_sec": 1,
            "claim_timeout_sec": 1800,
            "max_items": 3,
        }
        self.config_path.write_text(json.dumps(self.cfg), encoding="utf-8")

    def command(self, action: str) -> dict:
        return execute_poller_action(json.loads(self.config_path.read_text(encoding="utf-8")), action)

    def transcript(self, name: str, content: str | None = None, stable: bool = True) -> Path:
        p = self.source / f"{name}｜转录稿.md"
        p.write_text(content or f"# 模拟录音 {name}\n00:01 甲：交付遗漏，先核对一份订单。", encoding="utf-8")
        if stable:
            os.utime(p, (time.time() - 10, time.time() - 10))
        return p

    def result(
        self,
        item: dict,
        body: str | None = None,
        success: bool = True,
        automation: str = "wb-test",
        sid: str = "native-session",
        write_jsonl: bool = True,
    ) -> None:
        body = body or "这是模拟录音。客户修改要求分散在聊天里，交付容易遗漏。已同意先核对一份已完成订单，记录遗漏，再决定是否试点自动整理。负责人、期限、预算尚未确定。"
        output = f"<!-- VMR_JOB:{item['id']}:BEGIN -->\n{body}\n<!-- VMR_JOB:{item['id']}:END -->"
        if write_jsonl:
            sess_dir = self.root / "projects" / "default"
            sess_dir.mkdir(parents=True, exist_ok=True)
            rec = {
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": output}],
            }
            (sess_dir / f"{sid}.jsonl").write_text(json.dumps(rec, ensure_ascii=False) + "\n", encoding="utf-8")
        with sqlite3.connect(self.wb) as c:
            c.execute(
                "INSERT INTO automation_runs VALUES (?, ?, ?)",
                (automation, json.dumps([{"success": success, "output": output, "conversationId": sid}]), time.time() * 1000),
            )

    def test_old_files_skipped_new_claimed_once_and_identical_copy_skipped(self) -> None:
        self.transcript("old")
        self.command("init")
        new = self.transcript("new")
        items = self.command("poll")["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["source_path"], str(new))
        self.assertEqual(self.command("poll")["items"], [])
        self.transcript("copy", new.read_text(encoding="utf-8"))
        self.assertEqual(self.command("poll")["items"], [])
        self.assertEqual(self.command("status")["counts"]["claimed"], 1)

    def test_done_requires_native_output_and_updates_vmr_without_reanalysis(self) -> None:
        self.command("init")
        p = self.transcript("new")
        with sqlite3.connect(self.vmr) as c:
            c.execute(
                "INSERT INTO recordings VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("r1", str(p), "awaiting_analysis", "", "", "", time.time()),
            )
            c.execute(
                "INSERT INTO meta VALUES (?, ?)",
                ("unmatched_vp:r1", json.dumps([{"sid": "SPEAKER_00", "talk_sec": 35.0, "sample_quote": "我们先核对一份订单"}])),
            )
        item = self.command("poll")["items"][0]
        # 验证待登记声纹提示已自动注入材料包
        mat_txt = Path(item["material_path"]).read_text(encoding="utf-8")
        self.assertIn("SPEAKER_00", mat_txt)

        self.result(item, success=False)
        self.assertEqual(self.command("reconcile")["counts"]["claimed"], 1)
        self.result(item, automation="unrelated")
        self.assertEqual(self.command("reconcile")["counts"]["claimed"], 1)
        self.result(item)
        self.assertEqual(self.command("reconcile")["counts"]["done"], 1)
        with sqlite3.connect(self.vmr) as c:
            status, out, chat = c.execute("SELECT status, analysis_path, chat_url FROM recordings").fetchone()
        self.assertEqual(status, "done")
        self.assertIn("试点自动整理", Path(out).read_text(encoding="utf-8"))
        self.assertEqual(chat, "workbuddy://chat/native-session")
        self.assertEqual(self.command("poll")["items"], [])
        p.write_text(p.read_text(encoding="utf-8") + "\n声纹名称更新，不要求重新分析。", encoding="utf-8")
        os.utime(p, (time.time() - 10, time.time() - 10))
        self.assertEqual(self.command("poll")["items"], [])

    def test_incomplete_output_not_marked_done_and_stale_claim_not_replayed(self) -> None:
        self.command("init")
        self.transcript("new")
        item = self.command("poll")["items"][0]
        self.result(item, body="已完成")
        self.assertEqual(self.command("reconcile")["counts"]["claimed"], 1)
        with sqlite3.connect(self.cfg["state_db"]) as c:
            c.execute("UPDATE jobs SET claimed_at = ?", (time.time() - 3600,))
        result = self.command("poll")
        self.assertEqual(result["items"], [])
        self.assertEqual(result["counts"]["needs_review"], 1)
        self.assertTrue(result["attention"])

    def test_unstable_file_and_symlink_are_not_claimed(self) -> None:
        self.command("init")
        self.transcript("being-written", stable=False)
        outside = self.root / "private.md"
        outside.write_text("Do not read", encoding="utf-8")
        (self.source / "link｜转录稿.md").symlink_to(outside)
        self.assertEqual(self.command("poll")["items"], [])

    def test_already_analyzed_source_is_skipped(self) -> None:
        self.command("init")
        p = self.transcript("done")
        with sqlite3.connect(self.vmr) as c:
            c.execute("INSERT INTO recordings VALUES (?, ?, ?, ?, ?, ?, ?)", ("r1", str(p), "done", "", "", "", time.time()))
        result = self.command("poll")
        self.assertEqual(result["items"], [])
        self.assertEqual(result["counts"]["external_done"], 1)

    def test_concurrent_checks_claim_only_once(self) -> None:
        self.command("init")
        self.transcript("new")
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.command("poll"), range(2)))
        self.assertEqual(sum(len(r["items"]) for r in results), 1)

    def test_native_body_confirmed_across_auto_discovered_projects_dir(self) -> None:
        projects_dir = self.root / "projects" / "Users-demo-workspace"
        projects_dir.mkdir(parents=True)
        self.cfg["auto_discover_session_dir"] = True
        self.config_path.write_text(json.dumps(self.cfg), encoding="utf-8")
        self.command("init")
        self.transcript("new")
        item = self.command("poll")["items"][0]
        self.result(item, sid="auto-proj-sid", write_jsonl=False)
        with sqlite3.connect(self.wb) as c:
            original = json.loads(c.execute("SELECT runs_json FROM automation_runs").fetchone()[0])
            body = original[0]["output"]
            original[0]["output"] = "摘要通知"
            c.execute("UPDATE automation_runs SET runs_json = ?", (json.dumps(original),))
        # 尚未落盘会话文件且摘要不含 BEGIN/END 标记，不误确认
        self.assertEqual(self.command("reconcile")["counts"]["claimed"], 1)
        record = {"type": "message", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": body}]}
        (projects_dir / "auto-proj-sid.jsonl").write_text(json.dumps(record, ensure_ascii=False) + "\n", encoding="utf-8")
        self.assertEqual(self.command("reconcile")["counts"].get("done", 0), 1)

    def test_setup_bind_and_vmr_cli_subcommand(self) -> None:
        vmr_home = self.root / "vmr_home"
        cfg_toml = vmr_home / "config.toml"
        save_config_dict(
            cfg_toml,
            {
                "output_dir": str(vmr_home / "output"),
                "transcriber": {"provider": "command-asr", "command": ["echo", "ok"]},
                "analyzer": {"auto_provider": "workbuddy-poller"},
            },
        )
        ok_combo, _ = validate_provider_combo("command-asr", "workbuddy-poller")
        self.assertTrue(ok_combo)
        ok_bad, _ = validate_provider_combo("antigravity-flash", "workbuddy-poller")
        self.assertFalse(ok_bad)

        with sqlite3.connect(self.wb) as c:
            c.execute(
                "INSERT INTO automations VALUES (?, ?, ?, ?, ?, ?)",
                ("auto-id-999", "新转录自动分析（每小时）", "vmr workbuddy-poller poll", "ACTIVE", None, time.time()),
            )
        vcfg = load_config(cfg_toml, vmr_home=vmr_home)
        setup_res = setup_workbuddy_poller(vcfg, workbuddy_db=self.wb)
        self.assertTrue(setup_res["ok"])
        self.assertEqual(setup_res["automation_id"], "auto-id-999")

        active_p = Path(setup_res["active_config_path"])
        bind_res = bind_workbuddy_automation(active_p, "bound-id-888")
        self.assertEqual(bind_res["automation_id"], "bound-id-888")
        rc = vmr_main(["workbuddy-poller", "--config", str(active_p), "status"])
        self.assertEqual(rc, 0)

    def test_safe_rmtree_local_asr_detect_and_voiceprint_cli(self) -> None:
        from unittest import mock
        from voice_review.cli import _detect_local_asr_tools, main as vmr_main
        from voice_review.config import safe_rmtree
        from voice_review.state import StateStore

        # 1. safe_rmtree 清理 >60 个切片文件时不调用 shutil.rmtree，彻底避开批量删除守卫
        clips_dir = self.root / "bulk_clips"
        (clips_dir / "nested").mkdir(parents=True)
        for idx in range(65):
            (clips_dir / "nested" / f"seg_{idx:03d}.mp3").write_bytes(b"mp3")
        with mock.patch("shutil.rmtree", side_effect=AssertionError("should not call shutil.rmtree")):
            safe_rmtree(clips_dir)
        self.assertFalse(clips_dir.exists())

        # 2. _detect_local_asr_tools 自动探测 <vmr_home>/local-asr/venv/bin/mlx-qwen3-asr 与模型目录
        vmr_home = self.root / "vmr_home"
        out_dir = self.root / "out"
        fake_bin = vmr_home / "local-asr" / "venv" / "bin" / "mlx-qwen3-asr"
        fake_bin.parent.mkdir(parents=True, exist_ok=True)
        fake_bin.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        fake_bin.chmod(0o755)
        (vmr_home / "local-asr" / "models" / "Qwen3-ASR-1.7B-8bit").mkdir(parents=True, exist_ok=True)
        detected = _detect_local_asr_tools(vmr_home)
        self.assertTrue(any("Qwen3-ASR-1.7B-8bit" in item for item in detected), detected)

        # 3. vmr voiceprint confirm 一行命令零样音入库并干净替换转录稿与分析稿代号及待确认尾标
        cfg_file = vmr_home / "config.toml"
        cfg_file.write_text(
            f'output_dir = "{out_dir}"\n'
            f'state_db = "{vmr_home / "state" / "state.sqlite"}"\n'
            f'voiceprints_path = "{vmr_home / "voiceprints.json"}"\n',
            encoding="utf-8",
        )
        t_md = self.source / "demo｜转录稿.md"
        a_md = out_dir / "demo｜分析稿.md"
        t_md.parent.mkdir(parents=True, exist_ok=True)
        a_md.parent.mkdir(parents=True, exist_ok=True)
        t_md.write_text("- SPEAKER_00 -> 未知/外部说话人\n## 00:00:00 **SPEAKER_00**\n你好\n", encoding="utf-8")
        a_md.write_text("说话人: SPEAKER_00（身份均未登记）\n- 观点（SPEAKER_00，身份待确认）：你好\n", encoding="utf-8")

        store = StateStore(vmr_home / "state" / "state.sqlite")
        store.upsert_discovered(
            recording_id="drop_vp_cli",
            filename="demo.m4a",
            title="demo",
            recorded_at="2026-11-30T16:00:00+08:00",
            recorded_date="2026-11-30",
            duration_sec=20.0,
            source_kind="drop_folder",
            audio_path="/tmp/demo.m4a",
        )
        store.update("drop_vp_cli", status="done", transcript_path=str(t_md), analysis_path=str(a_md))
        store.set_meta(
            "unmatched_vp:drop_vp_cli",
            json.dumps([{"sid": "SPEAKER_00", "talk_sec": 15.0, "embedding": [0.1, 0.2, 0.3, 0.4]}]),
        )

        rc = vmr_main(["--vmr-home", str(vmr_home), "voiceprint", "confirm", "SPEAKER_00=老张"])
        self.assertEqual(rc, 0)
        vp_saved = json.loads((vmr_home / "voiceprints.json").read_text(encoding="utf-8"))
        self.assertIn("老张", vp_saved)
        self.assertIn("**老张**", t_md.read_text(encoding="utf-8"))
        a_after = a_md.read_text(encoding="utf-8")
        self.assertIn("说话人: 老张\n", a_after)
        self.assertIn("（老张）：你好", a_after)


if __name__ == "__main__":
    unittest.main()
