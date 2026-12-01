"""专项测试：复用工位调优、60并发创建竞态自愈、agy 独立池执行、hub 自动发现与词表幻觉过滤。"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest import mock

from voice_review.agent_bridge import discover_antigravity_hub_env
from voice_review.config import load_config, save_config_dict, validate_provider_combo
from voice_review.segmenter import Segment
from voice_review.transcribers import (
    AntigravityFlashTranscriber,
    PreparedAudioJob,
    is_glossary_hallucination,
)
from voice_review.workflow_builder import (
    compute_auto_worker_pool_size,
    render_workflow_script,
)


def _make_exec(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    os.chmod(path, stat.S_IRWXU)
    return path


class TestPoolAndAgyIsolatedRunner(unittest.TestCase):
    def test_balanced_pool_and_high_concurrency_60_override(self) -> None:
        self.assertEqual(compute_auto_worker_pool_size(40, max_concurrency=25, worker_pool_size=0), 6)
        self.assertEqual(compute_auto_worker_pool_size(80, max_concurrency=60, worker_pool_size=60), 60)

    def test_cascade_create_race_fast_retry_and_no_subagent_probe_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            mp = Path(tmp) / "manifest.json"
            segs = [
                {"seg_id": "S001", "sid": "SPEAKER_00", "speaker_label": "甲", "hms_start": "00:00:01", "hms_end": "00:00:04", "dur": 3.0, "mp3_path": str(Path(tmp) / "a.mp3")}
            ]
            mp.write_text(
                json.dumps({"transcript_path": str(Path(tmp) / "t.md"), "clips_dir": tmp, "segments": segs, "batches": [segs]}),
                encoding="utf-8",
            )
            script = render_workflow_script(mp, max_concurrency=60, worker_pool_size=60, max_turns_per_worker=6)
            defs_part = script.split("\nt_total = time.monotonic()")[0]
            calls = {"n": 0}
            slept: list[float] = []

            def fake_agent(prompt, schema=None, role="", type_name="self", model="flash"):
                class _H:
                    def __call__(self, tp, ts=None):
                        async def _inner():
                            calls["n"] += 1
                            if calls["n"] == 1:
                                raise RuntimeError('WorkflowError: failed to create agent conversation: holds cascade ID "abc"')
                            return {"batch_id": "B01", "items": [{"seg_id": "S001", "text": "测试通过"}]}
                        return _inner()
                return _H()

            ns: dict = {"log": lambda *a: None, "agent": fake_agent}
            exec(compile(defs_part, "wf60.py", "exec"), ns)

            orig_sleep = asyncio.sleep

            async def track_sleep(sec):
                slept.append(sec)
                await orig_sleep(0)

            ns["asyncio"].sleep = track_sleep

            async def _go():
                wt = await ns["select_worker_type"]()
                self.assertEqual(wt, "self")
                self.assertEqual(calls["n"], 0)
                pool = ns["ReusableWorkerPool"](2, wt, max_turns=6)
                ok, items, _ = await ns["_invoke_with_retry"]("B01", segs, {}, wt, pool=pool)
                pool.close()
                return ok, items

            ok, items = asyncio.run(_go())
            self.assertTrue(ok)
            self.assertEqual(items[0]["text"], "测试通过")
            self.assertTrue(any(s < 2.0 for s in slept))

    def test_run_v2_via_agy_cli_and_antigravity_transcriber_direct_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_agy = _make_exec(
                root / "fake_agy.py",
                """#!/usr/bin/env python3
