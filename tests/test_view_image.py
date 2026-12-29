"""Tests for the model-invoked view_image tool, protocol mapping, and cache reuse."""
import json
import struct
import tempfile
import zlib
from pathlib import Path
from unittest.mock import Mock, patch

from miniagent import chat, images, media_window, responses
from miniagent.config import Config
from miniagent.core import Agent
from miniagent.presentation import ToolRecord, tool_fragments
from miniagent.processes import ProcessManager
from miniagent.security import Redactor
from miniagent.sessions import Session
from miniagent.tools import ToolRegistry
from miniagent.tools.dispatch import observation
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

        # Re-inspecting the same snapshot at a new detail supersedes the old view.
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
        self.assertEqual(json.loads(old['content'])['media_status'], 'previously_attached')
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

    def _views(self, *indices):
        calls = []
        for i in indices:
            path = f'{i}.png'
            (self.root / path).write_bytes(make_png(64 + i, 48))
            calls.append(call(f'i{i}', json.dumps({'path': path}), 'view_image'))
        return calls

    def test_comparison_slides_over_three_image_batches_then_stops(self):
        cfg = Config(provider='openai', model='gpt-5.4')
        client = Mock(config=cfg)
        batches = [self._views(i, i + 1, i + 2) for i in range(0, 12, 3)]
        client.complete.side_effect = [*(completion(None, batch) for batch in batches),
                                       completion(None, [call('list', '{}', 'list_directory')]), completion()]
        self.assertTrue(Agent(client, self.session, self._tools(cfg), [], self.ui).run('compare'))
        requests = [c.args[0] for c in client.complete.call_args_list]
        visible = [[m['tool_call_id'] for m in request if 'tool_image_url' in m] for request in requests]
        ids = [f'i{i}' for i in range(12)]
        self.assertEqual(visible, [[], ids[:3], ids[:6], ids[:9], ids[3:], []])
        payload = responses.payload(cfg, requests[3], [], False)
        outputs = [o['output'] for o in payload['input'] if o['type'] == 'function_call_output']
        self.assertEqual([o[1]['type'] for o in outputs], ['input_image'] * 9)
        replies = [m for m in self.session.messages if m['role'] == 'assistant']
        for reply, expected in zip(replies, visible):
            self.assertCountEqual(reply.get('image_receipt', ()), expected)
        self.assertNotIn('base64', str(self.session.messages))
        self.assertNotIn('media_status', str(self.session.messages))

    def _append_batch(self, tools, calls, receipt=None):
        reply = completion(None, calls)['choices'][0]['message']
        if receipt:
            receipt.record_media(reply)
        self.session.messages.append(reply)
        for c in calls:
            fn = c['function']
            result = tools.execute(fn['name'], json.loads(fn['arguments']))
            self.session.messages.append(observation(c['id'], result, 0, 0, False))

    def test_comparison_preserves_new_images_and_never_revives_skipped_ones(self):
        cfg = Config(provider='openai', model='gpt-5.4')
        tools = self._tools(cfg)
        self._append_batch(tools, self._views(1, 2, 3))
        with patch.object(media_window, 'MAX_TOOL_IMAGES', 2):
            first = images.window(self.session, config=cfg)
            self.assertEqual(first.omitted['i1'], 'image_limit')
            self._append_batch(tools, self._views(4), first)
            second = images.window(self.session, config=cfg)
            self.assertEqual(list(second.selected), ['i4', 'i3'])
        self._append_batch(tools, self._views(5), second)
        third = images.window(self.session, config=cfg)
        self.assertEqual(list(third.selected), ['i5', 'i4', 'i3'])
        self.assertEqual(third.omitted, {'i1': 'history_only', 'i2': 'previously_sent'})
        self.assertEqual(third.budget()[0], 3 * 256)

    def test_comparison_requires_fresh_image_and_uninterrupted_same_destination(self):
        cfg = Config(provider='openai', model='gpt-5.4')
        tools = self._tools(cfg)
        raw = self.session.messages
        self._append_batch(tools, self._views(1))
        self._append_batch(tools, self._views(2), images.window(self.session, config=cfg))
        window = images.window(self.session, config=cfg)
        self.assertEqual(list(window.selected), ['i2', 'i1'])
        self.assertEqual(images.window(self.session, config=cfg, include_pending=False).selected, {})
        self.assertEqual(images.window(self.session, config=cfg, messages=raw[2:]).selected.keys(), {'i2'})
        other = Config(provider='openai', model='gpt-5.4', base_url='https://other.invalid/v1')
        self.assertEqual(images.window(self.session, config=other).selected, {})
        raw.append({'role': 'user', 'content': 'follow-up'})
        self.assertEqual(list(images.window(self.session, config=cfg).selected), ['i2'])
        raw.pop()
        images._path(self.session, raw[-1]['tool_image']['hash']).unlink()
        self.assertNotIn('tool_image_url', str(window.attach(raw, self.session, cfg)))
        self.assertEqual(window.omitted, {'i2': 'snapshot_unavailable', 'i1': 'previously_sent'})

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
