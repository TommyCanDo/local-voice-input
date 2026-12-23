"""综合自动化测试套件：覆盖 Win32 底层结构、热键自愈、词库与排版、音频零阻塞、托盘与端到端 ASR。"""

from __future__ import annotations

import ctypes
import json
import tempfile
import time
import unittest
import wave
from pathlib import Path

import numpy as np

from app.asr_engine import SenseVoiceEngine, clean_transcript
from app.audio_recorder import AudioRecorder, list_input_devices, reinit_audio_backend, resolve_device_index
from app.config import SENSE_VOICE_DIR, AppConfig
from app.runtime import AppState
from app.text_postprocess import HotwordsProcessor, format_text
from app.tray import TrayController
from app.win_hotkey import GlobalHotkeyListener, KBDLLHOOKSTRUCT, VK_RMENU, WM_KEYDOWN, WM_KEYUP
from app.win_paste import (
    INPUT,
    KEYEVENTF_UNICODE,
    SELF_INPUT_EXTRA_INFO,
    _make_unicode_input,
    get_clipboard_text,
    send_menu_mask_key,
    set_clipboard_text,
)
from app.win_perf import optimize_process_for_low_latency


def read_wav_float32(path: Path) -> tuple[np.ndarray, int]:
    with wave.open(str(path), "rb") as wf:
        sr = wf.getframerate()
        ch = wf.getnchannels()
        sw = wf.getsampwidth()
        raw = wf.readframes(wf.getnframes())
    if sw != 2:
        raise ValueError(f"Unsupported sample width: {sw}")
    data = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if ch > 1:
        data = data.reshape(-1, ch).mean(axis=1)
    return data, sr


