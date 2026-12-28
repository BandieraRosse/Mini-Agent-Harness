"""Tests for the model-invoked view_image tool, protocol mapping, and cache reuse."""
import json
import struct
import tempfile
import zlib
from pathlib import Path
from unittest.mock import Mock

from miniagent import chat, images, responses
from miniagent.config import Config
from miniagent.core import Agent
from miniagent.presentation import ToolRecord, tool_fragments
from miniagent.processes import ProcessManager
from miniagent.security import Redactor
from miniagent.sessions import Session
from miniagent.tools import ToolRegistry
from miniagent.tools.vision import MAX_DECODED_PIXELS, MAX_VIEW_BYTES, parse_dimensions, patch_tokens, prepare_view_image
from tests.storage_case import StorageCase
from tests.test_core import call, completion


def make_png(width=64, height=48):
    def chunk(name, data):
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    rows = (b"\0" + b"\x10\x20\x30" * width) * height
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def make_minimal_jpeg(width=320, height=200):
    sof0 = struct.pack(">BHHB", 8, height, width, 3) + b"\x01\x11\x00\x02\x11\x00\x03\x11\x00"
    segment = b"\xff\xc0" + struct.pack(">H", len(sof0) + 2) + sof0
    return b"\xff\xd8" + segment + b"\xff\xd9"


def make_minimal_webp_vp8x(width=512, height=256):
    body = b"\x00\x00\x00\x00" + (width - 1).to_bytes(3, "little") + (height - 1).to_bytes(3, "little")
    vp8x = b"VP8X" + struct.pack("<I", len(body)) + body
    riff_body = b"WEBP" + vp8x
    return b"RIFF" + struct.pack("<I", len(riff_body)) + riff_body


