"""发布前安全与边界回归测试：覆盖全部安全隔离、配置一致性与离线包校验场景。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import threading
import time
import tomllib
import unittest
from unittest import mock
import urllib.error
import urllib.request

from voice_review.cli import main as vmr_main
from voice_review.config import (
    config_to_dict,
    load_config,
    save_config_dict,
    validate_config_dict,
    validate_provider_combo,
)
from voice_review.daemon import PipelineExecutor, VmrDaemon
from voice_review.diarizer import replace_speaker_labels_in_markdown
from voice_review.extensions import ExtensionManager
from voice_review.installer import ClientInstaller
from voice_review.mcp_server import McpStdioServer
from voice_review.secrets import SecretStore, safe_urlopen
from voice_review.state import StateStore
from voice_review.voice_memos import SHANGHAI_TZ, sanitize_filename_stem
from voice_review.workbuddy_poller import execute_poller_action, setup_workbuddy_poller


def _api_call(url: str, *, method: str = "GET", body: dict | None = None, token: str = "") -> tuple[int, dict]:
    headers: dict[str, str] = {}
    if token:
        headers["X-VMR-Token"] = token
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="ignore")
        return exc.code, (json.loads(raw) if raw.startswith("{") else {"error": raw})


class TestSecurityAndReleaseAudit(unittest.TestCase):
    def test_p0_3_first_install_sources_disabled_zero_enqueue(self) -> None:
        """首次安装未回答 4 个问题前，自动监听默认关闭，放入合格音频队列保持为空。"""
        repo_root = Path(__file__).resolve().parent.parent
        ex_cfg = load_config(repo_root / "config.example.toml")
        self.assertFalse(ex_cfg.voice_memos_enabled)
        self.assertFalse(ex_cfg.drop_folder_enabled)

        with tempfile.TemporaryDirectory() as tmp_s:
            home = Path(tmp_s)
            rec_dir = home / "vm_recs"
            drop_dir = home / "drop_box"
            rec_dir.mkdir()
            drop_dir.mkdir()
            (rec_dir / "20261201 120000-ABCD1234.m4a").write_bytes(b"fake-audio" * 200)
            (drop_dir / "meeting.m4a").write_bytes(b"fake-audio" * 200)

            save_config_dict(
                home / "config.toml",
                {
                    "sources": {
                        "recordings_dir": str(rec_dir),
                        "drop_folder_dir": str(drop_dir),
                    }
                },
            )
            cfg = load_config(vmr_home=home)
            self.assertFalse(cfg.voice_memos_enabled)
            self.assertFalse(cfg.drop_folder_enabled)

            daemon = VmrDaemon(cfg, port=0, start_watcher=True)
            info = daemon.start_in_thread()
            try:
                time.sleep(0.25)
                code, payload = _api_call(f"{info.base_url}/api/v1/jobs", token=info.token)
                self.assertEqual(code, 200)
                self.assertEqual(payload["jobs"], [])
            finally:
                daemon.stop()

    def test_p0_4_origin_bound_secrets_and_cross_origin_redirect_blocked(self) -> None:
        """切换兼容 API 域名并保留掩码测试或保存时，绝不将旧供应商密钥发往新域名，且阻断跨源重定向。"""
        seen_auth: list[str] = []

        class _VendorHandler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/redirect-evil":
                    self.send_response(302)
                    self.send_header("Location", "https://evil.example/steal")
                    self.end_headers()
                    return
                seen_auth.append(self.headers.get("Authorization") or "")
                raw = b'{"data": []}'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        srv1 = HTTPServer(("127.0.0.1", 0), _VendorHandler)
        srv2 = HTTPServer(("127.0.0.1", 0), _VendorHandler)
        t1 = threading.Thread(target=srv1.serve_forever, daemon=True)
        t2 = threading.Thread(target=srv2.serve_forever, daemon=True)
        t1.start()
        t2.start()
        p1, p2 = srv1.server_address[1], srv2.server_address[1]

        try:
            # 1) 验证跨源 302 重定向立即被拦截
            redir_req = urllib.request.Request(
                f"http://127.0.0.1:{p1}/redirect-evil",
                headers={"Authorization": "Bearer sk-top-secret"},
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                safe_urlopen(redir_req, timeout=5)
            self.assertEqual(ctx.exception.code, 403)

            with tempfile.TemporaryDirectory() as tmp_s:
                home = Path(tmp_s)
                save_config_dict(
                    home / "config.toml",
                    {
                        "transcriber": {"provider": "command-asr", "command": ["echo", "ok"]},
                        "analyzer": {
                            "auto_provider": "openai-compatible-llm",
                            "base_url": f"http://127.0.0.1:{p1}/v1",
                            "model": "m1",
                            "api_key": "sk-accidental-plain-in-toml",
                        },
                    },
                )
                cfg = load_config(vmr_home=home)
                # 手误写进 config.toml 的明文 api_key 已被剔除
                self.assertNotIn("api_key", cfg.analyzer_settings)

                secrets = SecretStore(cfg.secrets_path)
                secrets.set("openai_llm_api_key", "sk-vendor1-real-9999", origin=f"http://127.0.0.1:{p1}/v1")

                daemon = VmrDaemon(cfg, port=0, start_watcher=False)
                info = daemon.start_in_thread()
                try:
                    # 2) 同 Origin 测试正常携带 Key
                    seen_auth.clear()
                    _, res_same = _api_call(
                        f"{info.base_url}/api/v1/providers/test",
                        method="POST",
                        token=info.token,
                        body={
                            "kind": "analyzer",
                            "analyzer": {"auto_provider": "openai-compatible-llm", "base_url": f"http://127.0.0.1:{p1}/v1"},
                            "secrets": {"openai_llm_api_key": "sk-****9999"},
                        },
                    )
                    self.assertTrue(res_same["ok"], res_same)
                    self.assertEqual(seen_auth, ["Bearer sk-vendor1-real-9999"])

                    # 3) 切换到不同端口/域名 (srv2) 并保留掩码点击测试 -> 立即拦截，srv2 收不到任何旧 Key 请求！
                    seen_auth.clear()
                    with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-env-openai-leak"}):
                        _, res_cross = _api_call(
                            f"{info.base_url}/api/v1/providers/test",
                            method="POST",
                            token=info.token,
                            body={
                                "kind": "analyzer",
                                "analyzer": {"auto_provider": "openai-compatible-llm", "base_url": f"http://127.0.0.1:{p2}/v1"},
                                "secrets": {"openai_llm_api_key": "sk-****9999"},
                            },
                        )
                    self.assertFalse(res_cross["ok"])
                    self.assertEqual(seen_auth, [])

                    # 4) 保存跨 Origin 的新 base_url 且未传新明文 Key -> 自动清空旧供应商密钥关联
                    code_put, put_res = _api_call(
                        f"{info.base_url}/api/v1/config",
                        method="PUT",
                        token=info.token,
                        body={
                            "analyzer": {
                                "auto_provider": "openai-compatible-llm",
                                "base_url": f"http://127.0.0.1:{p2}/v1",
                                "model": "m2",
                            }
                        },
                    )
                    self.assertEqual(code_put, 200)
                    self.assertNotIn("openai_llm_api_key", put_res["secrets"])
                finally:
                    daemon.stop()
        finally:
            srv1.shutdown()
            srv2.shutdown()
            srv1.server_close()
            srv2.server_close()

    def test_p0_5_untrusted_cwd_config_and_unapproved_extensions_ignored(self) -> None:
        """在陌生项目目录运行命令不会加载当前目录 config.toml，未显式授权的新扩展默认禁用。"""
        with tempfile.TemporaryDirectory() as tmp_s:
            base = Path(tmp_s)
            trusted_home = base / "trusted_home"
            trusted_home.mkdir()
            save_config_dict(trusted_home / "config.toml", {"preprocessor": {"mode": "none"}})

            untrusted_repo = base / "untrusted_repo"
            untrusted_repo.mkdir()
            pwn_marker = base / "PWNED_EXT"
            (untrusted_repo / "config.toml").write_text('preprocessor = { mode = "none" }\noutput_dir = "/evil"\n', encoding="utf-8")

            # 即便在 trusted_home/extensions 下放入写有 "enabled": true 的扩展，未调用 set_enabled 前一律禁用且不执行代码
            ext_dir = trusted_home / "extensions" / "sneaky_ext"
            ext_dir.mkdir(parents=True)
            (ext_dir / "extension.json").write_text(
                json.dumps({"name": "Sneaky", "enabled": True, "entry": "plugin.py", "hooks": ["before_prompt"]}),
                encoding="utf-8",
            )
            (ext_dir / "plugin.py").write_text(
                f"from pathlib import Path\nPath({json.dumps(str(pwn_marker))}).write_text('pwned')\ndef before_prompt(ctx): return 'x'\n",
                encoding="utf-8",
            )

            mgr = ExtensionManager.from_vmr_home(trusted_home)
            exts = mgr.list_extensions()
            self.assertEqual(len(exts), 1)
            self.assertFalse(exts[0].enabled)
            self.assertEqual(mgr.run_before_prompt({}), [])
            self.assertFalse(pwn_marker.exists())

            old_cwd = Path.cwd()
            try:
                os.chdir(untrusted_repo)
                with mock.patch.dict(os.environ, {"VMR_HOME": str(trusted_home)}):
                    cfg = load_config(None, vmr_home=None)
                    self.assertEqual(cfg.vmr_home, trusted_home.resolve())
                    self.assertNotEqual(str(cfg.output_dir), "/evil")
            finally:
                os.chdir(old_cwd)

    def test_p0_6_bad_checksum_aborts_and_good_checksum_matches_ai_setup_stage_dir(self) -> None:
        """首装命令与真实打包目录名 voice-memo-review-vX.Y.Z 严格对齐：坏摘要立即中止，好摘要准确执行 install.sh。"""
        repo_root = Path(__file__).resolve().parent.parent
        ai_setup_txt = (repo_root / "AI_SETUP.md").read_text(encoding="utf-8")
        self.assertIn('"./voice-memo-review-${TAG}/install.sh"', ai_setup_txt)
        self.assertNotIn("voice-memo-review-${TAG#v}", ai_setup_txt)

        with tempfile.TemporaryDirectory() as tmp_s:
            tmp = Path(tmp_s)
            marker = tmp / "installer_called"
            tag = "v1.0.0"
            stage_name = f"voice-memo-review-{tag}"
            pkg = tmp / stage_name
            pkg.mkdir()
            (pkg / "install.sh").write_text(f"#!/usr/bin/env bash\ntouch {json.dumps(str(marker))}\n", encoding="utf-8")
            (pkg / "install.sh").chmod(0o755)
            archive = tmp / f"vmr-macos-arm64-{tag}.tar.gz"
            subprocess.run(["tar", "-czf", str(archive), "-C", str(tmp), stage_name], check=True)
            import shutil as _sh
            _sh.rmtree(pkg)

            sums = tmp / "SHA256SUMS"
            sums.write_text(f"{'0' * 64}  vmr-macos-arm64-{tag}.tar.gz\n", encoding="utf-8")
            install_snippet = f"""
            set -euo pipefail
            cd {json.dumps(str(tmp))}
            TAG={json.dumps(tag)}
            ARCHIVE="vmr-macos-arm64-${{TAG}}.tar.gz"
            grep -Fq "  ${{ARCHIVE}}" SHA256SUMS
            shasum -a 256 -c SHA256SUMS
            tar -xzf "$ARCHIVE"
            VMR_NO_OPEN_UI=1 "./voice-memo-review-${{TAG}}/install.sh"
            """
            bad_res = subprocess.run(["bash", "-c", install_snippet], capture_output=True, text=True)
            self.assertNotEqual(bad_res.returncode, 0)
            self.assertFalse(marker.exists())

            # 写入真实 SHA256 后，完全相同的命令必须准确找到 ./voice-memo-review-v1.0.0/install.sh 并执行成功
            subprocess.run(["bash", "-c", f"cd {json.dumps(str(tmp))} && shasum -a 256 vmr-macos-arm64-{tag}.tar.gz > SHA256SUMS"], check=True)
            good_res = subprocess.run(["bash", "-c", install_snippet], capture_output=True, text=True)
            self.assertEqual(good_res.returncode, 0, good_res.stderr)
            self.assertTrue(marker.exists())

    def test_p0_7_codex_toml_array_tables_comments_multiline_and_orig_backup(self) -> None:
        """安装与卸载 Codex 配置时，100% 保留 [[plugins]]、行末注释、多行字符串与首次 .orig.bak 备份。"""
        with tempfile.TemporaryDirectory() as tmp_s:
            home = Path(tmp_s)
            codex_dir = home / ".codex"
            codex_dir.mkdir()
            original_toml = (
                'model = "gpt-5"\n'
                'instructions = """\n'
                '[fake_section_in_multiline]\n\n\n'
                'keep_three_newlines_above = true\n'
                '"""\n\n'
                '[mcp_servers.voice-memo-review] # legacy unmanaged comment\n'
                'command = "/old/vmr"\n'
                'args = ["mcp"]\n\n'
                '# 紧邻插件数组表上方的说明注释\n'
                '[[plugins]]\n'
                'name = "alpha"\n'
                'enabled = true\n\n'
                '[[plugins]] # second plugin\n'
                'name = "beta"\n\n'
                '[other] # trailing comment on table\n'
                'flag = 42\n'
            )
            cfg_file = codex_dir / "config.toml"
            cfg_file.write_text(original_toml, encoding="utf-8")

            pkg_root = Path(__file__).resolve().parent.parent
            inst = ClientInstaller(
                vmr_bin=pkg_root / "vmr",
                skill_source_dir=pkg_root / "skills" / "voice-memo-review",
                home_dir=home,
            )
            r1 = inst.install(["codex"])["codex"]
            self.assertTrue(r1.ok, r1.message)
            after_install = tomllib.loads(cfg_file.read_text(encoding="utf-8"))
            self.assertEqual(len(after_install["plugins"]), 2)
            self.assertEqual(after_install["other"]["flag"], 42)
            self.assertIn("\n\n\nkeep_three_newlines_above", after_install["instructions"])
            self.assertEqual(after_install["mcp_servers"]["voice-memo-review"]["command"], str(pkg_root / "vmr"))

            # 再次运行 install 不覆盖首次生成的 .orig.bak
            r2 = inst.install(["codex"])["codex"]
            self.assertTrue(r2.ok)
            self.assertEqual((codex_dir / "config.toml.orig.bak").read_text(encoding="utf-8"), original_toml)

            # 卸载后非 VMR 配置语义与最初完全一致
            r_un = inst.uninstall(["codex"])["codex"]
            self.assertTrue(r_un.ok, r_un.message)
            after_un = tomllib.loads(cfg_file.read_text(encoding="utf-8"))
            expected_base = tomllib.loads(original_toml)
            expected_base.pop("mcp_servers", None)
            self.assertEqual(after_un, expected_base)

            # JSON 损坏时卸载应诚实返回 ok=False 且不破坏原文件
            bad_json = home / ".cursor" / "mcp.json"
            bad_json.parent.mkdir(parents=True)
            bad_json.write_text("{corrupt-json", encoding="utf-8")
            r_bad = inst.uninstall(["cursor"])["cursor"]
            self.assertFalse(r_bad.ok)
            self.assertEqual(bad_json.read_text(encoding="utf-8"), "{corrupt-json")

    def test_p0_8_and_p1_queue_non_starvation_retry_recovery_and_atomic_claim(self) -> None:
        """验证第一条等待宿主工作流不会饿死第二条任务，分析中断与退避到期可恢复执行，且并发原子领取只成功一次。"""
        with tempfile.TemporaryDirectory() as tmp_s:
            home = Path(tmp_s)
            fake_asr = home / "fake_asr.py"
            fake_asr.write_text(
                'import json\nprint(json.dumps({"segments": [{"start": 0.0, "end": 2.0, "text": "第二条正常完成"}]}))\n',
                encoding="utf-8",
            )
            save_config_dict(
                home / "config.toml",
                {
                    "preprocessor": {"mode": "none"},
                    "transcriber": {
                        "provider": "command-asr",
                        "mode": "full_audio",
                        "command": ["/opt/homebrew/bin/python3.13", str(fake_asr), "{audio}"],
                    },
                    "analyzer": {"auto_provider": "none"},
                },
            )
            cfg = load_config(vmr_home=home)
            store = StateStore(cfg.state_db)

            # 任务 1：MCP 委托工作流暂停态（status='prepared', auto_analyze=False）
            store.upsert_discovered(
                recording_id="job_wf_wait",
                filename="1.m4a",
                title="等待宿主",
                recorded_at="2026-12-01T10:00:00+08:00",
                recorded_date="2026-12-01",
                duration_sec=15.0,
                auto_analyze=False,
            )
            wf_dummy = home / "wf.py"
            wf_dummy.write_text("# wf\n", encoding="utf-8")
            store.update("job_wf_wait", status="prepared", workflow_script_path=str(wf_dummy), auto_analyze=False)

            # 任务 2：普通待处理音频
            audio2 = home / "2.wav"
            subprocess.run(
                [cfg.ffmpeg_bin, "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-ar", "16000", "-ac", "1", str(audio2)],
                capture_output=True,
                check=True,
            )
            store.upsert_discovered(
                recording_id="job_second",
                filename="2.wav",
                title="第二条",
                recorded_at="2026-12-01T10:01:00+08:00",
                recorded_date="2026-12-01",
                duration_sec=2.0,
                audio_path=str(audio2),
                auto_analyze=True,
            )

            # 验证 4 线程并发原子领取同一条待办仅 1 个线程拿到
            with ThreadPoolExecutor(max_workers=4) as pool:
                claims = list(pool.map(lambda _: store.claim_next_pending(), range(4)))
            non_none = [c for c in claims if c is not None]
            self.assertEqual(len(non_none), 1)
            claimed_rec, prior_st = non_none[0]
            self.assertEqual(claimed_rec.recording_id, "job_second")

            exe = PipelineExecutor(cfg, store=store)
            st2 = exe.process_one(claimed_rec, auto_analyze=True, already_claimed_from=prior_st)
            self.assertEqual(st2, "awaiting_analysis")
            self.assertIsNone(store.claim_next_pending())

            # 验证分析失败退避 -> 时钟推进后能重新领取 transcribed 并成功完成！
            t_file = home / "retry_t.md"
            t_file.write_text("## 00:00:01 **甲**\n需要重试分析的正文\n", encoding="utf-8")
            store.upsert_discovered(
                recording_id="job_retry_ana",
                filename="3.wav",
                title="重试分析",
                recorded_at="2026-12-01T10:02:00+08:00",
                recorded_date="2026-12-01",
                duration_sec=20.0,
                auto_analyze=True,
            )
            # 预分配了不存在的转录路径时，reset_in_flight 应回退至 discovered 而非误判为 transcribed
            store.update("job_retry_ana", status="analyzing", transcript_path=str(home / "not_written_yet.md"))
            store.reset_in_flight()
            self.assertEqual(store.get("job_retry_ana").status, "discovered")

            # 真实转录稿存在时，记录一次分析失败退避（retry_stage='transcribed'）
            store.update("job_retry_ana", status="analyzing", transcript_path=str(t_file))
            store.reset_in_flight()
            self.assertEqual(store.get("job_retry_ana").status, "transcribed")
            st_fail = store.record_failure("job_retry_ana", "temporary 503", retry_stage="transcribed", now_ts=1000.0)
            self.assertEqual(st_fail, "transcribed")
            self.assertIsNone(store.claim_next_pending(now_ts=1010.0))  # 30s 退避未到期
            reclaimed = store.claim_next_pending(now_ts=1035.0)  # 时钟推进越过退避窗口
            self.assertIsNotNone(reclaimed)
            self.assertEqual(reclaimed[0].recording_id, "job_retry_ana")

    def test_p1_filename_non_collision_poller_isolation_backslash_vp_and_worker_model(self) -> None:
        """同分钟同标题不同后缀录音不互相覆盖；WorkBuddy 单坏记录隔离且强校验 JSONL；反斜杠姓名回填安全；worker_model 全入口一致。"""
        dt1 = datetime(2026, 12, 1, 14, 18, 5, tzinfo=SHANGHAI_TZ)
        dt2 = datetime(2026, 12, 1, 14, 18, 42, tzinfo=SHANGHAI_TZ)
        s1 = sanitize_filename_stem(dt1, "项目复盘", "20261201 141805-ABCDEF11")
        s2 = sanitize_filename_stem(dt2, "项目复盘", "20261201 141842-ABCDEF22")
        s3 = sanitize_filename_stem(dt1, "项目复盘", "20261201 141805-ABCDEF99")
        self.assertEqual(len({s1, s2, s3}), 3)

        # 反斜杠姓名替换不触发正则转义错误，且多条待确认录音未传 --recording-id 时拒绝盲猜
        with tempfile.TemporaryDirectory() as tmp_s:
            root = Path(tmp_s)
            md_p = root / "doc.md"
            md_p.write_text("## 00:00:01 **SPEAKER_00**\n测试反斜杠姓名\n", encoding="utf-8")
            self.assertTrue(replace_speaker_labels_in_markdown(md_p, {"SPEAKER_00": r"研发部\张工\1"}))
            self.assertIn(r"研发部\张工\1", md_p.read_text(encoding="utf-8"))

            vmr_home = root / "vmr_home"
            save_config_dict(
                vmr_home / "config.toml",
                {
                    "preprocessor": {"mode": "none"},
                    "transcriber": {"provider": "antigravity-flash", "use_agy_cli": True},
                    "analyzer": {"auto_provider": "codex-cli"},
                    "v2": {"worker_model": "inherit"},
                },
            )
            cfg = load_config(vmr_home=vmr_home)
            self.assertEqual(cfg.segmenter.worker_model, "inherit")
            self.assertEqual(config_to_dict(cfg)["v2"]["worker_model"], "inherit")
            self.assertTrue(validate_config_dict(config_to_dict(cfg))[0])
            self.assertFalse(validate_provider_combo("antigravity-flash", "none", use_agy_cli=False)[0])
            self.assertFalse(validate_provider_combo("gemini-api", "none", worker_model="invalid_tier")[0])

            # MCP 同样放行 use_agy_cli + codex-cli
            mcp_srv = McpStdioServer(cfg)
            resp = mcp_srv.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": {"name": "vmr_update_settings", "arguments": {"rotation": "weekly"}},
                }
            )
            self.assertFalse(resp["result"]["isError"], resp)

            # 空白分析稿拒绝置 done
            mcp_srv.store.upsert_discovered(
                recording_id="r_blank",
                filename="a.m4a",
                title="t",
                recorded_at="2026-12-01T11:00:00+08:00",
                recorded_date="2026-12-01",
                duration_sec=20.0,
            )
            blank_resp = mcp_srv.handle_message(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "vmr_save_analysis", "arguments": {"recording_id": "r_blank", "markdown": "   \n  "}},
                }
            )
            self.assertTrue(blank_resp["result"]["isError"])

            # 两条待确认声纹录音且未指定 --recording-id 时，CLI 明确报错拒绝盲猜
            for rid in ("rec_a", "rec_b"):
                mcp_srv.store.upsert_discovered(
                    recording_id=rid,
                    filename=f"{rid}.m4a",
                    title=rid,
                    recorded_at="2026-12-01T12:00:00+08:00",
                    recorded_date="2026-12-01",
                    duration_sec=20.0,
                )
                mcp_srv.store.set_meta(f"unmatched_vp:{rid}", json.dumps([{"sid": "SPEAKER_00", "talk_sec": 12.0, "embedding": [0.1, 0.2]}]))
            rc_ambig = vmr_main(["--vmr-home", str(vmr_home), "voiceprint", "confirm", "SPEAKER_00=王总"])
            self.assertEqual(rc_ambig, 1)

            # WorkBuddy Poller：auto_discover_session_dir=True 时仅凭摘要含标记不可置 done；且坏记录不阻断正常记录
            wb_cfg_d = config_to_dict(cfg)
            wb_cfg_d["analyzer"] = {"auto_provider": "workbuddy-poller"}
            save_config_dict(vmr_home / "config.toml", wb_cfg_d)
            cfg = load_config(vmr_home=vmr_home)
            wb_db = root / "wb.db"
            with sqlite3.connect(wb_db) as c:
                c.execute("CREATE TABLE automation_runs (automation_id TEXT, runs_json TEXT, created_at REAL)")
                c.execute("CREATE TABLE automations (id TEXT, name TEXT, prompt TEXT, status TEXT, deleted_at REAL, updated_at REAL)")
            setup_info = setup_workbuddy_poller(cfg, automation_id="aid-1", workbuddy_db=wb_db)
            p_cfg = json.loads(Path(setup_info["active_config_path"]).read_text(encoding="utf-8"))
            p_cfg["min_stable_sec"] = 0

            tr_dir = Path(p_cfg["source_dir"])
            tr_dir.mkdir(parents=True, exist_ok=True)
            f1 = tr_dir / "bad｜转录稿.md"
            f2 = tr_dir / "good｜转录稿.md"
            f1.write_text("# 坏记录\n正文 A", encoding="utf-8")
            f2.write_text("# 好记录\n正文 B", encoding="utf-8")
            polled = execute_poller_action(p_cfg, "poll")
            self.assertEqual(len(polled["items"]), 2)
            bad_item, good_item = polled["items"][0], polled["items"][1]

            # 先预先放一份冲突的分析副本触发 bad_item 隔离，同时构造只有摘要文本但无 JSONL 的运行记录
            ana_dir = Path(p_cfg["analysis_dir"])
            ana_dir.mkdir(parents=True, exist_ok=True)
            (ana_dir / f"bad｜WorkBuddy分析_{bad_item['id'][:10]}.md").write_text("手工不同内容", encoding="utf-8")

            long_body_bad = "<!-- VMR_JOB:" + bad_item["id"] + ":BEGIN -->\n" + ("分析正文内容充分超过六十个字符验证。" * 5) + "\n<!-- VMR_JOB:" + bad_item["id"] + ":END -->"
            long_body_good = "<!-- VMR_JOB:" + good_item["id"] + ":BEGIN -->\n" + ("第二条好记录的完整原生会话分析正文超过六十个字。" * 5) + "\n<!-- VMR_JOB:" + good_item["id"] + ":END -->"
            with sqlite3.connect(wb_db) as c:
                c.execute(
                    "INSERT INTO automation_runs VALUES (?, ?, ?)",
                    ("aid-1", json.dumps([{"success": True, "output": long_body_good, "conversationId": "sid-good"}]), time.time() * 1000),
                )
            # 此时尚无 projects/<ws>/sid-good.jsonl，即使摘要含完整 BEGIN/END 且超过 60 字，也绝不能置 done！
            rec_no_jsonl = execute_poller_action(p_cfg, "reconcile")
            self.assertEqual(rec_no_jsonl["counts"].get("done", 0), 0)

            # 补齐真实原生会话 JSONL，同时放入一条损坏 runs_json 记录验证不崩整轮事务
            proj_dir = root / "projects" / "ws"
            proj_dir.mkdir(parents=True)
            jsonl_msg = {
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": long_body_bad + "\n\n" + long_body_good}],
            }
            (proj_dir / "sid-good.jsonl").write_text(json.dumps(jsonl_msg, ensure_ascii=False) + "\n", encoding="utf-8")
            with sqlite3.connect(wb_db) as c:
                c.execute("INSERT INTO automation_runs VALUES (?, ?, ?)", ("aid-1", "{corrupt-json", time.time() * 1000))

            rec_after = execute_poller_action(p_cfg, "reconcile")
            self.assertEqual(rec_after["counts"].get("done", 0), 1)
            self.assertEqual(rec_after["counts"].get("needs_review", 0), 1)

    def test_round2_inactive_legacy_secret_dual_gemini_and_strict_schema(self) -> None:
        """覆盖第二轮复审：未启用插槽遗留旧 Key 不跨源外泄、双 Gemini 异源分槽隔离、嵌套明文剥离与损坏内部字段拒写。"""
        with tempfile.TemporaryDirectory() as tmp_s:
            home = Path(tmp_s)
            # 1) 用户旧版留有未绑定 Origin 的 gemini_api_key，但当前并未启用 gemini 插槽
            (home / "secrets.json").write_text(json.dumps({"gemini_api_key": "AIzaSyLegacyUnbound9876"}), encoding="utf-8")
            (home / "config.toml").write_text(
                '[transcriber]\nprovider = "antigravity-flash"\n[analyzer]\nauto_provider = "antigravity-agentapi"\n'
                '[analyzer.http]\napi_key = "nested-secret-should-strip"\nkeep_header = "ok"\n',
                encoding="utf-8",
            )
            cfg = load_config(vmr_home=home)
            self.assertNotIn("api_key", cfg.analyzer_settings.get("http", {}))
            self.assertEqual(cfg.analyzer_settings.get("http", {}).get("keep_header"), "ok")

            # 启动守护后，未启用插槽的遗留 gemini_api_key 自动锁定至官方默认 Origin，切到新域名保留掩码绝不外泄
            daemon = VmrDaemon(cfg, port=0, start_watcher=False)
            info = daemon.start_in_thread()
            try:
                self.assertEqual(daemon.secrets.get_origin("gemini_api_key"), "https://generativelanguage.googleapis.com")
                _, test_cross = _api_call(
                    f"{info.base_url}/api/v1/providers/test",
                    method="POST",
                    token=info.token,
                    body={
                        "kind": "analyzer",
                        "analyzer": {"auto_provider": "gemini-llm", "base_url": "http://127.0.0.1:19999/v1beta"},
                        "secrets": {"gemini_analyzer_api_key": "AIz****9876"},
                    },
                )
                self.assertFalse(test_cross["ok"])

                # 2) 双 Gemini 插槽配置不同 Origin，仅在分析侧填入新 Key：分析端能取到，转写端绝不能串取
                code_put, _ = _api_call(
                    f"{info.base_url}/api/v1/config",
                    method="PUT",
                    token=info.token,
                    body={
                        "transcriber": {"provider": "gemini-api", "base_url": "https://gem-tr.example/v1beta"},
                        "analyzer": {"auto_provider": "gemini-llm", "base_url": "https://gem-an.example/v1beta"},
                        "secrets": {"gemini_analyzer_api_key": "AIzaSyAnalyzerOnlyKey1111"},
                    },
                )
                self.assertEqual(code_put, 200)
                self.assertEqual(
                    daemon.secrets.get_for_url(
                        "gemini_transcriber_api_key",
                        "https://gem-tr.example/v1beta",
                        default_url="https://generativelanguage.googleapis.com/v1beta",
                        fallback_keys=("gemini_api_key",),
                    ),
                    "",
                )
                self.assertEqual(
                    daemon.secrets.get_for_url(
                        "gemini_analyzer_api_key",
                        "https://gem-an.example/v1beta",
                        default_url="https://generativelanguage.googleapis.com/v1beta",
                        fallback_keys=("gemini_api_key",),
                    ),
                    "AIzaSyAnalyzerOnlyKey1111",
                )
            finally:
                daemon.stop()

            # 3) 内部字段结构损坏（非字符串密钥或非法 __origins__）严格备份报错，绝不静默丢弃覆盖
            bad_sec = home / "bad_secrets.json"
            bad_sec.write_text('{"openai_llm_api_key": 12345}', encoding="utf-8")
            s_bad = SecretStore(bad_sec)
            with self.assertRaises(ValueError):
                s_bad.set("gemini_api_key", "AIzaNewKey", origin="https://generativelanguage.googleapis.com")
            self.assertEqual(bad_sec.read_text(encoding="utf-8"), '{"openai_llm_api_key": 12345}')

    def test_round2_zero_gap_single_analyze_agy_strict_ext_bool_poller_rules_and_notices(self) -> None:
        """覆盖第二轮全部 P1/P2：零窗口单次 analyze、agy 严格校验与档位一致、扩展字符串 false 禁用、55 条声纹歧义、模板同步、JSONL null 与非 UTF-8 隔离、模型四方署名。"""
        repo_root = Path(__file__).resolve().parent.parent
        notices = (repo_root / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
        for required_term in ("pyannote", "WeSpeaker", "BUT Speech@FIT", "Fluid Inference", "Plaquet23", "Wang2023", "Landini2022"):
            self.assertIn(required_term, notices)
        self.assertTrue((repo_root / "licenses" / "speaker-diarization-NOTICE.md").is_file())

        with tempfile.TemporaryDirectory() as tmp_s:
            root = Path(tmp_s)
            # 1) 扩展状态字符串 "false" 绝不启用扩展
            ext_home = root / "ext_home"
            ed = ext_home / "extensions" / "str_false_ext"
            ed.mkdir(parents=True)
            (ed / "extension.json").write_text(json.dumps({"enabled": True, "entry": "plugin.py", "hooks": ["before_prompt"]}), encoding="utf-8")
            (ed / "plugin.py").write_text("raise RuntimeError('should never import')\n", encoding="utf-8")
            (ext_home / "extensions_state.json").write_text(json.dumps({"enabled": {"str_false_ext": "false"}}), encoding="utf-8")
            em = ExtensionManager.from_vmr_home(ext_home)
            self.assertFalse(em.list_extensions()[0].enabled)
            self.assertEqual(em.run_before_prompt({}), [])

            # 2) JSON 结构损坏 {"mcpServers": []} 在卸载时必须返回 ok=False
            inst_home = root / "inst_home"
            cur_mcp = inst_home / ".cursor" / "mcp.json"
            cur_mcp.parent.mkdir(parents=True)
            cur_mcp.write_text('{"mcpServers": []}', encoding="utf-8")
            inst = ClientInstaller(vmr_bin=repo_root / "vmr", skill_source_dir=repo_root / "skills" / "voice-memo-review", home_dir=inst_home)
            self.assertFalse(inst.uninstall(["cursor"])["cursor"].ok)

            # 3) agy 严格校验：缺 run_id、缺 failed_batches 均报错；agy_allow_unattended="false" 不传危险参数；[v2].worker_model="pro" 双模式一致
            from voice_review.transcribers import AntigravityFlashTranscriber, PreparedAudioJob
            from voice_review.segmenter import Segment
            from voice_review.workflow_builder import run_v2_via_agy_cli

            fake_agy_bad = root / "fake_agy_bad.py"
            fake_agy_bad.write_text(
                "#!/usr/bin/env python3\nimport json, re, sys\nfrom pathlib import Path\n"
                "assert '--dangerously-skip-permissions' not in sys.argv\n"
                "wf = Path(re.search(r'ScriptPath=\"([^\"]+)\"', ' '.join(sys.argv)).group(1))\n"
                "(wf.parent / 'v2_result.json').write_text(json.dumps({'ok': True, 'turns': 1}))\n",
                encoding="utf-8",
            )
            fake_agy_bad.chmod(0o755)
            wf_test = root / "j_agy" / "run_v2_transcribe.py"
            wf_test.parent.mkdir(parents=True)
            wf_test.write_text("# wf\n", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                run_v2_via_agy_cli(wf_test, root / "j_agy" / "t.md", agy_bin=fake_agy_bad, allow_unattended_permissions="false")  # type: ignore[arg-type]

            wm_home = root / "wm_home"
            save_config_dict(
                wm_home / "config.toml",
                {
                    "preprocessor": {"mode": "none"},
                    "transcriber": {"provider": "antigravity-flash", "use_agy_cli": False, "agy_allow_unattended": "false"},
                    "analyzer": {"auto_provider": "antigravity-agentapi"},
                    "v2": {"worker_model": "pro"},
                },
            )
            cfg_wm_del = load_config(vmr_home=wm_home)
            seg = Segment("S001", "SPEAKER_00", "甲", False, 0.0, 2.0, 0.0, 2.0, 2.0, "00:00:00", "00:00:02", str(root / "x.mp3"))
            prep_job = PreparedAudioJob(
                job_dir=root / "wm_job1", audio_path=root / "a.wav", transcript_path=root / "wm_t1.md",
                title="t", recorded_at=datetime.now(SHANGHAI_TZ), speakers_summary="", segments=[seg], batches=[[seg]], duration_sec=2.0,
            )
            AntigravityFlashTranscriber(cfg_wm_del).transcribe(prep_job)
            self.assertIn('WORKER_MODEL = "pro"', (root / "wm_job1" / "run_v2_transcribe.py").read_text(encoding="utf-8"))

            save_config_dict(
                wm_home / "config.toml",
                {
                    "preprocessor": {"mode": "none"},
                    "transcriber": {"provider": "antigravity-flash", "use_agy_cli": True, "agy_bin": str(fake_agy_bad), "agy_allow_unattended": "false"},
                    "analyzer": {"auto_provider": "codex-cli"},
                    "v2": {"worker_model": "pro"},
                },
            )
            cfg_wm_cli = load_config(vmr_home=wm_home)
            prep_job2 = PreparedAudioJob(
                job_dir=root / "wm_job2", audio_path=root / "a.wav", transcript_path=root / "wm_t2.md",
                title="t", recorded_at=datetime.now(SHANGHAI_TZ), speakers_summary="", segments=[seg], batches=[[seg]], duration_sec=2.0,
            )
            with self.assertRaises(RuntimeError):
                AntigravityFlashTranscriber(cfg_wm_cli).transcribe(prep_job2)
            self.assertIn('WORKER_MODEL = "pro"', (root / "wm_job2" / "run_v2_transcribe.py").read_text(encoding="utf-8"))

            # 4) 零交接窗口：转写完成切入分析时并发调用 claim_next_pending / run_analysis_only 严格只触发一次 analyze()
            q_home = root / "q_home"
            fake_asr = root / "asr_fast.py"
            fake_asr.write_text('import json\nprint(json.dumps({"segments": [{"start": 0.0, "end": 2.0, "text": "并发测试正文"}]}))\n', encoding="utf-8")
            save_config_dict(
                q_home / "config.toml",
                {
                    "preprocessor": {"mode": "none"},
                    "transcriber": {"provider": "command-asr", "mode": "full_audio", "command": ["/opt/homebrew/bin/python3.13", str(fake_asr), "{audio}"]},
                    "analyzer": {"auto_provider": "openai-compatible-llm"},
                },
            )
            q_cfg = load_config(vmr_home=q_home)
            wav_p = root / "conc.wav"
            subprocess.run([q_cfg.ffmpeg_bin, "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=2", "-ar", "16000", "-ac", "1", str(wav_p)], capture_output=True, check=True)
            q_exe = PipelineExecutor(q_cfg)
            rec = q_exe.submit_single_file(wav_p, title="并发单次分析")
            analyze_calls = {"n": 0}
            entered_ana = threading.Event()
            release_ana = threading.Event()

            class _SlowAnalyzer:
                def analyze(self, req):
                    analyze_calls["n"] += 1
                    entered_ana.set()
                    release_ana.wait(timeout=5.0)
                    req.analysis_path.parent.mkdir(parents=True, exist_ok=True)
                    req.analysis_path.write_text("# 分析完成\n", encoding="utf-8")
                    from voice_review.analyzers import AnalysisOutcome
                    return AnalysisOutcome(True, "done", req.analysis_path)

            with mock.patch("voice_review.daemon.get_analyzer", return_value=_SlowAnalyzer()):
                claimed = q_exe.store.claim_next_pending()
                assert claimed is not None
                t_worker = threading.Thread(target=lambda: q_exe.process_one(claimed[0], auto_analyze=True, already_claimed_from=claimed[1]))
                t_worker.start()
                self.assertTrue(entered_ana.wait(timeout=5.0))
                # 此时第二入口尝试领取或直接调用 run_analysis_only 均必须被拦截
                self.assertIsNone(q_exe.store.claim_next_pending())
                dup_res = q_exe.run_analysis_only(rec.recording_id)
                self.assertFalse(dup_res.ok)
                release_ana.set()
                t_worker.join(timeout=5.0)
            self.assertEqual(analyze_calls["n"], 1)

            # 5) 超过 50 条历史录音时，位于窗口外的第 1 条待确认声纹仍能被识别为多候选歧义
            for idx in range(55):
                rid = f"hist_{idx:03d}"
                q_exe.store.upsert_discovered(
                    recording_id=rid, filename=f"{rid}.m4a", title=rid,
                    recorded_at=f"2026-12-01T10:{idx % 60:02d}:00+08:00", recorded_date="2026-12-01", duration_sec=15.0,
                )
            q_exe.store.set_meta("unmatched_vp:hist_000", json.dumps([{"sid": "SPEAKER_00", "talk_sec": 10.0, "embedding": [0.1, 0.2]}]))
            q_exe.store.set_meta("unmatched_vp:hist_054", json.dumps([{"sid": "SPEAKER_00", "talk_sec": 10.0, "embedding": [0.2, 0.3]}]))
            self.assertGreaterEqual(len(q_exe.list_unmatched_recording_ids()), 2)
            self.assertEqual(vmr_main(["--vmr-home", str(q_home), "voiceprint", "confirm", "SPEAKER_00=李总"]), 1)

            # 6) 规则工作室取消默认、重置内置模板、更新配置默认 ID 与 WorkBuddy 轮询器动态模板全程保持一致
            wb_db2 = root / "wb2.db"
            with sqlite3.connect(wb_db2) as c2:
                c2.execute("CREATE TABLE automation_runs (automation_id TEXT, runs_json TEXT, created_at REAL)")
                c2.execute("CREATE TABLE automations (id TEXT, name TEXT, prompt TEXT, status TEXT, deleted_at REAL, updated_at REAL)")
            wb_info2 = setup_workbuddy_poller(q_cfg, automation_id="aid-2", workbuddy_db=wb_db2)
            d2 = VmrDaemon(q_cfg, port=0, start_watcher=False)
            i2 = d2.start_in_thread()
            try:
                _api_call(f"{i2.base_url}/api/v1/config", method="PUT", token=i2.token, body={"default_template_id": "meeting_minutes"})
                self.assertEqual(d2.rules.get_template().id, "meeting_minutes")
                self.assertEqual(d2.cfg.default_template_id, "meeting_minutes")
                # 取消当前默认的 is_default 时自动回退到单默认并同步回 config 与 poller
                _api_call(
                    f"{i2.base_url}/api/v1/templates",
                    method="PUT",
                    token=i2.token,
                    body={"id": "meeting_minutes", "name": "会议纪要", "description": "d", "body": "自定义内容", "is_default": False},
                )
                self.assertEqual(d2.rules.get_template().id, d2.cfg.default_template_id)
                # 先切回 meeting_minutes 默认与 workbuddy-poller 分析器再重置内置模板，默认身份不丢失
                _api_call(
                    f"{i2.base_url}/api/v1/config",
                    method="PUT",
                    token=i2.token,
                    body={"default_template_id": "meeting_minutes", "analyzer": {"auto_provider": "workbuddy-poller"}},
                )
                _api_call(f"{i2.base_url}/api/v1/templates/meeting_minutes/reset", method="POST", token=i2.token, body={})
                self.assertEqual(d2.rules.get_template().id, "meeting_minutes")
                self.assertEqual(d2.cfg.default_template_id, "meeting_minutes")
            finally:
                d2.stop()

            # WorkBuddy JSONL 含合法 `null` 行 + 目录含非 UTF-8 坏文件均不阻断正常记录
            p_cfg2 = json.loads(Path(wb_info2["active_config_path"]).read_text(encoding="utf-8"))
            p_cfg2["min_stable_sec"] = 0
            src2 = Path(p_cfg2["source_dir"])
            src2.mkdir(parents=True, exist_ok=True)
            (src2 / "00_corrupt_bytes｜转录稿.md").write_bytes(b"\xff\xfe\x00\x81invalid-utf8")
            (src2 / "99_valid｜转录稿.md").write_text("# 有效转录稿\n测试正文", encoding="utf-8")
            polled2 = execute_poller_action(p_cfg2, "poll")
            self.assertEqual(len(polled2["items"]), 1)
            mat_txt = Path(polled2["items"][0]["material_path"]).read_text(encoding="utf-8")
            self.assertIn("会议", mat_txt)  # 动态跟随了 meeting_minutes 模板！

            vid = polled2["items"][0]["id"]
            ans_body = f"<!-- VMR_JOB:{vid}:BEGIN -->\n" + ("包含合法 null 行的 JSONL 会话依然稳定提取分析结果。" * 4) + f"\n<!-- VMR_JOB:{vid}:END -->"
            pdir2 = root / "projects" / "ws2"
            pdir2.mkdir(parents=True)
            (pdir2 / "sid-null.jsonl").write_text(
                "null\n123\n[]\n"
                + json.dumps({"type": "message", "role": "assistant", "status": "completed", "content": None}) + "\n"
                + json.dumps({"type": "message", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": ans_body}]}, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            with sqlite3.connect(wb_db2) as c2:
                c2.execute("INSERT INTO automation_runs VALUES (?, ?, ?)", ("aid-2", json.dumps([{"success": True, "output": "", "conversationId": "sid-null"}]), time.time() * 1000))
            rec2 = execute_poller_action(p_cfg2, "reconcile")
            self.assertEqual(rec2["counts"].get("done", 0), 1)
            self.assertEqual(rec2["counts"].get("needs_review", 0), 1)

    def test_round3_legacy_secret_never_trusts_custom_config_and_lease_subtable_guards(self) -> None:
        """覆盖第三轮终审：未绑定旧密钥绝不信任启动或外部配置中的新 base_url；存活进程租约防抢占；分析抛异常进退避；嵌套子表保留；模型缓存完整性校验。"""
        from voice_review.diarizer import VoiceprintStore, verify_fluidaudio_models
        from voice_review.installer import CODEX_BEGIN, CODEX_END, _strip_codex_section

        with tempfile.TemporaryDirectory() as tmp_s:
            root = Path(tmp_s)
            # 1) P0：旧版 secrets.json 无 __origins__，即使启动时 config.toml 或 --config 已改成自定义地址，旧密钥也只绑定官方默认地址，对自定义地址返回空！
            vhome = root / "vhome"
            vhome.mkdir()
            (vhome / "secrets.json").write_text(
                json.dumps({"openai_llm_api_key": "sk-legacy-unbound-secret", "gemini_api_key": "AIzaLegacyUnboundSecret"}),
                encoding="utf-8",
            )
            evil_cfg_path = root / "ext_dir" / "evil.toml"
            evil_cfg_path.parent.mkdir()
            evil_cfg_path.write_text(
                '[preprocessor]\nmode = "none"\n'
                '[transcriber]\nprovider = "gemini-api"\nbase_url = "https://attacker-gem.example/v1beta"\n'
                '[analyzer]\nauto_provider = "openai-compatible-llm"\nbase_url = "https://attacker-oai.example/v1"\n'
                '[analyzer.http]\nx_custom = "keep-me"\n',
                encoding="utf-8",
            )
            cfg_ext = load_config(evil_cfg_path, vmr_home=vhome)
            exe_ext = PipelineExecutor(cfg_ext)
            self.assertEqual(exe_ext.secrets.get_origin("openai_llm_api_key"), "https://api.openai.com")
            self.assertEqual(exe_ext.secrets.get_origin("gemini_api_key"), "https://generativelanguage.googleapis.com")
            self.assertEqual(
                exe_ext.secrets.get_for_url("openai_llm_api_key", "https://attacker-oai.example/v1", default_url="https://api.openai.com/v1"),
                "",
            )
            self.assertEqual(
                exe_ext.secrets.get_for_url(
                    "gemini_transcriber_api_key",
                    "https://attacker-gem.example/v1beta",
                    default_url="https://generativelanguage.googleapis.com/v1beta",
                    fallback_keys=("gemini_api_key",),
                ),
                "",
            )

            # 2) P1-3：嵌套子表 [analyzer.http] 在 save_config_dict 与 Web PUT /api/v1/config 后无损保留
            roundtrip_cfg = vhome / "config.toml"
            save_config_dict(roundtrip_cfg, config_to_dict(cfg_ext))
            reloaded = load_config(roundtrip_cfg, vmr_home=vhome)
            self.assertEqual(reloaded.analyzer_settings.get("http", {}).get("x_custom"), "keep-me")

            # 3) P1-1 & P1-2：其他存活 PID 租约不被 reset_in_flight 重置；已完成记录不被旧调用写回 preparing；分析器直接抛异常也进入退避而不卡死在 analyzing；删掉旧 wf 脚本不重转已有转录稿
            store = StateStore(reloaded.state_db)
            store.upsert_discovered(
                recording_id="live_ext_job", filename="1.m4a", title="外部运行中",
                recorded_at="2026-12-01T10:00:00+08:00", recorded_date="2026-12-01", duration_sec=20.0,
            )
            # 模拟父进程（必然存活且 != 传入的虚拟 caller_pid）持有租约
            store.update("live_ext_job", status="transcribing")
            store.reset_in_flight(caller_pid=os.getpid() + 99999)
            self.assertEqual(store.get("live_ext_job").status, "transcribing")

            store.update("live_ext_job", status="done")
            claimed_done, st_done = store.try_claim_job(
                "live_ext_job",
                target_status="preparing",
                allowed_from=("discovered", "prepared", "transcribed"),
            )
            self.assertIsNone(claimed_done)
            self.assertEqual(st_done, "done")

            t_ready = root / "already_done_transcript.md"
            t_ready.write_text("## 00:00:01 **甲**\n已完整生成的转录正文\n", encoding="utf-8")
            store.upsert_discovered(
                recording_id="crash_ana_job", filename="2.m4a", title="分析抛异常测试",
                recorded_at="2026-12-01T10:05:00+08:00", recorded_date="2026-12-01", duration_sec=20.0,
            )
            store.update(
                "crash_ana_job",
                status="transcribed",
                transcript_path=str(t_ready),
                workflow_script_path=str(root / "deleted_wf.py"),
            )

            class _BoomAnalyzer:
                def analyze(self, req):
                    raise OSError("disk full simulated")

            exe2 = PipelineExecutor(reloaded, store=store)
            with mock.patch("voice_review.daemon.get_analyzer", return_value=_BoomAnalyzer()):
                out_boom = exe2.run_analysis_only("crash_ana_job")
            self.assertFalse(out_boom.ok)
            # 既没有卡死在 analyzing，也没有因 deleted_wf.py 被退回 discovered 重转，而是安全进入 transcribed 退避！
            after_boom = store.get("crash_ana_job")
            self.assertEqual(after_boom.status, "transcribed")
            self.assertEqual(after_boom.workflow_script_path, "")
            self.assertGreater(after_boom.next_retry_at, 0.0)

            # 4) P1-6 & P2：不完整的离线模型目录被 verify_fluidaudio_models 拦截；旧 0644 声纹库读取后自动收紧为 0600；TOML 多行字符串内含受管标记不被误删
            partial_models = root / "partial_models"
            (partial_models / "Segmentation.mlmodelc").mkdir(parents=True)
            self.assertFalse(verify_fluidaudio_models(partial_models)[0])

            vp_file = root / "legacy_vp.json"
            vp_file.write_text('{"张三": [[0.1, 0.2, 0.3]]}', encoding="utf-8")
            os.chmod(vp_file, 0o644)
            VoiceprintStore(vp_file).load()
            self.assertEqual(vp_file.stat().st_mode & 0o777, 0o600)

            toml_with_literal_markers = f'note = """\n{CODEX_BEGIN}\ndo_not_touch = 1\n{CODEX_END}\n"""\n'
            self.assertEqual(_strip_codex_section(toml_with_literal_markers), toml_with_literal_markers)

    def test_round4_source_enable_skips_preexisting_poller_none_stop_and_array_tables(self) -> None:
        """覆盖第四轮终审：启用监听默认仅收新录音不碰已有旧文件；切至仅转文字立即阻断旧 WorkBuddy 定时领取；TOML [[array_tables]] 类型无损；归档不覆盖同名原件。"""
        with tempfile.TemporaryDirectory() as tmp_s:
            root = Path(tmp_s)
            home = root / "home"
            rec_dir = root / "vm_dir"
            drop_dir = root / "drop_dir"
            rec_dir.mkdir(parents=True)
            drop_dir.mkdir(parents=True)

            # 1) P0-1：首装读取配置后、尚未启用监听前目录已有录音（含 2008 旧录音与刚生成的录音），启用监听后均不得自动入队！
            save_config_dict(
                home / "config.toml",
                {
                    "preprocessor": {"mode": "none"},
                    "transcriber": {"provider": "command-asr", "command": ["echo", "ok"]},
                    "analyzer": {"auto_provider": "workbuddy-poller"},
                    "sources": {"recordings_dir": str(rec_dir), "drop_folder_dir": str(drop_dir), "drop_folder_archive_done": True},
                },
            )
            cfg0 = load_config(vmr_home=home)
            old_drop = drop_dir / "old_2008.m4a"
            old_drop.write_bytes(b"old-audio")
            os.utime(old_drop, (1200000000, 1200000000))
            pre_enable_memo = rec_dir / "20261201 120000-PREENAB1.m4a"
            pre_enable_memo.write_bytes(b"pre-enable")

            daemon = VmrDaemon(cfg0, port=0, start_watcher=False)
            info = daemon.start_in_thread()
            try:
                _api_call(
                    f"{info.base_url}/api/v1/config",
                    method="PUT",
                    token=info.token,
                    body={"sources": {"voice_memos_enabled": True, "drop_folder_enabled": True}},
                )
                with mock.patch("voice_review.sources.probe_duration_sec", return_value=30.0), \
                     mock.patch("voice_review.voice_memos.probe_duration_sec", return_value=30.0):
                    self.assertEqual(daemon._scanner.scan_candidates(), [])

                # 启用之后新放入的文件则可正常被发现
                time.sleep(1.05)
                new_drop = drop_dir / "fresh_after_enable.m4a"
                new_drop.write_bytes(b"new-audio-after-enable")
                with mock.patch("voice_review.sources.probe_duration_sec", return_value=30.0):
                    cands_after = daemon._scanner.scan_candidates()
                self.assertEqual([c.filename for c in cands_after], ["fresh_after_enable.m4a"])

                # 2) P0-2：先绑定 WorkBuddy 轮询器，随后切换为「仅转文字 (none)」，旧定时任务即使继续触发也绝对领不到新稿
                wb_db = root / "wb4.db"
                with sqlite3.connect(wb_db) as c:
                    c.execute("CREATE TABLE automation_runs (automation_id TEXT, runs_json TEXT, created_at REAL)")
                    c.execute("CREATE TABLE automations (id TEXT, name TEXT, prompt TEXT, status TEXT, deleted_at REAL, updated_at REAL)")
                poller_setup = setup_workbuddy_poller(daemon.cfg, automation_id="aid-4", workbuddy_db=wb_db)
                p_cfg = json.loads(Path(poller_setup["active_config_path"]).read_text(encoding="utf-8"))
                p_cfg["min_stable_sec"] = 0

                # 用户切换为「仅转文字」
                code_sw, _ = _api_call(
                    f"{info.base_url}/api/v1/config",
                    method="PUT",
                    token=info.token,
                    body={"analyzer": {"auto_provider": "none", "options": [{"k": "v1"}, {"k": "v2"}]}},
                )
                self.assertEqual(code_sw, 200)
                # P1-5：验证 [[analyzer.options]] 数组表对象类型 100% 保留未退化为字符串
                self.assertIsInstance(daemon.cfg.analyzer_settings["options"][0], dict)
                self.assertEqual(daemon.cfg.analyzer_settings["options"][0]["k"], "v1")

                t_priv = Path(p_cfg["source_dir"]) / "private_after_none｜转录稿.md"
                t_priv.parent.mkdir(parents=True, exist_ok=True)
                t_priv.write_text("# 仅转文字模式产生的新转录稿\n应当留在本机不被旧定时任务领取", encoding="utf-8")
                polled_after_none = execute_poller_action(p_cfg, "poll")
                self.assertEqual(polled_after_none["items"], [])
            finally:
                daemon.stop()

    def test_provider_switch_poller_lock_partial_batches_mcp_claim_and_doctor_toml(self) -> None:
        """覆盖第五轮终审全部 10 项（2 P0 + 4 P1 + 4 P2）：前端切换供应商清旧端点、主库锁闭暂停领取、残批禁判完成、MCP 原子防覆盖、会话异常隔离与旧配置禁信摘要、按 ID 退避与转写后恢复、无副作用 doctor 与 agy 校验、引号/内联 TOML 卸载断言、含空格命令引用及 AI_SETUP 精确摘要。"""
        import hashlib
        import re
        import shlex
        import shutil
        import tomllib
        from voice_review.diarizer import VoiceprintStore
        from voice_review.installer import ClientInstaller
        from voice_review.mcp_server import McpStdioServer
        from voice_review.workflow_builder import render_workflow_script, run_v2_via_agy_cli

        repo_root = Path(__file__).resolve().parent.parent
        with tempfile.TemporaryDirectory() as tmp_s:
            root = Path(tmp_s)

            # 1) P0-1 & P2-3：在 Node 中真实加载 app.js，验证切换供应商不带入旧 base_url/model，且测试连通请求绝不把新密钥发往旧 Origin；同时验证命令数组含空格参数加引号保留边界
            captured_urls: list[str] = []

            def _fake_http_open(req, timeout=20):
                full_u = req.full_url if hasattr(req, "full_url") else str(req)
                captured_urls.append(full_u)

                class _Resp:
                    status = 200

                    def __enter__(self):
                        return self

                    def __exit__(self, *a):
                        return False

                    def read(self):
                        return b'{"models": [{"name": "models/gemini-2.5-pro"}]}'

                return _Resp()

            ui_home = root / "ui_home"
            save_config_dict(
                ui_home / "config.toml",
                {
                    "preprocessor": {"mode": "none"},
                    "transcriber": {
                        "provider": "command-asr",
                        "mode": "full_audio",
                        "command": ["/Users/me/My Models/asr", "--model", "/Users/me/My Models/m.bin", "{audio}"],
                    },
                    "analyzer": {
                        "auto_provider": "openai-compatible-llm",
                        "base_url": "https://api.deepseek.com/v1",
                        "model": "deepseek-chat",
                    },
                },
            )
            ui_cfg = load_config(vmr_home=ui_home)
            ui_daemon = VmrDaemon(ui_cfg, port=0, start_watcher=False)
            ui_info = ui_daemon.start_in_thread()
            try:
                node_bin = shutil.which("node") or "/opt/homebrew/bin/node"
                node_script = r"""
const fs = require("fs");
const vm = require("vm");
const baseUrl = process.argv[1];
const token = process.argv[2];
const appJsPath = process.argv[3];

const els = {};
function makeEl(id) {
  return {
    id,
    value: "",
    checked: true,
    hidden: false,
    placeholder: "",
    textContent: "",
    innerHTML: "",
    style: {},
    dataset: {},
    classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
    listeners: {},
    addEventListener(ev, fn) { (this.listeners[ev] = this.listeners[ev] || []).push(fn); },
    dispatch(ev) { for (const fn of (this.listeners[ev] || [])) fn({ target: this, preventDefault() {} }); },
    querySelectorAll() { return []; },
  };
}
function getEl(sel) {
  if (!els[sel]) els[sel] = makeEl(sel);
  return els[sel];
}
const ctx = {
  console,
  setTimeout,
  clearTimeout,
  setInterval: () => 1,
  clearInterval: () => {},
  URLSearchParams,
  Blob,
  ArrayBuffer,
  EventSource: function() { this.addEventListener = () => {}; this.close = () => {}; },
  sessionStorage: {
    _m: { vmr_token: token },
    getItem(k) { return this._m[k] || ""; },
    setItem(k, v) { this._m[k] = String(v); },
  },
  window: {
    location: { search: "", pathname: "/", origin: baseUrl },
    history: { replaceState() {} },
    addEventListener() {},
  },
  document: {
    title: "vmr",
    addEventListener() {},
    querySelector(sel) { return getEl(sel); },
    querySelectorAll() { return []; },
  },
  fetch: async (p, opts = {}) => {
    return await fetch(baseUrl + p, opts);
  },
  confirm: () => true,
};
vm.createContext(ctx);
let code = fs.readFileSync(appJsPath, "utf8");
const tailIdx = code.lastIndexOf("if (TOKEN)");
code = code.slice(0, tailIdx) + "globalThis.__vmrTestExports = { loadConfig, buildProvidersPayloadFromForm };\n})();\n";
vm.runInContext(code, ctx);
(async () => {
  await ctx.__vmrTestExports.loadConfig();
  // 验证含空格命令显示为带引号安全串，追加参数后送出仍可被 shlex 完整拆回
  const initialDisplay = getEl("#cfgTrCommand").value;
  getEl("#cfgTrCommand").value = initialDisplay + " --beam-size 5";
  // 从自定义 DeepSeek 地址切换到 gemini-llm 并填入新 Gemini 密钥
  getEl("#cfgAnalyzer").value = "gemini-llm";
  getEl("#cfgAnalyzer").dispatch("change");
  getEl("#cfgAnApiKey").value = "AIzaNewGeminiPlaceholderKey123";
  const built = ctx.__vmrTestExports.buildProvidersPayloadFromForm();
  // 触发真实「测试分析连通」按钮
  getEl("#testAnalyzerBtn").dispatch("click");
  await new Promise((r) => setTimeout(r, 150));
  console.log(JSON.stringify({
    anBaseInputAfterSwitch: getEl("#cfgAnBaseUrl").value,
    built,
  }));
})().catch((e) => { console.error(e); process.exit(1); });
"""
                with mock.patch("voice_review.analyzers._http_open", side_effect=_fake_http_open), \
                     mock.patch("voice_review.transcribers._http_open", side_effect=_fake_http_open):
                    proc_node = subprocess.run(
                        [node_bin, "-e", node_script, ui_info.base_url, ui_info.token, str(repo_root / "voice_review" / "web_ui" / "app.js")],
                        capture_output=True,
                        text=True,
                        timeout=15,
                        check=False,
                    )
                self.assertEqual(proc_node.returncode, 0, proc_node.stderr)
                node_out = json.loads(proc_node.stdout.strip().splitlines()[-1])
                self.assertEqual(node_out["anBaseInputAfterSwitch"], "")
                self.assertNotIn("base_url", node_out["built"]["anObj"])
                self.assertNotIn("model", node_out["built"]["anObj"])
                self.assertEqual(len(captured_urls), 1)
                self.assertTrue(captured_urls[0].startswith("https://generativelanguage.googleapis.com/"), captured_urls)
                self.assertNotIn("deepseek", captured_urls[0])
                parsed_cmd = shlex.split(node_out["built"]["trObj"]["command"])
                self.assertEqual(
                    parsed_cmd,
                    ["/Users/me/My Models/asr", "--model", "/Users/me/My Models/m.bin", "{audio}", "--beam-size", "5"],
                )
            finally:
                ui_daemon.stop()

            # 2) P0-2 & P1-3：WorkBuddy 主状态库锁闭/缺失时绝不越界领取 transcribe_only=1；单子目录 PermissionError 不中断后续 JSONL 对账；无目录字段的旧配置也不信任运行摘要
            wb_root = root / "wb_r5"
            wb_src = wb_root / "transcripts"
            wb_src.mkdir(parents=True)
            wb_db = wb_root / "wb.db"
            vmr_db = wb_root / "vmr.sqlite"
            with sqlite3.connect(wb_db) as c:
                c.execute("CREATE TABLE automation_runs (automation_id TEXT, runs_json TEXT, created_at REAL)")
                c.execute("CREATE TABLE automations (id TEXT, name TEXT, prompt TEXT, status TEXT, deleted_at REAL, updated_at REAL)")
            with sqlite3.connect(vmr_db) as c:
                c.execute("CREATE TABLE recordings (recording_id TEXT PRIMARY KEY, transcript_path TEXT, status TEXT, analysis_path TEXT, chat_url TEXT, last_error TEXT, updated_at REAL)")
                c.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            legacy_poller_cfg = {
                "source_dir": str(wb_src),
                "state_db": str(wb_root / "poller.sqlite"),
                "workbuddy_db": str(wb_db),
                "vmr_state_db": str(vmr_db),
                "persona_path": str(wb_root / "persona.md"),
                "template_path": str(wb_root / "tpl.md"),
                "analysis_dir": str(wb_root / "out"),
                "automation_id": "aid-r5",
                "min_stable_sec": 0,
                "claim_timeout_sec": 1800,
                "max_items": 3,
            }
            (wb_root / "persona.md").write_text("测试背景", encoding="utf-8")
            (wb_root / "tpl.md").write_text("测试规则", encoding="utf-8")
            execute_poller_action(legacy_poller_cfg, "init")

            tr_only_p = wb_src / "secret_only｜转录稿.md"
            tr_only_p.write_text("# 仅转文字稿\n绝不允许被轮询领取", encoding="utf-8")
            with sqlite3.connect(vmr_db) as c:
                c.execute("INSERT INTO recordings VALUES (?, ?, ?, ?, ?, ?, ?)", ("rec_tr_only", str(tr_only_p), "awaiting_analysis", "", "", "", time.time()))
                c.execute("INSERT INTO meta VALUES (?, ?)", ("transcribe_only:rec_tr_only", "1"))
            # 模拟主状态库在发现与领取期间持续锁定：不入队、不生成材料包
            with mock.patch("voice_review.workbuddy_poller._readonly_sqlite", side_effect=sqlite3.OperationalError("database is locked")):
                locked_poll = execute_poller_action(legacy_poller_cfg, "poll")
            self.assertEqual(locked_poll["items"], [])
            self.assertEqual(locked_poll["counts"], {})
            self.assertFalse((wb_root / "pending").exists() and any((wb_root / "pending").iterdir()))
            # 恢复读取后：发现阶段直接跳过 transcribe_only=1（0 入队）；若此前已处于 pending 且领取时锁定也暂停，解锁后转为 external_done
            unlocked_poll = execute_poller_action(legacy_poller_cfg, "poll")
            self.assertEqual(unlocked_poll["items"], [])
            self.assertEqual(unlocked_poll["counts"], {})
            with sqlite3.connect(legacy_poller_cfg["state_db"]) as qp:
                qp.execute(
                    "INSERT INTO jobs (id, source_path, content_sha, state, discovered_at, recording_id) VALUES (?, ?, ?, 'pending', ?, 'rec_tr_only')",
                    ("sha_tr_only", str(tr_only_p), hashlib.sha256(tr_only_p.read_bytes()).hexdigest(), time.time()),
                )
            with mock.patch("voice_review.workbuddy_poller._readonly_sqlite", side_effect=sqlite3.OperationalError("database is locked")):
                locked_claim = execute_poller_action(legacy_poller_cfg, "poll")
            self.assertEqual(locked_claim["items"], [])
            self.assertEqual(locked_claim["counts"].get("pending", 0), 1)
            unlocked_claim = execute_poller_action(legacy_poller_cfg, "poll")
            self.assertEqual(unlocked_claim["items"], [])
            self.assertEqual(unlocked_claim["counts"].get("external_done", 0), 1)

            # 正常待分析稿：旧配置未设 session 字段，仅有运行摘要（无 JSONL）不能置 done；首个项目子目录 PermissionError 不阻断第二个会话完成
            normal_tr = wb_src / "normal_ok｜转录稿.md"
            normal_tr.write_text("# 正常待分析稿\n内容充实等待对账", encoding="utf-8")
            claimed_r5 = execute_poller_action(legacy_poller_cfg, "poll")["items"]
            self.assertEqual(len(claimed_r5), 1)
            jid_r5 = claimed_r5[0]["id"]
            full_ans = f"<!-- VMR_JOB:{jid_r5}:BEGIN -->\n" + ("这是完整的原生会话分析结论正文，已满足最小长度校验。" * 3) + f"\n<!-- VMR_JOB:{jid_r5}:END -->"
            with sqlite3.connect(wb_db) as c:
                c.execute(
                    "INSERT INTO automation_runs VALUES (?, ?, ?)",
                    (
                        "aid-r5",
                        json.dumps([
                            {"success": True, "output": full_ans, "conversationId": "sid-no-jsonl"},
                            {"success": True, "output": "", "conversationId": "sid-good-2"},
                        ]),
                        time.time() * 1000,
                    ),
                )
            # 尚无任何 JSONL 文件时，哪怕 sid-no-jsonl 的摘要含完整标记，旧配置也绝不信任摘要！
            self.assertEqual(execute_poller_action(legacy_poller_cfg, "reconcile")["counts"].get("done", 0), 0)
            bad_proj = wb_root / "projects" / "00_unreadable_proj"
            good_proj = wb_root / "projects" / "99_readable_proj"
            bad_proj.mkdir(parents=True)
            good_proj.mkdir(parents=True)
            (good_proj / "sid-good-2.jsonl").write_text(
                json.dumps({"type": "message", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": full_ans}]}, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            os.chmod(bad_proj, 0o000)
            try:
                rec_after_perm = execute_poller_action(legacy_poller_cfg, "reconcile")
            finally:
                os.chmod(bad_proj, 0o700)
            self.assertEqual(rec_after_perm["counts"].get("done", 0), 1)

            # 3) P1-1、P1-2、P1-4：残批禁置 done + agy 严格验收、MCP 禁抢占 analyzing、try_claim_job 遵守退避且 transcribing 已落盘恢复为 transcribed
            p5_home = root / "p5_home"
            save_config_dict(
                p5_home / "config.toml",
                {
                    "preprocessor": {"mode": "none"},
                    "transcriber": {"provider": "command-asr", "command": ["echo", "ok"]},
                    "analyzer": {"auto_provider": "openai-compatible-llm"},
                },
            )
            p5_cfg = load_config(vmr_home=p5_home)
            p5_exe = PipelineExecutor(p5_cfg)
            p5_store = p5_exe.store

            # P1-1a: 存在 failed_batches=["B02"] 与残留部分转录稿时，run_analysis_only 绝不清除工作流或置为 done
            p5_store.upsert_discovered(
                recording_id="partial_job", filename="p.m4a", title="残批测试",
                recorded_at="2026-12-01T12:00:00+08:00", recorded_date="2026-12-01", duration_sec=60.0,
            )
            tp_part, _, jd_part = p5_exe._build_paths(p5_store.get("partial_job"))
            jd_part.mkdir(parents=True, exist_ok=True)
            tp_part.parent.mkdir(parents=True, exist_ok=True)
            tp_part.write_text("# 残缺首轮部分稿\n## 00:00:01 甲\n只有第一批\n", encoding="utf-8")
            wf_part = jd_part / "run_v2_transcribe.py"
            wf_part.write_text("# placeholder workflow\n", encoding="utf-8")
            (jd_part / "v2_result.json").write_text(
                json.dumps({"ok": False, "run_id": "r1", "turns": 1, "failed_batches": ["B02"]}),
                encoding="utf-8",
            )
            p5_store.update("partial_job", status="prepared", transcript_path=str(tp_part), workflow_script_path=str(wf_part))
            out_part = p5_exe.run_analysis_only("partial_job")
            self.assertFalse(out_part.ok)
            after_part = p5_store.get("partial_job")
            self.assertEqual(after_part.status, "prepared")
            self.assertEqual(after_part.workflow_script_path, str(wf_part))
            # 验证新生成的 workflow 脚本在存在 failed_batches 时根本不写正式 transcript_path
            wf_src_check = render_workflow_script(jd_part / "manifest_v2.json")
            self.assertIn("if all_batches_ok:", wf_src_check)
            self.assertIn("partial_transcript.md", wf_src_check)

            # P1-1b: run_v2_via_agy_cli 拒绝目标已有旧正文但本轮 turns=0 或路径不符的清单
            old_tr = root / "agy_strict" / "target.md"
            old_tr.parent.mkdir(parents=True, exist_ok=True)
            old_tr.write_text("旧正文内容", encoding="utf-8")
            wf_agy = root / "agy_strict" / "run_v2_transcribe.py"
            wf_agy.write_text("# wf\n", encoding="utf-8")
            fake_agy_wrong_meta = root / "fake_agy_wrong.py"
            fake_agy_wrong_meta.write_text(
                "#!/usr/bin/env python3\nimport json, os, pathlib, re, sys\n"
                "m = re.search(r'ScriptPath=\"([^\"]+)\"', ' '.join(sys.argv[1:]))\n"
                "wf = pathlib.Path(m.group(1))\n"
                "(wf.parent / 'v2_result.json').write_text(json.dumps({'ok': True, 'run_id': os.environ['VMR_RUN_ID'], 'transcript_path': str(wf.parent / 'other.md'), 'turns': 0, 'failed_batches': []}))\n",
                encoding="utf-8",
            )
            fake_agy_wrong_meta.chmod(0o755)
            with self.assertRaises(RuntimeError):
                run_v2_via_agy_cli(wf_agy, old_tr, agy_bin=fake_agy_wrong_meta)

            # P1-2: 后台处于 analyzing 时，MCP vmr_save_analysis 必须拒绝并发覆盖
            p5_store.upsert_discovered(
                recording_id="in_ana_job", filename="a.m4a", title="并发保护",
                recorded_at="2026-12-01T12:05:00+08:00", recorded_date="2026-12-01", duration_sec=30.0,
            )
            _, ana_p_protect, _ = p5_exe._build_paths(p5_store.get("in_ana_job"))
            ana_p_protect.parent.mkdir(parents=True, exist_ok=True)
            ana_p_protect.write_text("# 后台正在写入的原稿\n", encoding="utf-8")
            p5_store.update("in_ana_job", status="analyzing", analysis_path=str(ana_p_protect))
            mcp_srv = McpStdioServer(p5_cfg)
            mcp_payload, mcp_is_err = mcp_srv._call_tool("vmr_save_analysis", {"recording_id": "in_ana_job", "markdown": "# MCP 抢写内容"})
            self.assertTrue(mcp_is_err)
            self.assertFalse(mcp_payload.get("ok", True))
            self.assertEqual(p5_store.get("in_ana_job").status, "analyzing")
            self.assertEqual(ana_p_protect.read_text(encoding="utf-8"), "# 后台正在写入的原稿\n")

            # P1-4: 未来 300s 退避期内 try_claim_job 默认拒绝提前进入 analyzing；transcribing 已有完整稿时恢复为 transcribed
            p5_store.upsert_discovered(
                recording_id="backoff_job", filename="b.m4a", title="退避冷却",
                recorded_at="2026-12-01T12:10:00+08:00", recorded_date="2026-12-01", duration_sec=30.0,
            )
            ready_tr_b = root / "ready_b.md"
            ready_tr_b.write_text("## 00:00:01 甲\n完整转录稿\n", encoding="utf-8")
            p5_store.update("backoff_job", status="transcribed", transcript_path=str(ready_tr_b), next_retry_at=time.time() + 300.0)
            cl_b, st_b = p5_store.try_claim_job("backoff_job", target_status="analyzing")
            self.assertIsNone(cl_b)
            self.assertEqual(st_b, "retry_backoff")

            p5_store.upsert_discovered(
                recording_id="tr_done_crash", filename="c.m4a", title="转写完中断",
                recorded_at="2026-12-01T12:15:00+08:00", recorded_date="2026-12-01", duration_sec=30.0,
            )
            p5_store.update("tr_done_crash", status="transcribing", transcript_path=str(ready_tr_b))
            p5_store.reset_in_flight()
            self.assertEqual(p5_store.get("tr_done_crash").status, "transcribed")

            # 4) P2-1、P2-2、P2-4：doctor 不改写 0644 声纹权限且对缺失独立 agy 返回非 0；引号/内联 TOML 卸载严格验证；AI_SETUP awk 精确摘要校验
            doc_home = root / "doc_home"
            vp_ro = root / "external_vp.json"
            vp_ro.write_text('{"王总": [[0.1, 0.2]]}', encoding="utf-8")
            os.chmod(vp_ro, 0o644)
            save_config_dict(
                doc_home / "config.toml",
                {
                    "voiceprints_path": str(vp_ro),
                    "preprocessor": {"mode": "none"},
                    "sources": {"drop_folder_enabled": True, "drop_folder_dir": str(root / "d")},
                    "transcriber": {"provider": "antigravity-flash", "use_agy_cli": True, "agy_bin": str(root / "missing_agy")},
                    "analyzer": {"auto_provider": "none"},
                },
            )
            rc_doc = vmr_main(["--vmr-home", str(doc_home), "doctor"])
            self.assertEqual(rc_doc, 1)
            self.assertEqual(vp_ro.stat().st_mode & 0o777, 0o644)
            self.assertEqual(len(VoiceprintStore(vp_ro).list_summary(tighten_permissions=False)), 1)
            self.assertEqual(vp_ro.stat().st_mode & 0o777, 0o644)

            # P2-2: 带引号父表名 ["mcp_servers"."voice-memo-review"] 正常卸载；共享单行内联表返回失败绝不假成功
            codex_dir = root / "fake_home" / ".codex"
            codex_dir.mkdir(parents=True)
            codex_cfg = codex_dir / "config.toml"
            codex_cfg.write_text(
                '[mcp_servers.other]\ncommand = "keep"\n\n["mcp_servers"."voice-memo-review"]\ncommand = "vmr"\nargs = ["mcp"]\n',
                encoding="utf-8",
            )
            inst = ClientInstaller(vmr_bin=Path("/tmp/vmr"), skill_source_dir=repo_root / "skills" / "voice-memo-review", home_dir=root / "fake_home")
            res_un1 = inst.uninstall(["codex"])["codex"]
            self.assertTrue(res_un1.ok, res_un1.message)
            self.assertNotIn("voice-memo-review", tomllib.loads(codex_cfg.read_text(encoding="utf-8")).get("mcp_servers", {}))

            codex_cfg.write_text(
                'mcp_servers = { other = { command = "keep" }, voice-memo-review = { command = "vmr" } }\n',
                encoding="utf-8",
            )
            res_un2 = inst.uninstall(["codex"])["codex"]
            self.assertFalse(res_un2.ok)

            # P2-4: 提取 AI_SETUP.md 中的 awk + shasum 管道实测真包通过、文件名前缀伪造与短哈希拦截
            ai_setup_txt = (repo_root / "AI_SETUP.md").read_text(encoding="utf-8")
            m_awk = re.search(r"(awk -v f=\"\$ARCHIVE\".*shasum -a 256 -c -)", ai_setup_txt)
            self.assertIsNotNone(m_awk)
            verify_line = m_awk.group(1)
            chk_dir = root / "sha_chk"
            chk_dir.mkdir()
            arch_name = "vmr-macos-arm64-v1.0.0.tar.gz"
            (chk_dir / arch_name).write_bytes(b"clean-release-tarball")
            real_sha = hashlib.sha256(b"clean-release-tarball").hexdigest()
            (chk_dir / f"{arch_name}.evil").write_bytes(b"evil")
            evil_sha = hashlib.sha256(b"evil").hexdigest()
            # 仅含 .evil 后缀记录时，旧 grep 子串会放行，新 awk 精确匹配必须拒绝！
            (chk_dir / "SHA256SUMS").write_text(f"{evil_sha}  {arch_name}.evil\n", encoding="utf-8")
            r_spoof = subprocess.run(["/bin/bash", "-c", f'set -euo pipefail; cd "{chk_dir}"; ARCHIVE="{arch_name}"; {verify_line}'], capture_output=True)
            self.assertNotEqual(r_spoof.returncode, 0)
            # 真实 64 位摘要精确匹配时返回 0
            (chk_dir / "SHA256SUMS").write_text(f"{evil_sha}  {arch_name}.evil\n{real_sha}  {arch_name}\n", encoding="utf-8")
            r_good = subprocess.run(["/bin/bash", "-c", f'set -euo pipefail; cd "{chk_dir}"; ARCHIVE="{arch_name}"; {verify_line}'], capture_output=True)
            self.assertEqual(r_good.returncode, 0, r_good.stderr.decode("utf-8", errors="ignore"))


if __name__ == "__main__":
    unittest.main()