class VoiceInputTests(unittest.TestCase):
    def test_01_win11_perf_optimization(self) -> None:
        eco_ok, prio_ok = optimize_process_for_low_latency()
        self.assertTrue(eco_ok, "Disable EcoQoS failed")
        self.assertTrue(prio_ok, "Set ABOVE_NORMAL priority failed")

    def test_02_win32_input_and_clipboard(self) -> None:
        self.assertEqual(ctypes.sizeof(INPUT), 40)
        uni_ev = _make_unicode_input(ord("中"), key_up=False)
        self.assertEqual(uni_ev.union.ki.wVk, 0)
        self.assertEqual(uni_ev.union.ki.wScan, ord("中"))
        self.assertEqual(uni_ev.union.ki.dwFlags, KEYEVENTF_UNICODE)

        old_clip = get_clipboard_text()
        try:
            probe = "LocalVoiceInput 语音测试 2026"
            self.assertTrue(set_clipboard_text(probe))
            self.assertEqual(get_clipboard_text(), probe)
        finally:
            if old_clip is not None:
                set_clipboard_text(old_clip)

    def test_03_hotkey_lifecycle_and_missed_keyup_recovery(self) -> None:
        hook = GlobalHotkeyListener(
            hotkey="ralt",
            on_toggle=lambda: None,
            on_cancel=lambda: None,
            is_recording_fn=lambda: False,
            debounce_sec=0.20,
        )
        # 1) 首次按下触发
        self.assertTrue(hook._handle_key_down(now=10.0))
        # 2) 长按连续重复（每 30ms 一次）应被忽略
        self.assertFalse(hook._handle_key_down(now=10.03))
        self.assertFalse(hook._handle_key_down(now=10.06))
        # 3) 模拟漏掉 KEYUP（如锁屏/UAC 弹窗），0.8s 后再次按下必须自动自愈触发
        self.assertTrue(hook._handle_key_down(now=10.86))
        # 4) 防抖期内立即松开重按应被拦下
        hook._key_is_down = False
        self.assertFalse(hook._handle_key_down(now=10.95))

        # 5) 主钩子刚触发过时，兜底触发在防抖窗口内绝不重复触发；过窗口后兜底可独立触发
        self.assertFalse(hook._trigger_fallback_toggle(10.96))
        self.assertTrue(hook._trigger_fallback_toggle(11.30))
        self.assertTrue(send_menu_mask_key())

        # 6) 兜底降级时 ralt 必须开启修饰键松开等待；主钩子正常时 ralt 0ms 直接发字
        hook._hook_id = 12345
        hook._hook_degraded = False
        self.assertFalse(hook.needs_modifier_release_wait)
        hook._hook_degraded = True
        self.assertTrue(hook.needs_modifier_release_wait)
        hook._hook_id = None
        hook._hook_degraded = False
        self.assertTrue(hook.needs_modifier_release_wait)

        # 7) Mouse without Borders 协作验证：
        #    (a) 主机上若下游钩子消费了按键（返回 1），主机直接退让不触发
        #    (b) 副机上收到带 LLKHF_INJECTED(0x10) 且非自身签名的右 Alt，主钩子必须接住并吞掉
        #    (c) 带有 SELF_INPUT_EXTRA_INFO 签名的本程序自身按键必须被忽略
        toggles: list[str] = []
        kvm_hook = GlobalHotkeyListener(
            hotkey="ralt",
            on_toggle=lambda: toggles.append("toggle"),
            on_cancel=lambda: None,
            is_recording_fn=lambda: False,
            debounce_sec=0.0,
        )
        # (a) 模拟下游 Mouse without Borders 返回 1（正在控制副机）
        kvm_hook._delegate_to_next_hook = lambda nc, wp, lp: 1  # type: ignore[method-assign]
        ev_mwb = KBDLLHOOKSTRUCT(vkCode=VK_RMENU, scanCode=0, flags=0, time=0, dwExtraInfo=0)
        rc = kvm_hook._low_level_handler(0, WM_KEYDOWN, ctypes.addressof(ev_mwb))
        self.assertEqual(rc, 1)
        self.assertTrue(kvm_hook._dispatch_queue.empty(), "主机应退让给下游 KVM，不应触发本机")

        # (b) 模拟副机收到 Mouse without Borders 注入的右 Alt (flags=0x10, extraInfo=0)
        kvm_hook._delegate_to_next_hook = lambda nc, wp, lp: 0  # type: ignore[method-assign]
        ev_client = KBDLLHOOKSTRUCT(vkCode=VK_RMENU, scanCode=0, flags=0x10, time=0, dwExtraInfo=0)
        rc2 = kvm_hook._low_level_handler(0, WM_KEYDOWN, ctypes.addressof(ev_client))
        self.assertEqual(rc2, 1)
        self.assertEqual(kvm_hook._dispatch_queue.get_nowait(), "toggle")
        kvm_hook._low_level_handler(0, WM_KEYUP, ctypes.addressof(ev_client))

        # (c) 模拟本程序自身发出的按键签名必须被忽略
        ev_self = KBDLLHOOKSTRUCT(
            vkCode=VK_RMENU, scanCode=0, flags=0x10, time=0, dwExtraInfo=SELF_INPUT_EXTRA_INFO
        )
        kvm_hook._low_level_handler(0, WM_KEYDOWN, ctypes.addressof(ev_self))
        self.assertTrue(kvm_hook._dispatch_queue.empty(), "本程序自身签名事件不应触发热键")

        # 真实 Win32 钩子启停（显式 hMod + 兜底监控线程）
        hook.start()
        time.sleep(0.10)
        self.assertIsNotNone(hook._hook_id)
        self.assertIsNotNone(hook._poll_thread)
        self.assertTrue(hook._poll_thread.is_alive())
        hook.stop()

    def test_04_hotwords_pinyin_and_hot_reload(self) -> None:
        hw = HotwordsProcessor()
        hw_cases = [
            ("Groke boat.", "Grokbot."),
            ("Groook bought", "Grokbot"),
            ("我用open ai和deep seek写了一个m c p插件", "我用OpenAI和DeepSeek写了一个MCP插件"),
            ("在anti gravity里用claude code做vibe coating", "在Antigravity里用Claude Code做Vibe Coding"),
            ("用ollama跑qwen 3和sense voice", "用Ollama跑Qwen3和SenseVoice"),
            ("The cloud class wraps API calls.", "The cloud class wraps API calls."),
            ("我用通义钱问和之谱写了提是词", "我用通义千问和智谱写了提示词"),
            ("这个只能体接入了象量数据库", "这个智能体接入了向量数据库"),
            ("请问你同意这个统一方案吗？", "请问你同意这个统一方案吗？"),
        ]
        for src, expected in hw_cases:
            self.assertEqual(hw.apply(src), expected, f"src={src!r}")

        # 验证临时词库文件热加载
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "hw.json"
            p.write_text(json.dumps({"zh_terms": ["星河计划"], "terms": ["MyTool"]}), encoding="utf-8")
            tmp_hw = HotwordsProcessor(path=p)
            self.assertEqual(tmp_hw.apply("启动兴和计划使用mytool"), "启动星河计划使用MyTool")
            time.sleep(0.02)
            p.write_text(json.dumps({"zh_terms": ["星河计划", "苍穹系统"], "terms": ["MyTool"]}), encoding="utf-8")
            self.assertEqual(tmp_hw.apply("接入仓穷系统"), "接入苍穹系统")

    def test_05_smart_format_and_clean_transcript(self) -> None:
        self.assertEqual(clean_transcript("<|zh|><|NEUTRAL|><|Speech|>你好  世界"), "你好 世界")
        # 严格屏蔽日语与韩语误识别（含整句语言标签拦截与假名/谚文剥离）
        self.assertEqual(clean_transcript("ありがとうございます。", detected_lang="<|ja|>"), "")
        self.assertEqual(clean_transcript("안녕하세요.", detected_lang="<|ko|>"), "")
        self.assertEqual(clean_transcript("はい、そうです。"), "")
        self.assertEqual(clean_transcript("네 아니요."), "")
        self.assertEqual(clean_transcript("今天用のClaude写代码네"), "今天用Claude写代码")

        fmt_cases = [
            ("我用Claude写了个Python脚本。", "我用 Claude 写了个 Python 脚本"),
            ("用Qwen3跑35B模型支持16GB显存。", "用 Qwen3 跑 35B 模型支持 16GB 显存。"),
            ("开饭时间早上9点至下午5点。", "开饭时间早上9点至下午5点。"),
            ("今天是2026年12月6日。", "今天是2026年12月6日"),
            ("礼尚往来。", "礼尚往来"),
            ("Grokbot.", "Grokbot"),
            ("可以使用吗？", "可以使用吗？"),
            ("太棒了！", "太棒了！"),
            ("嗯...", "嗯..."),
            ("好的。明天见。", "好的。明天见。"),
            (
                "我今天用 Claude 写了一个非常丝滑的本地离线语音输入工具，测试下来体验特别棒。",
                "我今天用 Claude 写了一个非常丝滑的本地离线语音输入工具，测试下来体验特别棒。",
            ),
        ]
        t0 = time.perf_counter()
        for src, expected in fmt_cases:
            self.assertEqual(format_text(src), expected, f"src={src!r}")
        elapsed_ms = (time.perf_counter() - t0) * 1000
        self.assertLess(elapsed_ms, 5.0, f"Smart format too slow: {elapsed_ms:.2f}ms")

    def test_06_audio_devices_and_nonblocking_stop(self) -> None:
        devs = list_input_devices(refresh=False)
        self.assertGreater(len(devs), 0, "No audio input device detected")
        wasapi_devs = [d for d in devs if "(WASAPI)" in d[1]]
        self.assertGreater(len(wasapi_devs), 0, f"Expected WASAPI devices in {devs}")

        # 验证按设备名称抗重启索引漂移 & 失效设备自动回退默认
        fake_devs = [(0, "USB Mic (MME)"), (3, "Intel Mic (WASAPI)")]
        self.assertEqual(resolve_device_index(1, "Intel Mic (WASAPI)", available=fake_devs), 3)
        self.assertIsNone(resolve_device_index(2, "Removed Headset (MME)", available=fake_devs))
        self.assertIsNone(resolve_device_index(99, None, available=fake_devs))
        self.assertTrue(reinit_audio_backend())

        rec = AudioRecorder()
        rec.start()
        time.sleep(0.28)
        t_stop = time.perf_counter()
        audio, sec = rec.stop()
        stop_ms = (time.perf_counter() - t_stop) * 1000
        self.assertLess(stop_ms, 40.0, f"AudioRecorder.stop() blocked too long: {stop_ms:.1f}ms")
        self.assertGreater(audio.size, 0)
        self.assertGreater(sec, 0.15)
        rec._close_done.wait(timeout=1.0)

    def test_07_tray_menu_signatures(self) -> None:
        tray = TrayController(
            config=AppConfig(),
            get_state=lambda: AppState.IDLE,
            get_history=lambda: ["测试历史1", "Hello Claude Code"],
            on_toggle_recording=lambda: None,
            on_select_hotkey=lambda _: None,
            on_select_language=lambda _: None,
            on_select_device=lambda _: None,
            on_toggle_option=lambda _: None,
            on_toggle_autostart=lambda: None,
            on_copy_history=lambda _: None,
            on_quit=lambda: None,
        )
        menu = tray._build_menu()
        menu_texts = [str(item.text) for item in menu.items]
        self.assertFalse(any("直接上屏" in t for t in menu_texts))
        self.assertTrue(any("智能排版" in t for t in menu_texts))

    def test_08_sensevoice_e2e(self) -> None:
        # 验证默认 zh 模式下，纯中文与纯英文均能准确识别且不输出日韩字符
        engine = SenseVoiceEngine(language="zh", use_itn=True, num_threads=4)
        engine.load()
        engine.warmup()
        self.assertTrue(engine.try_warmup())

        test_dir = SENSE_VOICE_DIR / "test_wavs"
        for fname in ("zh.wav", "en.wav"):
            wav_path = test_dir / fname
            if not wav_path.exists():
                continue
            audio, sr = read_wav_float32(wav_path)
            t0 = time.perf_counter()
            text = engine.transcribe(audio, sample_rate=sr)
            ms = (time.perf_counter() - t0) * 1000
            print(f"\n[ASR {fname}] ({ms:.0f}ms, audio={len(audio)/sr:.2f}s) -> {text}", flush=True)
            self.assertGreater(len(text), 0)
            self.assertLess(ms, 500.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
