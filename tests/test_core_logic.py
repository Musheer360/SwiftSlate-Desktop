"""Comprehensive unit tests for SwiftSlate Desktop core logic.

Runs on both Windows and Linux CI without requiring real Win32 hooks or network calls.
"""

import ctypes
import http.client
import importlib.machinery
import importlib.util
import io
import json
import pathlib
import tempfile
import unittest
from unittest import mock
import urllib.error


def _load_swiftslate():
    src_path = pathlib.Path(__file__).parents[1] / "SwiftSlate.pyw"
    loader = importlib.machinery.SourceFileLoader("swiftslate_app", str(src_path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


SS = _load_swiftslate()


class _FakeResponse:
    def __init__(self, payload: bytes):
        self._buf = io.BytesIO(payload)

    def read(self, n=-1):
        return self._buf.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _FakeUser32:
    """Minimal mock of Win32 user32 for deterministic, cross-platform tests."""

    def __init__(self, fg_hwnd=100, owner_hwnd=100, seq=1):
        self.fg_hwnd = fg_hwnd
        self.owner_hwnd = owner_hwnd
        self.seq = seq
        self.key_state_map = {}
        self.async_key_map = {}
        self.to_unicode_chars = ""
        self.to_unicode_ret = 0
        self.destroyed_hwnds = []
        self.posted_messages = []
        self.menu_result = 0
        self.get_key_state_calls = []

    def GetForegroundWindow(self):
        return self.fg_hwnd

    def GetClipboardOwner(self):
        return self.owner_hwnd

    def GetClipboardSequenceNumber(self):
        return self.seq

    def GetKeyboardState(self, buf):
        for i in range(256):
            buf[i] = 0
        return 1

    def GetKeyState(self, vk):
        self.get_key_state_calls.append(vk)
        return self.key_state_map.get(vk, 0)

    def GetAsyncKeyState(self, vk):
        return self.async_key_map.get(vk, 0)

    def GetWindowThreadProcessId(self, hwnd, pid_ptr):
        return 1

    def GetKeyboardLayout(self, tid):
        return 0x0409

    def ToUnicodeEx(self, vkey, scan, kstate, char_buf, size, flags, layout):
        # Deliberately write WITHOUT null-terminating beyond ret to verify [:ret] slicing
        for i, ch in enumerate(self.to_unicode_chars[:size]):
            char_buf[i] = ch
        return self.to_unicode_ret

    def SetForegroundWindow(self, hwnd):
        return 1

    def CreatePopupMenu(self):
        return 999

    def AppendMenuW(self, hmenu, flags, uid, text):
        return 1

    def GetCursorPos(self, pt_ref):
        return 1

    def TrackPopupMenu(self, hmenu, flags, x, y, res, hwnd, rect):
        return self.menu_result

    def DestroyMenu(self, hmenu):
        return 1

    def PostMessageW(self, hwnd, msg, wparam, lparam):
        self.posted_messages.append((hwnd, msg, wparam, lparam))
        return 1

    def DestroyWindow(self, hwnd):
        self.destroyed_hwnds.append(hwnd)
        return 1

    def DefWindowProcW(self, hwnd, msg, wparam, lparam):
        return 0


class TriggerAndParsingTest(unittest.TestCase):
    def test_extract_trigger_handles_whatsapp_and_richtext_trailing_noise(self):
        # Reproduces Issue #3 (WhatsApp/WebView2 trailing newline & zero-width space)
        for sample in (
            "?eml",
            "?eml\n",
            "?eml\r\n",
            "?eml\u200b\n",
            "?eml\ufeff \u00a0\r\n",
        ):
            matched, before = SS._extract_trigger_from_field(sample, "?eml")
            self.assertTrue(matched, f"Failed to match {sample!r}")
            self.assertEqual("", before)

        matched, before = SS._extract_trigger_from_field("hello world ?eml\r\n\u200b", "?eml")
        self.assertTrue(matched)
        self.assertEqual("hello world ", before)

    def test_extract_trigger_rejects_mid_text_trigger(self):
        matched, before = SS._extract_trigger_from_field("line 1 ?eml\nline 2", "?eml")
        self.assertFalse(matched)
        self.assertEqual("line 1 ?eml\nline 2", before)

    def test_extract_trigger_case_insensitive_for_translate(self):
        matched, before = SS._extract_trigger_from_field("Hello ?translate:ES\n", "?translate:es", case_insensitive=True)
        self.assertTrue(matched)
        self.assertEqual("Hello ", before)

    def test_classify_error_treats_http_exceptions_as_network(self):
        self.assertEqual(SS.ERR_NETWORK, SS.classify_error(http.client.RemoteDisconnected("closed")))
        self.assertEqual(SS.ERR_NETWORK, SS.classify_error(http.client.IncompleteRead(b"")))
        self.assertEqual(SS.ERR_NETWORK, SS.classify_error(http.client.BadStatusLine("bad")))
        self.assertEqual(SS.ERR_NETWORK, SS.classify_error(urllib.error.URLError("dns")))
        self.assertEqual(SS.ERR_RATE_LIMIT, SS.classify_error(None, 429))
        self.assertEqual(SS.ERR_INVALID_KEY, SS.classify_error(None, 403))
        self.assertEqual(SS.ERR_SERVER, SS.classify_error(None, 503))

    def test_is_local_endpoint_handles_ipv6_and_ipv4(self):
        self.assertTrue(SS._is_local_endpoint("http://localhost:11434/v1"))
        self.assertTrue(SS._is_local_endpoint("http://127.0.0.1:8080/v1"))
        self.assertTrue(SS._is_local_endpoint("http://[::1]:11434/v1"))
        self.assertFalse(SS._is_local_endpoint("http://example.com/v1"))
        self.assertFalse(SS._is_local_endpoint("http://192.168.1.50:11434/v1"))


class ConfigAndCatalogTest(unittest.TestCase):
    def setUp(self):
        self._orig_dir = SS.script_dir
        self._orig_state = (
            SS.config, SS.commands, list(SS.api_keys), SS.model, SS.prefix,
            SS.translate_prefix, SS.provider, SS.temperature, SS.custom_endpoint,
            SS.key_delay, SS.spinner_mode,
        )
        SS._live_model_cache.clear()
        self.tmpdir = tempfile.TemporaryDirectory()
        SS.script_dir = self.tmpdir.name

    def tearDown(self):
        SS.script_dir = self._orig_dir
        (
            SS.config, SS.commands, SS.api_keys, SS.model, SS.prefix,
            SS.translate_prefix, SS.provider, SS.temperature, SS.custom_endpoint,
            SS.key_delay, SS.spinner_mode,
        ) = self._orig_state
        SS._live_model_cache.clear()
        self.tmpdir.cleanup()

    def _write_config(self, obj):
        (pathlib.Path(self.tmpdir.name) / "config.json").write_text(json.dumps(obj), encoding="utf-8")

    def test_invalid_config_leaves_previous_state_untouched(self):
        self._write_config({"provider": "groq", "model": SS.DEFAULT_GROQ_MODEL, "api_keys": ["k1"]})
        with mock.patch.object(SS, "notify"):
            self.assertTrue(SS.load_config())
            self.assertEqual("groq", SS.provider)
            self.assertEqual(["k1"], SS.api_keys)

            # Now write a broken config (empty keys)
            self._write_config({"provider": "gemini", "model": SS.DEFAULT_GEMINI_MODEL, "api_keys": []})
            self.assertFalse(SS.load_config())
            self.assertEqual("groq", SS.provider)
            self.assertEqual(["k1"], SS.api_keys)

    def test_ipv6_localhost_custom_endpoint_does_not_warn(self):
        self._write_config({
            "provider": "custom",
            "endpoint": "http://[::1]:11434/v1",
            "model": "llama3",
            "api_keys": ["none"],
        })
        with mock.patch.object(SS, "notify") as mock_notify:
            self.assertTrue(SS.load_config())
            self.assertEqual("custom", SS.provider)
            mock_notify.assert_not_called()

    def test_invalid_custom_endpoint_falls_back_to_gemini_default_without_live_fetch(self):
        self._write_config({
            "provider": "custom",
            "endpoint": "",
            "api_keys": ["k1"],
        })
        with mock.patch.object(SS, "notify"), mock.patch.object(SS, "fetch_live_models") as mock_fetch:
            self.assertTrue(SS.load_config())
            self.assertEqual("gemini", SS.provider)
            self.assertEqual(SS.DEFAULT_GEMINI_MODEL, SS.model)
            mock_fetch.assert_not_called()

    def test_offline_live_catalog_preserves_configured_model_and_retries_later(self):
        self._write_config({
            "provider": "groq",
            "model": "qwen/qwen3.8-27b",
            "api_keys": ["bad-key", "good-key"],
        })
        with mock.patch.object(SS, "notify") as mock_notify, \
                mock.patch.object(SS, "_fetch_groq_models", return_value=None) as mock_fetch:
            self.assertTrue(SS.load_config())
            # Must NOT downgrade to default when offline, and must try all keys
            self.assertEqual("qwen/qwen3.8-27b", SS.model)
            self.assertEqual(2, mock_fetch.call_count)
            mock_notify.assert_not_called()

        # Once online, second load retries (wasn't permanently poisoned by offline boot)
        with mock.patch.object(SS, "notify"), \
                mock.patch.object(SS, "_fetch_groq_models", side_effect=[None, ["qwen/qwen3.8-27b"]]) as mock_fetch:
            self.assertTrue(SS.load_config())
            self.assertEqual("qwen/qwen3.8-27b", SS.model)
            self.assertEqual(2, mock_fetch.call_count)

        # Now cached: third load does not hit network
        with mock.patch.object(SS, "notify"), \
                mock.patch.object(SS, "_fetch_groq_models") as mock_fetch:
            self.assertTrue(SS.load_config())
            mock_fetch.assert_not_called()

    def test_unknown_model_falls_back_when_live_catalog_succeeds_without_it(self):
        self._write_config({
            "provider": "groq",
            "model": "nonexistent/typo-model",
            "api_keys": ["k1"],
        })
        with mock.patch.object(SS, "notify") as mock_notify, \
                mock.patch.object(SS, "_fetch_groq_models", return_value=["qwen/qwen3.8-27b"]):
            self.assertTrue(SS.load_config())
            self.assertEqual(SS.DEFAULT_GROQ_MODEL, SS.model)
            mock_notify.assert_called()


class ApiCallAndRetryTest(unittest.TestCase):
    def setUp(self):
        self._orig = (
            list(SS.api_keys), SS.provider, SS.model, SS.custom_endpoint,
            SS._key_robin_index, dict(SS._rate_limited_keys), dict(SS._invalid_keys),
        )
        SS._key_robin_index = 0
        SS._rate_limited_keys.clear()
        SS._invalid_keys.clear()

    def tearDown(self):
        (
            SS.api_keys, SS.provider, SS.model, SS.custom_endpoint,
            SS._key_robin_index, rl, inv,
        ) = self._orig
        SS._rate_limited_keys.clear()
        SS._rate_limited_keys.update(rl)
        SS._invalid_keys.clear()
        SS._invalid_keys.update(inv)

    def test_single_key_retries_once_on_transient_network_or_http_exception(self):
        SS.api_keys = ["only-key"]
        SS.provider = "groq"
        SS.model = SS.DEFAULT_GROQ_MODEL

        calls = []

        def fake_call(text, sys_content, key, endpoint):
            calls.append(key)
            if len(calls) == 1:
                raise http.client.IncompleteRead(b"partial")
            return "Fixed text."

        with mock.patch.object(SS, "_call_openai_compatible", side_effect=fake_call), \
                mock.patch.object(SS, "_check_network", return_value=True), \
                mock.patch.object(SS.time, "sleep") as mock_sleep:
            result, err = SS.call_api("raw", "fix")
            self.assertEqual("Fixed text.", result)
            self.assertIsNone(err)
            self.assertEqual(["only-key", "only-key"], calls)
            mock_sleep.assert_called_once_with(1)

    def test_single_key_does_not_sleep_after_final_failed_attempt(self):
        SS.api_keys = ["only-key"]
        SS.provider = "groq"
        SS.model = SS.DEFAULT_GROQ_MODEL

        with mock.patch.object(SS, "_call_openai_compatible", side_effect=urllib.error.URLError("timeout")), \
                mock.patch.object(SS, "_check_network", return_value=True), \
                mock.patch.object(SS.time, "sleep") as mock_sleep:
            result, err = SS.call_api("raw", "fix")
            self.assertIsNone(result)
            self.assertIn("Provider unreachable", err)
            # Sleeps once before retry #2, NOT after attempt #2 fails
            mock_sleep.assert_called_once_with(1)

    def test_local_custom_endpoint_skips_public_internet_check(self):
        SS.api_keys = ["none"]
        SS.provider = "custom"
        SS.custom_endpoint = "http://localhost:11434/v1"
        SS.model = "llama3"

        with mock.patch.object(SS, "_call_openai_compatible", side_effect=urllib.error.URLError("refused")), \
                mock.patch.object(SS, "_check_network") as mock_net, \
                mock.patch.object(SS.time, "sleep"):
            result, err = SS.call_api("raw", "fix")
            self.assertIsNone(result)
            self.assertIn("Provider unreachable", err)
            mock_net.assert_not_called()

    def test_three_key_rotation_visits_all_distinct_keys_without_repeats(self):
        SS.api_keys = ["key-A", "key-B", "key-C"]
        SS.provider = "groq"
        SS.model = SS.DEFAULT_GROQ_MODEL
        seen = []

        def fake_call(text, sys_content, key, endpoint):
            seen.append(key)
            if len(seen) == 1:
                raise urllib.error.HTTPError("http://x", 500, "err", {}, io.BytesIO(b""))
            if len(seen) == 2:
                raise urllib.error.HTTPError("http://x", 429, "rl", {"Retry-After": "60"}, io.BytesIO(b""))
            return f"Success from {key}"

        with mock.patch.object(SS, "_call_openai_compatible", side_effect=fake_call):
            result, err = SS.call_api("raw", "fix")
            self.assertIsNotNone(result)
            self.assertIsNone(err)
            self.assertEqual(3, len(seen))
            self.assertEqual({"key-A", "key-B", "key-C"}, set(seen))

    def test_gemini_ignores_thought_parts_and_joins_text_parts(self):
        SS.model = SS.DEFAULT_GEMINI_MODEL
        SS.temperature = 0.5
        payload = json.dumps({
            "candidates": [{
                "finishReason": "STOP",
                "content": {
                    "parts": [
                        {"thought": True, "text": "internal reasoning"},
                        {"text": "Hello "},
                        {"text": "world."},
                    ]
                },
            }]
        }).encode("utf-8")

        with mock.patch.object(SS._secure_opener, "open", return_value=_FakeResponse(payload)):
            out = SS._call_gemini("hi", "fix", "k1")
            self.assertEqual("Hello world.", out)


class HandlersClipboardAndTrayTest(unittest.TestCase):
    def setUp(self):
        self._orig_user32 = SS.user32
        self._orig_hwnd = SS.hwnd_main
        self._orig_internal = SS.internal_clipboard
        self._orig_last = SS.last_original_text
        self._orig_prefix = SS.prefix
        self._orig_spinner = SS.spinner_mode
        self._orig_key_delay = SS.key_delay
        self._orig_tray_ver = SS._tray_icon_version
        self._orig_taskbar_msg = SS._wm_taskbar_created
        self._orig_notify_added = SS._notify_icon_added
        self._orig_triggers = (SS.trigger_strings, SS.trigger_last_chars, SS.commands, SS.api_keys, SS.provider, SS.model)
        SS.prefix = "?"
        SS.internal_clipboard = None
        SS.last_original_text = None
        SS.processing = False
        SS.abort_event.clear()
        SS.spinner_mode = "off"
        SS.key_delay = 0.0
        SS.hwnd_main = 555

    def tearDown(self):
        SS.user32 = self._orig_user32
        SS.hwnd_main = self._orig_hwnd
        SS.internal_clipboard = self._orig_internal
        SS.last_original_text = self._orig_last
        SS.prefix = self._orig_prefix
        SS.spinner_mode = self._orig_spinner
        SS.key_delay = self._orig_key_delay
        SS._tray_icon_version = self._orig_tray_ver
        SS._wm_taskbar_created = self._orig_taskbar_msg
        SS._notify_icon_added = self._orig_notify_added
        SS.trigger_strings, SS.trigger_last_chars, SS.commands, SS.api_keys, SS.provider, SS.model = self._orig_triggers
        SS.processing = False
        SS.abort_event.clear()

    def test_clipboard_paste_and_replace_use_prev_clip_not_clobbered_clipboard(self):
        fake_u32 = _FakeUser32(fg_hwnd=100, owner_hwnd=555, seq=7)
        SS.user32 = fake_u32
        pasted = []
        clip_writes = []

        def fake_paste(text, expected_hwnd=None):
            pasted.append((text, expected_hwnd))
            return True

        def fake_set_clip(text, extra_formats=None):
            clip_writes.append((text, extra_formats))
            return True

        with mock.patch.object(SS, "grab_field_text", return_value=("prefix ?paste\n", "SAVED_CLIP", [])), \
                mock.patch.object(SS, "get_clipboard_text", return_value="prefix ?paste\n"), \
                mock.patch.object(SS, "paste_text", side_effect=fake_paste), \
                mock.patch.object(SS, "set_clipboard_silent", side_effect=fake_set_clip), \
                mock.patch.object(SS, "_notify_debounced"), \
                mock.patch.object(SS.time, "sleep"):
            SS.do_clipboard_command("paste")

        self.assertEqual([("prefixSAVED_CLIP", 100)], pasted)
        self.assertEqual([("SAVED_CLIP", [])], clip_writes)

        pasted.clear()
        with mock.patch.object(SS, "grab_field_text", return_value=("old ?replace\r\n", "NEW_TEXT", [])), \
                mock.patch.object(SS, "get_clipboard_text", return_value="old ?replace\r\n"), \
                mock.patch.object(SS, "paste_text", side_effect=fake_paste), \
                mock.patch.object(SS, "set_clipboard_silent", side_effect=fake_set_clip), \
                mock.patch.object(SS, "_notify_debounced"), \
                mock.patch.object(SS.time, "sleep"):
            SS.do_clipboard_command("replace")

        self.assertEqual([("NEW_TEXT", 100)], pasted)

    def test_transform_clipboard_fallback_not_wiped_when_prev_extra_nonempty(self):
        fake_u32 = _FakeUser32(fg_hwnd=100, owner_hwnd=555, seq=10)
        SS.user32 = fake_u32
        clip_writes = []

        def fake_set_clip(text, extra_formats=None):
            clip_writes.append((text, extra_formats))
            return True

        def fake_call_api(text, prompt):
            # Simulate user switching windows during API call
            fake_u32.fg_hwnd = 200
            return "TRANSFORMED", None

        with mock.patch.object(SS, "grab_field_text", return_value=("hello ?fix\r\n\u200b", "old", [(16, b"loc")])), \
                mock.patch.object(SS, "call_api", side_effect=fake_call_api), \
                mock.patch.object(SS, "set_clipboard_silent", side_effect=fake_set_clip), \
                mock.patch.object(SS, "_notify_debounced") as mock_toast, \
                mock.patch.object(SS.time, "sleep"):
            SS.do_transform("fix", "fix grammar")

        # Result must remain on clipboard; finally must NOT overwrite it with ("", [(16, b"loc")])
        self.assertEqual([("TRANSFORMED", None)], clip_writes)
        mock_toast.assert_called_with("Window lost focus - result copied to clipboard.", SS.NIIF_INFO)

    def test_replacer_whatsapp_trailing_noise_and_abort_clipboard_preservation(self):
        fake_u32 = _FakeUser32(fg_hwnd=100, owner_hwnd=555, seq=5)
        SS.user32 = fake_u32
        pasted = []
        clip_writes = []

        with mock.patch.object(SS, "grab_field_text", return_value=("?eml\r\n\u200b", "prev", [])), \
                mock.patch.object(SS, "paste_text", side_effect=lambda t, expected_hwnd=None: (pasted.append(t), True)[1]), \
                mock.patch.object(SS, "set_clipboard_silent", side_effect=lambda t, extra_formats=None: (clip_writes.append(t), True)[1]), \
                mock.patch.object(SS, "_notify_debounced"), \
                mock.patch.object(SS.time, "sleep"):
            SS.do_replacer("eml", "replacer-text", "me@example.com")

        self.assertEqual(["me@example.com"], pasted)
        self.assertEqual(["prev"], clip_writes)

        # Now test focus loss during slow shell replacer -> must NOT paste into new window,
        # and must preserve replacement on clipboard without overwriting with prev_clip.
        pasted.clear()
        clip_writes.clear()

        def grab_and_lose_focus():
            return ("?ip\n", "prev", [(49161, b"html")])

        class _FakeProc:
            pid = 1234
            returncode = 0

            def wait(self, timeout=None):
                fake_u32.fg_hwnd = 999  # User switched window while command ran
                return 0

        def fake_popen(cmd, shell, stdout, stderr, creationflags):
            stdout.write(b"1.2.3.4\n")
            return _FakeProc()

        with mock.patch.object(SS, "grab_field_text", side_effect=grab_and_lose_focus), \
                mock.patch.object(SS.subprocess, "Popen", side_effect=fake_popen), \
                mock.patch.object(SS, "paste_text", side_effect=lambda t, expected_hwnd=None: (pasted.append(t), True)[1]), \
                mock.patch.object(SS, "set_clipboard_silent", side_effect=lambda t, extra_formats=None: (clip_writes.append(t), True)[1]), \
                mock.patch.object(SS, "_notify_debounced") as mock_toast, \
                mock.patch.object(SS.time, "sleep"):
            SS.do_replacer("ip", "replacer-shell", "curl -s https://ifconfig.me")

        self.assertEqual([], pasted)
        self.assertEqual(["1.2.3.4"], clip_writes)
        mock_toast.assert_called_with("Window lost focus - replacement copied to clipboard.", SS.NIIF_INFO)

    def test_keystroke_aborts_on_escape_backspace_and_uses_getkeystate_and_ret_slice(self):
        fake_u32 = _FakeUser32(fg_hwnd=100)
        SS.user32 = fake_u32
        SS.last_fg_hwnd = 100
        SS.last_typed_vkey = 0x58
        SS.last_typed_vkey_time = 0.0

        # Escape during processing must set abort_event
        SS.processing = True
        SS.abort_event.clear()
        SS._process_keystroke_inner(0x1B, 0)
        self.assertTrue(SS.abort_event.is_set())

        # Backspace during processing must set abort_event
        SS.abort_event.clear()
        SS._process_keystroke_inner(0x08, 0)
        self.assertTrue(SS.abort_event.is_set())

        # Normal keystroke uses GetKeyState(0x14) and slices char_buffer[:ret]
        SS.processing = False
        SS.abort_event.clear()
        SS.keystroke_buffer.clear()
        SS.char_buffer[0] = "X"
        SS.char_buffer[1] = "Z"  # Stale second char from a previous ret == 2 call
        fake_u32.to_unicode_chars = "a"
        fake_u32.to_unicode_ret = 1
        SS._process_keystroke_inner(0x41, 0)
        self.assertIn(0x14, fake_u32.get_key_state_calls)
        self.assertEqual("a", "".join(SS.keystroke_buffer))

    def test_transform_frame0_skipped_when_aborted_early_and_timeout_failure_respects_focus(self):
        fake_u32 = _FakeUser32(fg_hwnd=100, owner_hwnd=555, seq=20)
        SS.user32 = fake_u32
        SS.spinner_mode = "animated"
        pasted = []
        clip_writes = []

        def grab_and_abort():
            SS.abort_event.set()
            return ("hello ?fix", "old", [])

        with mock.patch.object(SS, "grab_field_text", side_effect=grab_and_abort), \
                mock.patch.object(SS, "call_api", return_value=("DONE", None)), \
                mock.patch.object(SS, "set_clipboard_silent", side_effect=lambda t, extra_formats=None: (clip_writes.append(t), True)[1]), \
                mock.patch.object(SS, "paste_text", side_effect=lambda t, expected_hwnd=None: (pasted.append(t), True)[1]), \
                mock.patch.object(SS, "_notify_debounced"), \
                mock.patch.object(SS.time, "sleep"):
            SS.do_transform("fix", "fix grammar")

        # Frame 0 must NOT have been pasted/written when abort_event was already set;
        # only final result copied to clipboard.
        self.assertEqual([], pasted)
        self.assertEqual(["DONE"], clip_writes)

    def test_bare_modifier_fast_exits_without_win32_calls_and_prefix_short_circuits(self):
        fake_u32 = _FakeUser32(fg_hwnd=100)
        SS.user32 = fake_u32
        SS.last_fg_hwnd = 100
        SS.prefix = "?"
        SS.translate_prefix = "?translate:"
        SS.trigger_strings = {"fix": "?fix"}
        SS.trigger_last_chars = {"x", "a", "f", "i"}
        SS.keystroke_buffer.clear()

        # Bare Shift (0x10) must exit immediately without calling GetKeyState / ToUnicodeEx
        with mock.patch.object(fake_u32, "GetForegroundWindow", wraps=fake_u32.GetForegroundWindow) as m_fg:
            SS._process_keystroke_inner(0x10, 0)
            m_fg.assert_not_called()

        # Typing 'x' without '?' in buffer must NOT trigger handle_trigger
        fake_u32.to_unicode_chars = "x"
        fake_u32.to_unicode_ret = 1
        with mock.patch.object(SS, "handle_trigger") as m_trig:
            SS._process_keystroke_inner(0x58, 0)
            m_trig.assert_not_called()

        # Typing '?fix' MUST trigger 'fix'
        SS.keystroke_buffer.clear()
        with mock.patch.object(SS, "handle_trigger") as m_trig:
            for vk, ch in ((0xBF, "?"), (0x46, "f"), (0x49, "i"), (0x58, "x")):
                fake_u32.to_unicode_chars = ch
                fake_u32.to_unicode_ret = 1
                SS._process_keystroke_inner(vk, 0)
            m_trig.assert_called_once_with("fix")

    def test_check_and_reload_configs_defers_while_processing_then_reloads(self):
        orig_dir = SS.script_dir
        orig_mtimes = (SS._config_mtime, SS._commands_mtime)
        with tempfile.TemporaryDirectory() as td:
            SS.script_dir = td
            cfg = pathlib.Path(td) / "config.json"
            cmds = pathlib.Path(td) / "commands.json"
            cfg.write_text(json.dumps({"provider": "groq", "model": SS.DEFAULT_GROQ_MODEL, "api_keys": ["k1"]}), encoding="utf-8")
            cmds.write_text("[]", encoding="utf-8")
            SS._config_mtime = 0
            SS._commands_mtime = 0
            try:
                SS.processing = True
                self.assertTrue(SS._check_and_reload_configs(str(cfg), str(cmds)))
                SS.processing = False
                with mock.patch.object(SS, "_notify_debounced") as m_toast, \
                        mock.patch.object(SS, "notify"):
                    self.assertFalse(SS._check_and_reload_configs(str(cfg), str(cmds)))
                    m_toast.assert_called_with("Config reloaded.", SS.NIIF_INFO)
                    # Second call with unchanged mtimes is a no-op
                    m_toast.reset_mock()
                    self.assertFalse(SS._check_and_reload_configs(str(cfg), str(cmds)))
                    m_toast.assert_not_called()
            finally:
                SS.processing = False
                SS.script_dir = orig_dir
                SS._config_mtime, SS._commands_mtime = orig_mtimes

    def test_tray_v4_lparam_opens_exit_menu_and_status(self):
        fake_u32 = _FakeUser32()
        fake_u32.menu_result = SS.MENU_ID_EXIT
        SS.user32 = fake_u32
        SS._tray_icon_version = SS.NOTIFYICON_VERSION_4

        class _FakePoint(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]

        # Under NOTIFYICON_VERSION_4, lParam packs uID in HIWORD and WM_CONTEXTMENU in LOWORD
        lparam_menu = (SS._NOTIFY_ID << 16) | SS.WM_CONTEXTMENU
        with mock.patch.object(SS, "wt", mock.Mock(POINT=_FakePoint)):
            SS.wnd_proc(555, SS.WM_TRAYICON, 0, lparam_menu)
        self.assertEqual([555], fake_u32.destroyed_hwnds)
        self.assertEqual([(555, SS.WM_NULL, 0, 0)], fake_u32.posted_messages)

        # Double-click with HIWORD = _NOTIFY_ID notifies status
        lparam_dbl = (SS._NOTIFY_ID << 16) | SS.WM_LBUTTONDBLCLK
        with mock.patch.object(SS, "notify") as mock_notify:
            SS.wnd_proc(555, SS.WM_TRAYICON, 0, lparam_dbl)
            mock_notify.assert_called_once()

        # TaskbarCreated re-adds tray icon
        SS._wm_taskbar_created = 0xC123
        SS._notify_icon_added = True
        with mock.patch.object(SS, "_ensure_notify_icon") as mock_ensure:
            SS.wnd_proc(555, 0xC123, 0, 0)
            mock_ensure.assert_called_once()


if __name__ == "__main__":
    unittest.main()