class ViewImageTests(StorageCase):
    def setUp(self):
        super().setUp()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.session = Session(self.root, "openai", "gpt-5.4", save=True)
        self.addCleanup(self.session.close)
        self.ui = Mock(take_pending_inputs=Mock(return_value=[]))

    def _tools(self, config, mode="auto"):
        redact = Redactor()
        approve = lambda *_: True  # noqa: E731
        tools = ToolRegistry(self.root, ProcessManager(self.root, approve, redact), approve, redact)
        tools.bind_session(self.session)
        tools.bind_vision(config, mode)
        return tools

    def test_schema_visibility_follows_vision_capability_and_mode(self):
        vision_cfg = Config(provider="openai", model="gpt-5.4")
        text_cfg = Config(provider="deepseek", model="deepseek-reasoner")

        def names(tools):
            return {item["function"]["name"] for item in tools.schemas}

        self.assertIn("view_image", names(self._tools(vision_cfg, "auto")))
        self.assertNotIn("view_image", names(self._tools(vision_cfg, "off")))
        self.assertNotIn("view_image", names(self._tools(text_cfg, "auto")))
        self.assertIn("view_image", names(self._tools(text_cfg, "on")))

        denied = self._tools(text_cfg, "auto").execute("view_image", {"path": "x.png"})
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["error_code"], "PERMISSION_DENIED")

    def test_dimension_parsers_and_patch_token_estimation(self):
        self.assertEqual(parse_dimensions(make_png(128, 96), "image/png"), (128, 96))
        self.assertEqual(parse_dimensions(make_minimal_jpeg(640, 480), "image/jpeg"), (640, 480))
        self.assertEqual(parse_dimensions(make_minimal_webp_vp8x(1024, 512), "image/webp"), (1024, 512))
        # 1024x512 => 32 * 16 = 512 patches
        self.assertEqual(patch_tokens(1024, 512), 512)
        # Small images clamp to 256 minimum
        self.assertEqual(patch_tokens(64, 48), 256)
        # Huge images reject above 10.24M decoded pixels
        oversized = make_minimal_jpeg(4000, 3000)
        self.assertGreater(4000 * 3000, MAX_DECODED_PIXELS)
        with self.assertRaises(Exception):
            prepare_view_image(oversized, "original")

    def test_view_image_roundtrip_protocols_cache_and_persistence(self):
        img_path = self.root / "shot.png"
        img_path.write_bytes(make_png(128, 64))
        cfg = Config(provider="openai", model="gpt-5.4")
        tools = self._tools(cfg, "auto")
        client = Mock(config=cfg)
        client.complete.side_effect = [
            completion(None, [call("c1", json.dumps({"path": "shot.png", "detail": "original"}), "view_image")]),
            completion(None, [call("c2", json.dumps({"path": "shot.png", "detail": "high"}), "view_image")]),
            completion("done"),
        ]
        agent = Agent(client, self.session, tools, [], self.ui)
        self.assertTrue(agent.run("inspect screenshot"))

        # Second request carries the first tool image; third carries only the new observation.
        second_msgs = client.complete.call_args_list[1].args[0]
        tool_msg = next(m for m in second_msgs if m.get("role") == "tool" and m.get("tool_call_id") == "c1")
        self.assertTrue(tool_msg["tool_image_url"].startswith("data:image/png;base64,"))
        self.assertEqual(tool_msg["tool_image_detail"], "original")

        # Responses API embeds image inside function_call_output with original detail preserved.
        resp_body = responses.payload(cfg, second_msgs, tools.schemas, stream=False)
        fn_out = next(item for item in resp_body["input"] if item.get("type") == "function_call_output")
        self.assertIsInstance(fn_out["output"], list)
        self.assertEqual(fn_out["output"][0]["type"], "input_text")
        self.assertEqual(json.loads(fn_out['output'][0]['text'])['media_status'], 'attached')
        self.assertEqual(fn_out["output"][1]["type"], "input_image")
        self.assertEqual(fn_out["output"][1]["detail"], "original")

        # Chat Completions appends a user image message after the tool group, mapping original -> high.
        chat_cfg = Config(provider="openai", model="gpt-4o")
        chat_body = chat.payload(chat_cfg, second_msgs, tools.schemas, stream=False)
        tool_index = next(i for i, m in enumerate(chat_body["messages"]) if m.get("role") == "tool")
        followup = chat_body["messages"][tool_index + 1]
        self.assertEqual(followup["role"], "user")
        self.assertEqual(followup["content"][1]["type"], "image_url")
        self.assertEqual(followup["content"][1]["image_url"]["detail"], "high")
        self.assertNotIn("tool_image_url", chat_body["messages"][tool_index])
        self.assertNotIn("tool_image", chat_body["messages"][tool_index])

        # Identical bytes deduplicate to a single archive file; session files hold no base64.
        media_dir = self.session.directory / (self.session.data["id"] + ".media")
        self.assertEqual(len(list(media_dir.iterdir())), 1)
        stored_text = self.session.path.read_text(encoding="utf-8")
        journal = self.session.path.with_suffix(".jsonl")
        if journal.exists():
            stored_text += journal.read_text(encoding="utf-8")
        self.assertNotIn("data:image/", stored_text)
        self.assertNotIn("tool_image_url", stored_text)

        self._check_image_history(client.complete.call_args_list[2].args[0], cfg)

    def _check_image_history(self, third, cfg):
        old, new = [m for m in third if m['role'] == 'tool']
        self.assertEqual(json.loads(old['content'])['reason'], 'previously_sent')
        self.assertNotIn('tool_image_url', old)
        self.assertEqual(new['tool_image_detail'], 'high')
        self.assertNotIn('image_receipt', str(third))
        self.assertEqual(images.reserve_tool_images(self.session), 0)

        # Fail-closed when API destination changes.
        other_cfg = Config(provider="openai", model="gpt-5.4", base_url="https://example.invalid/v1")
        attached_other = images.attach_tool_images(self.session.active_messages(), self.session, other_cfg, "auto")
        self.assertFalse(any("tool_image_url" in m for m in attached_other))
        omitted = [json.loads(m['content']) for m in attached_other if m['role'] == 'tool']
        self.assertEqual([m['reason'] for m in omitted], ['destination_changed'] * 2)
        self.assertEqual(images.budget(self.session, 'auto', other_cfg)[0], 0)

        # Compaction archives older tool_image entries out of active window so neither reserve nor attach includes them.
        self.session.data["context_start"] = len(self.session.messages)
        self.assertEqual(images.reserve_tool_images(self.session), 0)
        attached_after = images.attach_tool_images(self.session.active_messages(), self.session, cfg, "auto")
        self.assertFalse(any("tool_image_url" in m for m in attached_after))

    def test_view_image_rejects_invalid_targets_and_detail(self):
        cfg = Config(provider="openai", model="gpt-5.4")
        tools = self._tools(cfg, "auto")
        (self.root / "note.txt").write_text("hello", encoding="utf-8")

        missing = tools.execute("view_image", {"path": "missing.png"})
        self.assertEqual(missing["error_code"], "NOT_FOUND")
        not_img = tools.execute("view_image", {"path": "note.txt"})
        self.assertEqual(not_img["error_code"], "UNSUPPORTED_FILE")
        self.assertIn('PNG', not_img['next_action'])
        bad_detail = tools.execute("view_image", {"path": "note.txt", "detail": "ultra"})
        self.assertEqual(bad_detail["error_code"], "INVALID_ARGUMENT")

    def test_image_limits_report_actionable_bounds(self):
        tools = self._tools(Config(provider='openai', model='gpt-5.4'))
        target = self.root / 'large.jpg'
        target.write_bytes(make_minimal_jpeg(4000, 3000))
        for oversized in ('pixels', 'bytes'):
            if oversized == 'bytes':
                with target.open('wb') as handle:
                    handle.truncate(MAX_VIEW_BYTES + 1)
            result = tools.execute('view_image', {'path': target.name})
            self.assertEqual(result['error_code'], 'MEDIA_TOO_LARGE')
            self.assertEqual(result['max_bytes'], MAX_VIEW_BYTES)
            self.assertEqual(result['max_pixels'], MAX_DECODED_PIXELS)
            self.assertIn('smaller image', result['next_action'])

    def test_presentation_renders_image_heading_and_details(self):
        record = ToolRecord(
            name="view_image",
            args={"path": "ui/hud.png", "detail": "high"},
            result={"ok": True, "path": "ui/hud.png", "mime": "image/png", "width": 1280, "height": 720,
                    "detail": "high", "bytes": 12345, "estimated_tokens": 920},
        )
        text = "".join(part for _, part in tool_fragments(record, detailed=True, width=100))
        self.assertIn("Image", text)
        self.assertIn("1280×720", text)
        self.assertIn("png", text)
        self.assertIn("920", text)
        self.assertNotIn("tool_image", json.dumps(record.result))
