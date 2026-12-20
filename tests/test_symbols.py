"""Tests for multi-language list_symbols (Python, C/C++, headers, and GLSL)."""
import tempfile
from pathlib import Path

from miniagent.presentation import ToolRecord, tool_fragments
from miniagent.processes import ProcessManager
from miniagent.security import Redactor
from miniagent.tools import ToolRegistry
from tests.storage_case import StorageCase


class SymbolListingTests(StorageCase):
    def setUp(self):
        super().setUp()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        redact = Redactor()
        approve = lambda *_: True  # noqa: E731
        self.tools = ToolRegistry(self.root, ProcessManager(self.root, approve, redact), approve, redact)

    def test_c_and_header_symbols_macros_aggregates_typedefs_and_functions(self):
        source = (
            "/* comment with fake() { } */\n"
            "#define MAX_UNITS 256\n"
            "#define CLAMP(x, lo, hi) \\\n"
            "    ((x) < (lo) ? (lo) : ((x) > (hi) ? (hi) : (x)))\n"
            "\n"
            "typedef unsigned int u32;\n"
            "typedef void (*TickFn)(float dt);\n"
            "\n"
            "typedef struct UnitState {\n"
            "    u32 id;\n"
            "    float hp;\n"
            "} Unit;\n"
            "\n"
            "enum TeamId {\n"
            "    TEAM_RED = 0,\n"
            "    TEAM_BLUE = 1,\n"
            "};\n"
            "\n"
            "union Payload {\n"
            "    int i;\n"
            "    float f;\n"
            "};\n"
            "\n"
            "extern \"C\" {\n"
            "static inline float\n"
            "compute_damage(const Unit *u, float raw) {\n"
            "    const char *msg = \"not_a_func() { }\";\n"
            "    if (raw < 0.0f) {\n"
            "        return 0.0f;\n"
            "    }\n"
            "    return u->hp - raw;\n"
            "}\n"
            "}\n"
        )
        (self.root / "sim.c").write_text(source, encoding="utf-8")
        result = self.tools.execute("list_symbols", {"path": "sim.c"})
        self.assertTrue(result["ok"], result)
        self.assertFalse(result["truncated"])
        by_name = {name: (kind, start, end) for name, kind, start, end in result["symbols"]}
        self.assertEqual(by_name["MAX_UNITS"], ("macro", 2, 2))
        self.assertEqual(by_name["CLAMP"], ("macro", 3, 4))
        self.assertEqual(by_name["u32"], ("typedef", 6, 6))
        self.assertEqual(by_name["TickFn"], ("typedef", 7, 7))
        self.assertEqual(by_name["Unit"], ("struct", 9, 12))
        self.assertEqual(by_name["TeamId"], ("enum", 14, 17))
        self.assertEqual(by_name["Payload"], ("union", 19, 22))
        self.assertEqual(by_name["compute_damage"], ("function", 25, 32))
        self.assertNotIn("fake", by_name)
        self.assertNotIn("not_a_func", by_name)
        self.assertNotIn("if", by_name)

        # Pagination works identically to Python symbol listing.
        page1 = self.tools.execute("list_symbols", {"path": "sim.c", "limit": 3})
        self.assertTrue(page1["truncated"])
        self.assertEqual(len(page1["symbols"]), 3)
        page2 = self.tools.execute("list_symbols", {"path": "sim.c", "offset": page1["next_offset"], "limit": 20})
        self.assertFalse(page2["truncated"])
        self.assertEqual(len(page1["symbols"]) + len(page2["symbols"]), len(result["symbols"]))

    def test_inc_and_glsl_symbols_and_presentation(self):
        (self.root / "lighting.glsl").write_text(
            "#version 450\n"
            "#define PI 3.14159\n"
            "layout(std140, binding = 0) uniform FrameData {\n"
            "    mat4 view_proj;\n"
            "} frame;\n"
            "vec3 shade_pbr(vec3 n, vec3 l) {\n"
            "    return max(dot(n, l), 0.0) * vec3(1.0);\n"
            "}\n"
            "void main() {\n"
            "    gl_FragColor = vec4(shade_pbr(vec3(0.0), vec3(1.0)), 1.0);\n"
            "}\n",
            encoding="utf-8",
        )
        (self.root / "table.inc").write_text("struct Entry {\n    int key;\n};\n", encoding="utf-8")

        glsl = self.tools.execute("list_symbols", {"path": "lighting.glsl"})
        self.assertTrue(glsl["ok"], glsl)
        names = {(name, kind) for name, kind, _, _ in glsl["symbols"]}
        self.assertIn(("PI", "macro"), names)
        self.assertIn(("FrameData", "struct"), names)
        self.assertIn(("shade_pbr", "function"), names)
        self.assertIn(("main", "function"), names)

        inc = self.tools.execute("list_symbols", {"path": "table.inc"})
        self.assertTrue(inc["ok"], inc)
        self.assertEqual(inc["symbols"], [["Entry", "struct", 1, 3]])

        # Unsupported extension still returns a clear error.
        (self.root / "readme.txt").write_text("plain text", encoding="utf-8")
        unsupported = self.tools.execute("list_symbols", {"path": "readme.txt"})
        self.assertFalse(unsupported["ok"])

        record = ToolRecord("list_symbols", {"path": "lighting.glsl"}, glsl)
        rendered = "".join(text for _, text in tool_fragments(record, detailed=True, width=100))
        self.assertIn("结构体", rendered)
        self.assertIn("函数", rendered)
        self.assertIn("宏", rendered)