import json, os, re, sys
from pathlib import Path
assert os.environ.get("CODEBUDDY_SESSION_ID") == "host-session-preserved"
joined = " ".join(sys.argv[1:])
assert "--dangerously-skip-permissions" not in joined
m = re.search(r'ScriptPath="([^"]+)"', joined)
wf = Path(m.group(1))
manifest = json.loads((wf.parent / "manifest_v2.json").read_text(encoding="utf-8"))
tp = Path(manifest["transcript_path"])
tp.parent.mkdir(parents=True, exist_ok=True)
tp.write_text("# 测试｜转录稿\\n\\n## 00:00:01 甲\\n独立池完成\\n> [语气] 干脆\\n", encoding="utf-8")
(wf.parent / "v2_result.json").write_text(
    json.dumps({"ok": True, "run_id": os.environ.get("VMR_RUN_ID", ""), "transcript_path": str(tp), "turns": 1, "failed_batches": []}),
    encoding="utf-8",
)
print(json.dumps({"status": "SUCCESS", "response": "V2_CLI_DONE"}))
""",
            )
            cfg_p = root / "config.toml"
            save_config_dict(
                cfg_p,
                {
                    "output_dir": str(root / "out"),
                    "transcriber": {
                        "provider": "antigravity-flash",
                        "use_agy_cli": True,
                        "agy_bin": str(fake_agy),
                        "agy_model": "Gemini 4 Neon (Medium)",
                    },
                    "analyzer": {"auto_provider": "codex-cli"},
                    "v2": {"max_concurrency": 60, "worker_pool_size": 60, "max_turns_per_worker": 6},
                },
            )
            cfg = load_config(cfg_p, vmr_home=root)
            ok_combo, _ = validate_provider_combo(cfg.transcriber_provider, cfg.analyzer_auto_provider, use_agy_cli=True)
            self.assertTrue(ok_combo)

            seg = Segment(
                seg_id="S001", sid="SPEAKER_00", speaker_label="甲", confirmed=False,
                true_start=0.0, true_end=3.0, cut_start=0.0, cut_end=3.0, dur=3.0,
                hms_start="00:00:00", hms_end="00:00:03", mp3_path=str(root / "c.mp3"),
            )
            from datetime import datetime
            job = PreparedAudioJob(
                job_dir=root / "job1",
                audio_path=root / "a.m4a",
                transcript_path=root / "out" / "t.md",
                title="测试",
                recorded_at=datetime.now().astimezone(),
                speakers_summary="- SPEAKER_00",
                segments=[seg],
                batches=[[seg]],
                duration_sec=3.0,
            )
            with mock.patch.dict(os.environ, {"CODEBUDDY_SESSION_ID": "host-session-preserved"}):
                out = AntigravityFlashTranscriber(cfg).transcribe(job)
            self.assertEqual(out.mode, "direct")
            self.assertIsNone(out.workflow_script_path)
            self.assertIn("[语气] 干脆", out.transcript_path.read_text(encoding="utf-8"))

    def test_hub_discovery_and_glossary_hallucination_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hdir = Path(tmp)
            (hdir / "hub_12345.json").write_text(
                json.dumps({"pid": os.getpid(), "httpPort": 64999, "csrfToken": "tok-xyz", "lsVersion": "2.34.0"}),
                encoding="utf-8",
            )
            env = discover_antigravity_hub_env({"HOME": tmp, "CODEBUDDY_SESSION_ID": "keep-safe"}, hub_dir=hdir)
            self.assertEqual(env["ANTIGRAVITY_LS_ADDRESS"], "127.0.0.1:64999")
            self.assertEqual(env["ANTIGRAVITY_CSRF_TOKEN"], "tok-xyz")
            self.assertEqual(env["CODEBUDDY_SESSION_ID"], "keep-safe")

        glossary = "AI 落地\n系统重构\n接口文档\n报价\nFDE\nERP\nBOM\n里程碑\n现场交付\n验收标准"
        halluc = "AI 落地，系统重构，接口文档，报价，FDE，ERP，BOM，里程碑，现场交付，验收标准。"
        normal = "我们明天去跟客户对齐一下系统重构的报价和验收标准，看看能不能下周进场。"
        self.assertTrue(is_glossary_hallucination(halluc, glossary))
        self.assertFalse(is_glossary_hallucination(normal, glossary))

    def test_agy_cli_defaults_unattended_flag_mcp_settings_and_doctor_probe(self) -> None:
        from voice_review.cli import _cmd_doctor
        from voice_review.mcp_server import McpStdioServer
        from voice_review.workflow_builder import DEFAULT_AGY_MODEL, resolve_agy_unattended_flag
        import io
        from contextlib import redirect_stdout

        self.assertEqual(DEFAULT_AGY_MODEL, "Gemini 4 Neon (Medium)")
        self.assertFalse(resolve_agy_unattended_flag({}))
        self.assertFalse(resolve_agy_unattended_flag({"allow_unattended_permissions": "false"}))
        self.assertFalse(resolve_agy_unattended_flag({"agy_allow_unattended": "false"}))
        self.assertTrue(resolve_agy_unattended_flag({"allow_unattended_permissions": True}))
        self.assertTrue(resolve_agy_unattended_flag({"agy_allow_unattended": True}))
        self.assertFalse(resolve_agy_unattended_flag({"allow_unattended_permissions": False, "agy_allow_unattended": True}))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_p = root / "config.toml"
            save_config_dict(cfg_p, {"output_dir": str(root / "out")})
            cfg = load_config(cfg_p, vmr_home=root)
            self.assertEqual(cfg.model, "gemini-4-neon-high")
            self.assertEqual(cfg.segmenter.batch_max_segments, 12)
            self.assertAlmostEqual(cfg.segmenter.batch_max_speech_sec, 90.0)
            self.assertEqual(cfg.segmenter.agent_timeout_sec, 180)

            srv = McpStdioServer(cfg)
            st_res, st_err = srv._call_tool("vmr_status", {})
            self.assertFalse(st_err)
            self.assertIn("agy_cli_ready", st_res)
            self.assertEqual(st_res["agy_model"], "Gemini 4 Neon (Medium)")
            self.assertFalse(st_res["use_agy_cli"])

            upd_res, upd_err = srv._call_tool(
                "vmr_update_settings",
                {
                    "transcriber_provider": "antigravity-flash",
                    "use_agy_cli": True,
                    "allow_unattended_permissions": True,
                    "analyzer_auto_provider": "codex-cli",
                },
            )
            self.assertFalse(upd_err, upd_res)
            self.assertTrue(upd_res["use_agy_cli"])
            self.assertEqual(upd_res["agy_model"], "Gemini 4 Neon (Medium)")
            reloaded = load_config(cfg_p, vmr_home=root)
            self.assertTrue(reloaded.transcriber_settings.get("use_agy_cli"))
            self.assertTrue(reloaded.transcriber_settings.get("allow_unattended_permissions"))
            self.assertEqual(reloaded.analyzer_auto_provider, "codex-cli")

            # doctor 即使在 use_agy_cli=False 时也应主动展示 Antigravity CLI (agy) 探测行
            buf = io.StringIO()
            with redirect_stdout(buf):
                _cmd_doctor(cfg)
            self.assertIn("Antigravity CLI 独立听写 (agy)", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
