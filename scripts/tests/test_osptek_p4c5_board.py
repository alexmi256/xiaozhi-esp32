import contextlib
import importlib.util
import io
import json
import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("build", ROOT / "scripts/build.py")
build = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(build)

BOARD_REL_PATH = "osptek/esp32-p4c5-ai-assistant"
BOARD_DIR = ROOT / "main/boards" / BOARD_REL_PATH
BOARD_CONFIG_SYMBOL = "CONFIG_BOARD_TYPE_OSPTEK_ESP32_P4C5_AI_ASSISTANT"
KCONFIG_BOARD_SYMBOL = "BOARD_TYPE_OSPTEK_ESP32_P4C5_AI_ASSISTANT"
ONBOARD_VARIANT = "osptek-p4c5-onboard-audio"
RESPEAKER_VARIANT = "osptek-p4c5-respeaker-audio"


def _strip_c_comments(source: str) -> str:
    """Strip C/C++ comments while preserving newlines and string literals."""
    out: list[str] = []
    i = 0
    n = len(source)
    in_line_comment = False
    in_block_comment = False
    in_string = False
    in_char = False

    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""

        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
                out.append(ch)
            i += 1
            continue

        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
            else:
                if ch == "\n":
                    out.append("\n")
                i += 1
            continue

        if in_string:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(nxt)
                i += 2
                continue
            if ch == '"':
                in_string = False
            i += 1
            continue

        if in_char:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(nxt)
                i += 2
                continue
            if ch == "'":
                in_char = False
            i += 1
            continue

        if ch == "/" and nxt == "/":
            in_line_comment = True
            i += 2
            continue
        if ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
            continue
        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue
        if ch == "'":
            in_char = True
            out.append(ch)
            i += 1
            continue

        out.append(ch)
        i += 1

    return "".join(out)


def _join_line_continuations(source: str) -> list[str]:
    """Join C preprocessor backslash-newline continuations into logical lines."""
    raw_lines = source.splitlines()
    logical_lines: list[str] = []
    current = ""
    for line in raw_lines:
        if current:
            current += line
        else:
            current = line
        if current.endswith("\\"):
            current = current[:-1] + " "
        else:
            logical_lines.append(current)
            current = ""
    if current:
        logical_lines.append(current)
    return logical_lines


class _CppExprParser:
    """Minimal recursive-descent evaluator for C preprocessor #if expressions."""

    _TOKEN_RE = re.compile(
        r"\s*(defined\b|&&|\|\||==|!=|<=|>=|<<|>>|[(),!~+\-*/%<>]|[A-Za-z_][A-Za-z0-9_]*|0[xX][0-9A-Fa-f]+|\d+)"
    )

    def __init__(self, expr: str, macros: dict[str, int]) -> None:
        self.macros = macros
        self.tokens: list[str] = []
        pos = 0
        while pos < len(expr):
            if expr[pos].isspace():
                pos += 1
                continue
            match = self._TOKEN_RE.match(expr, pos)
            if not match:
                raise ValueError(f"Unsupported preprocessor token in {expr!r} at {pos}")
            self.tokens.append(match.group(1))
            pos = match.end()
        self.index = 0

    def _peek(self) -> str | None:
        return self.tokens[self.index] if self.index < len(self.tokens) else None

    def _consume(self, expected: str | None = None) -> str:
        tok = self._peek()
        if tok is None:
            raise ValueError("Unexpected end of preprocessor expression")
        if expected is not None and tok != expected:
            raise ValueError(f"Expected {expected!r}, got {tok!r}")
        self.index += 1
        return tok

    def evaluate(self) -> int:
        value = self._parse_or()
        if self._peek() is not None:
            raise ValueError(f"Unexpected trailing token {self._peek()!r}")
        return value

    def _parse_or(self) -> int:
        left = self._parse_and()
        while self._peek() == "||":
            self._consume("||")
            right = self._parse_and()
            left = int(bool(left) or bool(right))
        return left

    def _parse_and(self) -> int:
        left = self._parse_eq()
        while self._peek() == "&&":
            self._consume("&&")
            right = self._parse_eq()
            left = int(bool(left) and bool(right))
        return left

    def _parse_eq(self) -> int:
        left = self._parse_rel()
        while self._peek() in ("==", "!="):
            op = self._consume()
            right = self._parse_rel()
            left = int(left == right) if op == "==" else int(left != right)
        return left

    def _parse_rel(self) -> int:
        left = self._parse_unary()
        while self._peek() in ("<", "<=", ">", ">="):
            op = self._consume()
            right = self._parse_unary()
            if op == "<":
                left = int(left < right)
            elif op == "<=":
                left = int(left <= right)
            elif op == ">":
                left = int(left > right)
            else:
                left = int(left >= right)
        return left

    def _parse_unary(self) -> int:
        tok = self._peek()
        if tok == "!":
            self._consume("!")
            return int(not self._parse_unary())
        if tok == "-":
            self._consume("-")
            return -self._parse_unary()
        if tok == "+":
            self._consume("+")
            return +self._parse_unary()
        if tok == "~":
            self._consume("~")
            return ~self._parse_unary()
        if tok == "defined":
            self._consume("defined")
            if self._peek() == "(":
                self._consume("(")
                ident = self._consume()
                self._consume(")")
            else:
                ident = self._consume()
            return 1 if ident in self.macros else 0
        return self._parse_primary()

    def _parse_primary(self) -> int:
        tok = self._peek()
        if tok == "(":
            self._consume("(")
            val = self._parse_or()
            self._consume(")")
            return val
        tok = self._consume()
        if tok == "ESP_IDF_VERSION_VAL" and self._peek() == "(":
            self._consume("(")
            major = self._parse_or()
            self._consume(",")
            minor = self._parse_or()
            self._consume(",")
            patch = self._parse_or()
            self._consume(")")
            return (major << 16) | (minor << 8) | patch
        if re.fullmatch(r"0[xX][0-9A-Fa-f]+|\d+", tok):
            return int(tok, 0)
        return int(self.macros.get(tok, 0))


def _eval_cpp_source(
    source: str,
    macros: dict[str, int],
) -> tuple[list[str], list[str]]:
    """Return (active_lines, active_errors) for a C/C++ source with given macros."""
    cleaned = _strip_c_comments(source)
    lines = _join_line_continuations(cleaned)
    local_macros = dict(macros)
    # Stack entries: [parent_active, branch_active, any_branch_taken, in_else]
    stack: list[list[bool]] = []
    active_lines: list[str] = []
    active_errors: list[str] = []

    def is_active() -> bool:
        return all(frame[1] for frame in stack)

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("#"):
            directive_body = stripped[1:].strip()
            keyword, _, rest = directive_body.partition(" ")
            rest = rest.strip()
            parent_active = is_active()

            if keyword == "ifdef":
                ident = rest.split()[0]
                cond = ident in local_macros
                stack.append([parent_active, parent_active and cond, cond, False])
            elif keyword == "ifndef":
                ident = rest.split()[0]
                cond = ident not in local_macros
                stack.append([parent_active, parent_active and cond, cond, False])
            elif keyword == "if":
                cond = bool(_CppExprParser(rest, local_macros).evaluate()) if parent_active else False
                stack.append([parent_active, parent_active and cond, cond, False])
            elif keyword == "elif":
                if not stack or stack[-1][3]:
                    raise AssertionError(f"Invalid #elif placement in source: {line!r}")
                frame = stack[-1]
                if frame[0] and not frame[2]:
                    cond = bool(_CppExprParser(rest, local_macros).evaluate())
                    frame[1] = cond
                    frame[2] = cond
                else:
                    frame[1] = False
            elif keyword == "else":
                if not stack or stack[-1][3]:
                    raise AssertionError(f"Invalid #else placement in source: {line!r}")
                frame = stack[-1]
                frame[3] = True
                frame[1] = frame[0] and not frame[2]
                frame[2] = True
            elif keyword == "endif":
                if not stack:
                    raise AssertionError(f"Unmatched #endif in source: {line!r}")
                stack.pop()
            elif parent_active:
                if keyword == "define":
                    match = re.match(r"([A-Za-z_][A-Za-z0-9_]*)(?:\s+(.*))?$", rest)
                    if match and "(" not in rest.split()[0]:
                        name = match.group(1)
                        val_str = (match.group(2) or "").strip()
                        if re.fullmatch(r"0[xX][0-9A-Fa-f]+|\d+", val_str):
                            local_macros[name] = int(val_str, 0)
                        else:
                            local_macros.setdefault(name, 1)
                elif keyword == "undef":
                    ident = rest.split()[0]
                    local_macros.pop(ident, None)
                elif keyword == "error":
                    active_errors.append(rest)
                active_lines.append(line)
        else:
            if is_active():
                active_lines.append(line)

    if stack:
        raise AssertionError("Unclosed preprocessor conditional in source")
    return active_lines, active_errors


def _extract_c_defines(active_lines: list[str]) -> dict[str, str]:
    defines: dict[str, str] = {}
    for line in active_lines:
        match = re.match(
            r"^\s*#\s*define\s+([A-Za-z_][A-Za-z0-9_]*)(?:\s+(.*?))?\s*$",
            line,
        )
        if match:
            defines[match.group(1)] = (match.group(2) or "").strip()
    return defines


class OsptekP4c5BoardDiscoveryTests(unittest.TestCase):
    def test_board_files_exist(self):
        for filename in (
            "config.h",
            "config.json",
            "esp_lcd_jd9366.c",
            "esp_lcd_jd9366.h",
            "esp_lcd_touch_jd9366.c",
            "esp_lcd_touch_jd9366.h",
            "lcd_init_cmds.h",
            "osptek_esp32_p4c5_board.cc",
            "README.md",
        ):
            with self.subTest(filename=filename):
                self.assertTrue(
                    (BOARD_DIR / filename).is_file(),
                    f"Missing required board file: {BOARD_DIR / filename}",
                )

    def test_collect_variants_discovers_both_variants_for_esp32p4(self):
        for idf_version in ((6, 0, 2), (6, 1, 1)):
            with self.subTest(idf_version=idf_version):
                variants = build._collect_variants(idf_version=idf_version)
                osptek_variants = [
                    v for v in variants if v["board"] == BOARD_REL_PATH
                ]
                self.assertEqual(
                    len(osptek_variants),
                    2,
                    f"Expected 2 variants for {BOARD_REL_PATH}, got {osptek_variants}",
                )

                by_name = {v["name"]: v for v in osptek_variants}
                self.assertEqual(
                    set(by_name),
                    {ONBOARD_VARIANT, RESPEAKER_VARIANT},
                )

                for variant_name, variant in by_name.items():
                    self.assertEqual(variant["target"], "esp32p4")
                    self.assertEqual(variant["type"], "osptek-p4c5-ai-assistant")
                    self.assertEqual(variant["full_name"], variant_name)
                    self.assertEqual(variant["config"], BOARD_CONFIG_SYMBOL)
                    self.assertEqual(
                        variant["display_name"],
                        "OSPTEK ESP32-P4C5 AI Assistant",
                    )
                    self.assertTrue(variant["wake_word_supported"])
                    self.assertIsInstance(variant["build_options"], list)
                    options_by_key = {opt["key"]: opt for opt in variant["build_options"]}
                    self.assertNotIn("display_model", options_by_key)
                    self.assertIn("display_style", options_by_key)
                    self.assertIn("multiline_chat", options_by_key)
                    self.assertEqual(options_by_key["display_style"]["default"], "default")
                    self.assertEqual(
                        [c["value"] for c in options_by_key["display_style"]["choices"]],
                        ["default", "wechat"],
                    )
                    self.assertNotIn("wifi_provisioning", options_by_key)
                    self.assertIn("camera_hmirror", options_by_key)
                    self.assertEqual(options_by_key["camera_hmirror"]["type"], "boolean")
                    self.assertIs(options_by_key["camera_hmirror"]["default"], False)
                    self.assertIn("camera_vflip", options_by_key)
                    self.assertEqual(options_by_key["camera_vflip"]["type"], "boolean")
                    self.assertIs(options_by_key["camera_vflip"]["default"], False)

    def test_collect_variants_respects_idf_version_lower_bound(self):
        idf5_variants = build._collect_variants(idf_version=(5, 5, 4))
        self.assertEqual(
            [v for v in idf5_variants if v["board"] == BOARD_REL_PATH],
            [],
        )
        for idf_version in ((6, 0, 0), (6, 1, 1)):
            with self.subTest(idf_version=idf_version):
                variants = build._collect_variants(idf_version=idf_version)
                self.assertEqual(
                    {
                        v["name"]
                        for v in variants
                        if v["board"] == BOARD_REL_PATH
                    },
                    {ONBOARD_VARIANT, RESPEAKER_VARIANT},
                )

    def test_list_boards_cli_reports_osptek_and_variants(self):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            build.main(["--list-boards", "--json"])
        variants = json.loads(stdout.getvalue())
        osptek_variants = [v for v in variants if v["board"] == BOARD_REL_PATH]
        self.assertEqual(
            {v["name"] for v in osptek_variants},
            {ONBOARD_VARIANT, RESPEAKER_VARIANT},
        )
        self.assertEqual(
            {v["full_name"] for v in osptek_variants},
            {ONBOARD_VARIANT, RESPEAKER_VARIANT},
        )
        for variant in osptek_variants:
            with self.subTest(variant=variant["name"]):
                options_by_key = {
                    opt["key"]: opt for opt in variant.get("build_options", [])
                }
                self.assertIn("display_style", options_by_key)
                self.assertEqual(
                    [c["value"] for c in options_by_key["display_style"]["choices"]],
                    ["default", "wechat"],
                )
                self.assertIn("camera_hmirror", options_by_key)
                self.assertEqual(options_by_key["camera_hmirror"]["type"], "boolean")
                self.assertIs(options_by_key["camera_hmirror"]["default"], False)
                self.assertIn("camera_vflip", options_by_key)
                self.assertEqual(options_by_key["camera_vflip"]["type"], "boolean")
                self.assertIs(options_by_key["camera_vflip"]["default"], False)

    def test_change_selection_targets_osptek_board(self):
        variants = build._collect_variants(idf_version=(6, 1, 1))
        selected = build._select_variants_for_changes(
            variants,
            [f"main/boards/{BOARD_REL_PATH}/config.h"],
        )
        self.assertEqual(
            {v["full_name"] for v in selected},
            {ONBOARD_VARIANT, RESPEAKER_VARIANT},
        )


class OsptekP4c5ConfigJsonTests(unittest.TestCase):
    def setUp(self):
        self.cfg_path = BOARD_DIR / "config.json"
        self.cfg = json.loads(self.cfg_path.read_text(encoding="utf-8"))

    def test_top_level_metadata(self):
        self.assertEqual(self.cfg.get("manufacturer"), "osptek")
        self.assertEqual(self.cfg.get("type"), "osptek-p4c5-ai-assistant")
        self.assertEqual(self.cfg.get("target"), "esp32p4")
        self.assertNotIn("board_name", self.cfg)
        self.assertNotIn("release_name", self.cfg)

    def test_variants_enforce_issue14_kconfig_and_sdio_contracts(self):
        builds = self.cfg.get("builds", [])
        self.assertEqual(len(builds), 2)
        by_name = {entry["name"]: entry for entry in builds}
        self.assertEqual(set(by_name), {ONBOARD_VARIANT, RESPEAKER_VARIANT})

        required_common = {
            "CONFIG_BOARD_TYPE_OSPTEK_ESP32_P4C5_AI_ASSISTANT": "y",
            "CONFIG_ESP32P4_REV_MIN_300": "y",
            "CONFIG_SPIRAM_MALLOC_ALWAYSINTERNAL": "0",
            "CONFIG_ESP_HOSTED_MEMPOOL_PREFER_SPIRAM": "y",
            "CONFIG_SLAVE_IDF_TARGET_ESP32C5": "y",
            "CONFIG_ESP_HOSTED_P4_DEV_BOARD_NONE": "y",
            "CONFIG_ESP_HOSTED_SDIO_HOST_INTERFACE": "y",
            "CONFIG_ESP_HOSTED_SDIO_4_BIT_BUS": "y",
            "CONFIG_ESP_HOSTED_SDIO_RESET_ACTIVE_HIGH": "y",
            "CONFIG_ESP_HOSTED_SDIO_SLOT_1": "y",
            "CONFIG_ESP_HOSTED_PRIV_SDIO_PIN_CMD_SLOT_1": "19",
            "CONFIG_ESP_HOSTED_PRIV_SDIO_PIN_CLK_SLOT_1": "18",
            "CONFIG_ESP_HOSTED_PRIV_SDIO_PIN_D0_SLOT_1": "14",
            "CONFIG_ESP_HOSTED_PRIV_SDIO_PIN_D1_4BIT_BUS_SLOT_1": "15",
            "CONFIG_ESP_HOSTED_PRIV_SDIO_PIN_D2_4BIT_BUS_SLOT_1": "16",
            "CONFIG_ESP_HOSTED_PRIV_SDIO_PIN_D3_4BIT_BUS_SLOT_1": "17",
            "CONFIG_ESP_HOSTED_SDIO_GPIO_RESET_SLAVE": "54",
            "CONFIG_CAMERA_SC2336": "y",
            "CONFIG_CAMERA_SC2336_AUTO_DETECT_MIPI_INTERFACE_SENSOR": "y",
            "CONFIG_CAMERA_SC2336_MIPI_RAW8_1280X720_30FPS": "y",
            "CONFIG_CAMERA_SC2336_MIPI_DEFAULT_FMT_RAW8_1280X720_30FPS": "y",
        }

        for variant_name, entry in by_name.items():
            with self.subTest(variant=variant_name):
                self.assertNotIn("board_name", entry)
                self.assertNotIn("release_name", entry)
                options = entry.get("sdkconfig_append", [])
                assignments = build._sdkconfig_assignments(options)

                for key, expected in required_common.items():
                    self.assertEqual(
                        assignments.get(key),
                        expected,
                        f"{variant_name}: expected {key}={expected}",
                    )

                self.assertNotIn(
                    "CONFIG_ESP_HOSTED_SDIO_RESET_ACTIVE_LOW",
                    assignments,
                )

                # Must not repeat project/target defaults
                self.assertNotIn("CONFIG_ESPTOOLPY_FLASHSIZE_16MB", assignments)
                self.assertNotIn("CONFIG_PARTITION_TABLE_CUSTOM_FILENAME", assignments)

                # Must not hardcode language, wake-word, wrong camera sensors,
                # endianness swap, or image rotation choices
                for key in assignments:
                    self.assertFalse(
                        key.startswith("CONFIG_LANGUAGE_")
                        or key.startswith("CONFIG_SR_WN_")
                        or key.startswith("CONFIG_CUSTOM_WAKE_WORD")
                        or key.startswith("CONFIG_CAMERA_OV5647")
                        or key.startswith("CONFIG_CAMERA_SC202CS")
                        or key in {
                            "CONFIG_XIAOZHI_ENABLE_CAMERA_ENDIANNESS_SWAP",
                            "CONFIG_XIAOZHI_ENABLE_ROTATE_CAMERA_IMAGE",
                            "CONFIG_USE_ESP_WAKE_WORD",
                            "CONFIG_USE_AFE_WAKE_WORD",
                            "CONFIG_USE_CUSTOM_WAKE_WORD",
                            "CONFIG_WAKE_WORD_DISABLED",
                        },
                        f"{variant_name}: disallowed key {key}",
                    )

        onboard_assignments = build._sdkconfig_assignments(
            by_name[ONBOARD_VARIANT]["sdkconfig_append"]
        )
        self.assertEqual(
            onboard_assignments.get("CONFIG_OSPTEK_P4C5_AUDIO_PROFILE_ONBOARD"),
            "y",
        )
        self.assertNotEqual(
            onboard_assignments.get("CONFIG_OSPTEK_P4C5_AUDIO_PROFILE_RESPEAKER"),
            "y",
        )

        respeaker_assignments = build._sdkconfig_assignments(
            by_name[RESPEAKER_VARIANT]["sdkconfig_append"]
        )
        self.assertEqual(
            respeaker_assignments.get("CONFIG_OSPTEK_P4C5_AUDIO_PROFILE_RESPEAKER"),
            "y",
        )
        self.assertNotEqual(
            respeaker_assignments.get("CONFIG_OSPTEK_P4C5_AUDIO_PROFILE_ONBOARD"),
            "y",
        )

    def test_variants_enable_boya_spi_flash_driver(self):
        by_name = {
            entry["name"]: entry for entry in self.cfg.get("builds", [])
        }
        self.assertEqual(set(by_name), {ONBOARD_VARIANT, RESPEAKER_VARIANT})
        for variant_name in (ONBOARD_VARIANT, RESPEAKER_VARIANT):
            with self.subTest(variant=variant_name):
                assignments = build._sdkconfig_assignments(
                    by_name[variant_name].get("sdkconfig_append", [])
                )
                self.assertEqual(
                    assignments.get("CONFIG_SPI_FLASH_SUPPORT_BOYA_CHIP"),
                    "y",
                    f"{variant_name}: expected CONFIG_SPI_FLASH_SUPPORT_BOYA_CHIP=y",
                )

    def test_esp_hosted_keys_exist_in_managed_component_kconfig(self):
        kconfig_path = ROOT / "managed_components/espressif__esp_hosted/Kconfig"
        if not kconfig_path.is_file():
            self.skipTest(
                f"{kconfig_path} not populated yet (run idf.py reconfigure)"
            )
        defined_symbols = set(
            re.findall(
                r"^\s*config\s+([A-Za-z0-9_]+)\s*$",
                kconfig_path.read_text(encoding="utf-8"),
                re.MULTILINE,
            )
        )
        for entry in self.cfg.get("builds", []):
            assignments = build._sdkconfig_assignments(
                entry.get("sdkconfig_append", [])
            )
            for key in assignments:
                if key.startswith("CONFIG_ESP_HOSTED_"):
                    symbol = key.removeprefix("CONFIG_")
                    self.assertIn(
                        symbol,
                        defined_symbols,
                        f"{entry['name']}: {key} not found in {kconfig_path}",
                    )

    def test_camera_sc2336_keys_exist_in_managed_component_kconfig(self):
        cam_sensor_dir = ROOT / "managed_components/espressif__esp_cam_sensor"
        kconfig_paths = (
            cam_sensor_dir / "Kconfig",
            cam_sensor_dir / "sensors/sc2336/Kconfig.sc2336",
        )
        if not all(path.is_file() for path in kconfig_paths):
            self.skipTest(
                f"{cam_sensor_dir} not populated yet (run idf.py reconfigure)"
            )
        defined_symbols: set[str] = set()
        for path in kconfig_paths:
            defined_symbols.update(
                re.findall(
                    r"^\s*(?:menu)?config\s+([A-Za-z0-9_]+)\s*$",
                    path.read_text(encoding="utf-8"),
                    re.MULTILINE,
                )
            )
        for entry in self.cfg.get("builds", []):
            assignments = build._sdkconfig_assignments(
                entry.get("sdkconfig_append", [])
            )
            for key in assignments:
                if key.startswith("CONFIG_CAMERA_SC2336"):
                    symbol = key.removeprefix("CONFIG_")
                    self.assertIn(
                        symbol,
                        defined_symbols,
                        f"{entry['name']}: {key} not found in {kconfig_paths}",
                    )


class OsptekP4c5RegistrationTests(unittest.TestCase):
    def test_kconfig_and_cmake_register_board_and_audio_profile(self):
        kconfig_text = (ROOT / "main/Kconfig.projbuild").read_text(encoding="utf-8")
        cmake_text = (ROOT / "main/CMakeLists.txt").read_text(encoding="utf-8")

        board_choice = build._kconfig_choice("BOARD_TYPE")
        entries_by_symbol = {
            item["value"]: item["label"] for item in board_choice["entries"]
        }
        self.assertEqual(
            entries_by_symbol.get(KCONFIG_BOARD_SYMBOL),
            "OSPTEK ESP32-P4C5 AI Assistant",
        )
        self.assertTrue(
            build._symbol_supports_target(BOARD_CONFIG_SYMBOL, "esp32p4")
        )
        self.assertFalse(
            build._symbol_supports_target(BOARD_CONFIG_SYMBOL, "esp32s3")
        )

        # Verify natural sort position between AI_VOX3 and OTTO_ROBOT
        symbols = [item["value"] for item in board_choice["entries"]]
        self.assertLess(
            symbols.index("BOARD_TYPE_AI_VOX3"),
            symbols.index(KCONFIG_BOARD_SYMBOL),
        )
        self.assertLess(
            symbols.index(KCONFIG_BOARD_SYMBOL),
            symbols.index("BOARD_TYPE_OTTO_ROBOT"),
        )

        # Verify OSPTEK_P4C5_AUDIO_PROFILE choice outside BOARD_TYPE
        self.assertNotIn("OSPTEK_P4C5_AUDIO_PROFILE", board_choice["block"])
        profile_choice = build._kconfig_choice("OSPTEK_P4C5_AUDIO_PROFILE")
        self.assertEqual(
            profile_choice["default"],
            "OSPTEK_P4C5_AUDIO_PROFILE_ONBOARD",
        )
        self.assertEqual(
            {entry["value"] for entry in profile_choice["entries"]},
            {
                "OSPTEK_P4C5_AUDIO_PROFILE_ONBOARD",
                "OSPTEK_P4C5_AUDIO_PROFILE_RESPEAKER",
            },
        )
        self.assertIn(BOARD_CONFIG_SYMBOL, profile_choice["board_configs"])
        self.assertRegex(
            profile_choice["block"],
            rf"(?m)^\s*depends on\s+.*\b{KCONFIG_BOARD_SYMBOL}\b",
        )

        # Verify CMakeLists.txt maps BOARD_TYPE to osptek/esp32-p4c5-ai-assistant
        # and configures 800x1280 30_4 fonts + noto-color-emoji_64
        self.assertTrue(build._board_type_exists(BOARD_REL_PATH))
        self.assertEqual(
            build._find_board_config_candidates(BOARD_REL_PATH),
            [BOARD_CONFIG_SYMBOL],
        )
        cmake_block_match = re.search(
            rf"(?:if|elseif)\({BOARD_CONFIG_SYMBOL}\)\s*(.*?)\s*(?:elseif\(|endif\()",
            cmake_text,
            re.DOTALL,
        )
        self.assertIsNotNone(cmake_block_match)
        assert cmake_block_match is not None
        cmake_block = cmake_block_match.group(1)
        self.assertIn(f'set(BOARD_DIR "{BOARD_REL_PATH}")', cmake_block)
        self.assertIn("set(BUILTIN_TEXT_FONT font_noto_sans_basic_30_4)", cmake_block)
        self.assertIn("set(BUILTIN_ICON_FONT font_material_symbols_30_4)", cmake_block)
        self.assertIn("set(DEFAULT_EMOJI_COLLECTION noto-color-emoji_64)", cmake_block)


class OsptekP4c5SourceIsolationTests(unittest.TestCase):
    IDF6_MACROS = {
        "ESP_IDF_VERSION": (6 << 16) | (1 << 8),
        "DISPLAY_ROTATION_DEGREES": 90,
    }

    def setUp(self):
        self.config_h = (BOARD_DIR / "config.h").read_text(encoding="utf-8")
        self.board_cc = (
            BOARD_DIR / "osptek_esp32_p4c5_board.cc"
        ).read_text(encoding="utf-8")
        self.jd9366_c = (BOARD_DIR / "esp_lcd_jd9366.c").read_text(encoding="utf-8")
        self.touch_jd9366_h = (
            BOARD_DIR / "esp_lcd_touch_jd9366.h"
        ).read_text(encoding="utf-8")
        self.lcd_init_cmds_h = (
            BOARD_DIR / "lcd_init_cmds.h"
        ).read_text(encoding="utf-8")

    def _assert_common_config_h_display_touch(self, defines: dict[str, str], active_text: str) -> None:
        expected_common = {
            "BOOT_BUTTON_GPIO": "GPIO_NUM_35",
            "AUDIO_CODEC_I2C_PORT": "I2C_NUM_1",
            "AUDIO_CODEC_I2C_SDA_PIN": "GPIO_NUM_7",
            "AUDIO_CODEC_I2C_SCL_PIN": "GPIO_NUM_8",
            "DISPLAY_WIDTH": "800",
            "DISPLAY_HEIGHT": "1280",
            "DISPLAY_OFFSET_X": "0",
            "DISPLAY_OFFSET_Y": "0",
            "DISPLAY_MIRROR_X": "false",
            "DISPLAY_MIRROR_Y": "false",
            "DISPLAY_SWAP_XY": "false",
            "DISPLAY_ROTATION_DEGREES": "90",
            "LCD_MIPI_DSI_LANE_NUM": "2",
            "LCD_MIPI_DSI_LANE_BITRATE_MBPS": "1500",
            "LCD_DPI_CLOCK_FREQ_MHZ": "76",
            "LCD_HSYNC_PULSE_WIDTH": "8",
            "LCD_HSYNC_BACK_PORCH": "28",
            "LCD_HSYNC_FRONT_PORCH": "40",
            "LCD_VSYNC_PULSE_WIDTH": "8",
            "LCD_VSYNC_BACK_PORCH": "20",
            "LCD_VSYNC_FRONT_PORCH": "140",
            "MIPI_DSI_PHY_PWR_LDO_CHAN": "3",
            "MIPI_DSI_PHY_PWR_LDO_VOLTAGE_MV": "2500",
            "DISPLAY_RESET_PIN": "GPIO_NUM_NC",
            "DISPLAY_BACKLIGHT_PIN": "GPIO_NUM_20",
            "DISPLAY_BACKLIGHT_OUTPUT_INVERT": "false",
            "DISPLAY_BACKLIGHT_PWM_FREQ_HZ": "25000",
            "DISPLAY_IDLE_DIM_SECONDS": "60",
            "DISPLAY_IDLE_OFF_SECONDS": "300",
            "DISPLAY_IDLE_DIM_BRIGHTNESS": "10",
            "TOUCH_I2C_ADDR": "ESP_LCD_TOUCH_IO_I2C_JD9366_ADDRESS",
            "TOUCH_I2C_CLK_HZ": "400000",
            "TOUCH_RST_PIN": "GPIO_NUM_NC",
            "TOUCH_INT_PIN": "GPIO_NUM_NC",
            "CAMERA_SCCB_CLK_HZ": "100000",
            "CAMERA_RESET_PIN": "GPIO_NUM_26",
            "CAMERA_PWDN_PIN": "GPIO_NUM_NC",
        }
        for macro, value in expected_common.items():
            self.assertEqual(
                defines.get(macro),
                value,
                f"config.h expected #define {macro} {value}",
            )

        # Must not bleed unused Stage 2 Adapter J3 / GPIO23 or Stage 3 XVF3800 pins
        for forbidden in (
            "GPIO_NUM_4",
            "GPIO_NUM_5",
            "GPIO_NUM_6",
            "GPIO_NUM_21",
            "GPIO_NUM_23",
            "GPIO_NUM_27",
            "GPIO_NUM_28",
            "GPIO_NUM_29",
            "GPIO_NUM_30",
        ):
            self.assertNotRegex(
                active_text,
                rf"\b{re.escape(forbidden)}\b",
                f"Stage 2.1 config.h leaked forbidden pin {forbidden}",
            )

    def test_config_h_onboard_profile_defines_es8311_ns4150_i2s0_and_display_touch(self):
        active_lines, errors = _eval_cpp_source(
            self.config_h,
            {"CONFIG_OSPTEK_P4C5_AUDIO_PROFILE_ONBOARD": 1},
        )
        self.assertEqual(errors, [])
        defines = _extract_c_defines(active_lines)
        active_text = "\n".join(active_lines)

        self._assert_common_config_h_display_touch(defines, active_text)

        expected = {
            "AUDIO_INPUT_SAMPLE_RATE": "24000",
            "AUDIO_OUTPUT_SAMPLE_RATE": "24000",
            "AUDIO_I2S_GPIO_MCLK": "GPIO_NUM_13",
            "AUDIO_I2S_GPIO_BCLK": "GPIO_NUM_12",
            "AUDIO_I2S_GPIO_WS": "GPIO_NUM_10",
            "AUDIO_I2S_GPIO_DOUT": "GPIO_NUM_9",
            "AUDIO_I2S_GPIO_DIN": "GPIO_NUM_11",
            "AUDIO_CODEC_PA_PIN": "GPIO_NUM_53",
            "AUDIO_CODEC_ES8311_ADDR": "ES8311_CODEC_DEFAULT_ADDR",
        }
        for macro, value in expected.items():
            self.assertEqual(
                defines.get(macro),
                value,
                f"ONBOARD config.h expected #define {macro} {value}",
            )

    def test_config_h_respeaker_profile_excludes_es8311_pa_and_i2s0(self):
        active_lines, errors = _eval_cpp_source(
            self.config_h,
            {"CONFIG_OSPTEK_P4C5_AUDIO_PROFILE_RESPEAKER": 1},
        )
        self.assertEqual(errors, [])
        defines = _extract_c_defines(active_lines)
        active_text = "\n".join(active_lines)

        self._assert_common_config_h_display_touch(defines, active_text)
        self.assertEqual(defines.get("AUDIO_INPUT_SAMPLE_RATE"), "16000")
        self.assertEqual(defines.get("AUDIO_OUTPUT_SAMPLE_RATE"), "16000")

        forbidden_macros = (
            "AUDIO_CODEC_ES8311_ADDR",
            "ES8311_CODEC_DEFAULT_ADDR",
            "AUDIO_CODEC_PA_PIN",
            "AUDIO_I2S_GPIO_MCLK",
            "AUDIO_I2S_GPIO_BCLK",
            "AUDIO_I2S_GPIO_WS",
            "AUDIO_I2S_GPIO_DOUT",
            "AUDIO_I2S_GPIO_DIN",
            "GPIO_NUM_53",
            "GPIO_NUM_9",
            "GPIO_NUM_10",
            "GPIO_NUM_11",
            "GPIO_NUM_12",
            "GPIO_NUM_13",
        )
        for token in forbidden_macros:
            self.assertNotIn(token, defines)
            self.assertNotRegex(
                active_text,
                rf"\b{re.escape(token)}\b",
                f"RESPEAKER config.h leaked {token}",
            )

    def test_config_h_without_audio_profile_emits_preprocessor_error(self):
        _, errors = _eval_cpp_source(self.config_h, {})
        self.assertTrue(
            errors,
            "config.h must emit #error when no OSPTEK P4C5 audio profile is selected",
        )

    def test_board_cc_onboard_profile_uses_es8311_and_stage13_display_touch(self):
        active_lines, errors = _eval_cpp_source(
            self.board_cc,
            {"CONFIG_OSPTEK_P4C5_AUDIO_PROFILE_ONBOARD": 1, **self.IDF6_MACROS},
        )
        self.assertEqual(errors, [])
        active_text = "\n".join(active_lines)

        self.assertIn('#include "codecs/es8311_audio_codec.h"', active_text)
        self.assertNotIn("dummy_audio_codec.h", active_text)
        self.assertIn("Es8311AudioCodec", active_text)
        self.assertNotIn("DummyAudioCodec", active_text)
        self.assertIn("AUDIO_CODEC_ES8311_ADDR", active_text)
        self.assertIn("AUDIO_CODEC_PA_PIN", active_text)
        self.assertIn("AUDIO_CODEC_I2C_PORT", active_text)
        self.assertIn("AUDIO_CODEC_I2C_SDA_PIN", active_text)
        self.assertIn("AUDIO_CODEC_I2C_SCL_PIN", active_text)
        for i2s_macro in (
            "AUDIO_I2S_GPIO_MCLK",
            "AUDIO_I2S_GPIO_BCLK",
            "AUDIO_I2S_GPIO_WS",
            "AUDIO_I2S_GPIO_DOUT",
            "AUDIO_I2S_GPIO_DIN",
        ):
            self.assertIn(i2s_macro, active_text)

        self._assert_common_board_invariants(active_text)

    def test_board_cc_respeaker_profile_uses_dummy_codec_with_strict_isolation(self):
        active_lines, errors = _eval_cpp_source(
            self.board_cc,
            {"CONFIG_OSPTEK_P4C5_AUDIO_PROFILE_RESPEAKER": 1, **self.IDF6_MACROS},
        )
        self.assertEqual(errors, [])
        active_text = "\n".join(active_lines)

        self.assertIn('#include "codecs/dummy_audio_codec.h"', active_text)
        self.assertIn("DummyAudioCodec", active_text)

        # Shared I2C bus (GPIO7/GPIO8) is initialized in RESPEAKER for polled touch (0x68),
        # while ES8311 (0x18), NS4150 (GPIO53), and I2S0 (GPIO9-13) remain strictly excluded.
        forbidden_patterns = (
            r"es8311_audio_codec\.h",
            r"\bEs8311AudioCodec\b",
            r"\bES8311\b",
            r"\bAUDIO_CODEC_ES8311_ADDR\b",
            r"\bAUDIO_CODEC_PA_PIN\b",
            r"\bGPIO_NUM_53\b",
            r"\b0x18\b",
            r"\bI2S_NUM_0\b",
            r"\bAUDIO_I2S_GPIO_[A-Z]+\b",
            r"\bGPIO_NUM_(?:9|10|11|12|13)\b",
        )
        for pattern in forbidden_patterns:
            self.assertNotRegex(
                active_text,
                pattern,
                f"RESPEAKER build path in board .cc leaked {pattern}",
            )

        self._assert_common_board_invariants(active_text)

    def test_board_cc_without_audio_profile_emits_preprocessor_error(self):
        _, errors = _eval_cpp_source(self.board_cc, self.IDF6_MACROS)
        self.assertTrue(
            errors,
            "osptek_esp32_p4c5_board.cc must emit #error when no OSPTEK P4C5 audio profile is selected",
        )

    def test_jd9366_drivers_and_board_sources_preserve_hardware_safety_invariants(self):
        # Touch I2C address must be 0x68 (not 0x5A)
        touch_h_lines, errors = _eval_cpp_source(self.touch_jd9366_h, {})
        self.assertEqual(errors, [])
        touch_defines = _extract_c_defines(touch_h_lines)
        self.assertEqual(
            touch_defines.get("ESP_LCD_TOUCH_IO_I2C_JD9366_ADDRESS"),
            "(0x68)",
        )

        # SWRESET (0x01 / LCD_CMD_SWRESET) must stay commented out in esp_lcd_jd9366.c
        self.assertIn("SPDX-License-Identifier: Apache-2.0", self.jd9366_c)
        jd9366_active_text = "\n".join(_eval_cpp_source(self.jd9366_c, {"SOC_MIPI_DSI_SUPPORTED": 1})[0])
        self.assertNotIn("LCD_CMD_SWRESET", jd9366_active_text)
        self.assertIn("// ESP_RETURN_ON_ERROR(esp_lcd_panel_io_tx_param(io, LCD_CMD_SWRESET", self.jd9366_c)

        # Explicit lcd_init_cmds must define 0-byte DCS commands for 0x11 and 0x29
        self.assertIn("lcd_init_cmds[]", self.lcd_init_cmds_h)
        self.assertIn("lcd_init_cmds_size", self.lcd_init_cmds_h)
        self.assertRegex(self.lcd_init_cmds_h, r"\{0x11,\s*NULL,\s*0,")
        self.assertRegex(self.lcd_init_cmds_h, r"\{0x29,\s*NULL,\s*0,")

        # Never call i2c_master_probe anywhere in the board sources
        for path in sorted(BOARD_DIR.glob("*.[ch]*")):
            self.assertNotIn(
                "i2c_master_probe",
                path.read_text(encoding="utf-8"),
                f"{path.name} must not use i2c_master_probe",
            )

    def _assert_common_board_invariants(self, active_text: str) -> None:
        self.assertRegex(
            active_text,
            r"class\s+OsptekEsp32P4c5Board\s*:\s*public\s+WifiBoard\b",
        )
        self.assertIn("boot_button_(BOOT_BUTTON_GPIO)", active_text)
        self.assertRegex(
            active_text,
            r"\bboot_button_\s*\.\s*OnClick\s*\(",
        )
        self.assertIn("kDeviceStateStarting", active_text)
        self.assertRegex(
            active_text,
            r"\bapp\s*\.\s*ToggleChatState\s*\(\s*\)",
        )
        self.assertRegex(
            active_text,
            r"\bboot_button_\s*\.\s*OnLongPress\s*\(\s*\[[^\]]*\]\s*\([^)]*\)\s*\{[^}]*\bEnterWifiConfigMode\s*\(\s*\)\s*;[^}]*\}\s*\)",
        )
        self.assertIn("DECLARE_BOARD(OsptekEsp32P4c5Board)", active_text)

        # Shared I2C bus (I2C_NUM_1, GPIO7/8) for polled touch (and optional ES8311)
        self.assertIn("InitializeI2cBus()", active_text)
        self.assertIn("i2c_new_master_bus", active_text)
        self.assertIn("AUDIO_CODEC_I2C_PORT", active_text)
        self.assertIn("AUDIO_CODEC_I2C_SDA_PIN", active_text)
        self.assertIn("AUDIO_CODEC_I2C_SCL_PIN", active_text)
        self.assertNotIn("i2c_master_probe", active_text)

        # Stage 1.3 JD9366TC MIPI-DSI display & polled touch contracts
        self.assertRegex(
            active_text,
            r"class\s+OsptekLcdDisplay\s*:\s*public\s+MipiLcdDisplay\b",
        )
        self.assertIn("if (display_ != nullptr && Lock(0))", active_text)
        self.assertIn(
            "lv_display_set_rotation(display_, LV_DISPLAY_ROTATION_90);",
            active_text,
        )
        self.assertIn("width_ = DISPLAY_HEIGHT;", active_text)
        self.assertIn("height_ = DISPLAY_WIDTH;", active_text)
        self.assertIn("Unlock();", active_text)
        self.assertNotIn("LV_DISPLAY_ROTATION_180", active_text)
        self.assertNotIn("LV_DISPLAY_ROTATION_270", active_text)
        self.assertIn("MipiLcdDisplay::SetupUI();", active_text)
        self.assertIn("LV_OBJ_FLAG_CLICKABLE", active_text)
        self.assertIn("LV_EVENT_CLICKED", active_text)
        self.assertIn("LV_EVENT_CHILD_CREATED", active_text)
        self.assertIn("LV_OBJ_FLAG_EVENT_BUBBLE", active_text)
        for overlay_member in (
            "emoji_box_",
            "top_bar_",
            "status_bar_",
            "bottom_bar_",
            "low_battery_popup_",
        ):
            self.assertIn(overlay_member, active_text)
        self.assertIn("lv_obj_remove_flag(obj, LV_OBJ_FLAG_CLICKABLE)", active_text)
        self.assertIn("Application::GetInstance().ToggleChatState()", active_text)

        self.assertIn("InitializeLcd()", active_text)
        self.assertIn("esp_ldo_acquire_channel", active_text)
        self.assertIn("esp_lcd_new_dsi_bus", active_text)
        self.assertIn("esp_lcd_new_panel_io_dbi", active_text)
        self.assertIn("LCD_COLOR_FMT_RGB565", active_text)
        self.assertIn("vendor_config.init_cmds = lcd_init_cmds;", active_text)
        self.assertIn("vendor_config.init_cmds_size = lcd_init_cmds_size;", active_text)
        self.assertIn("panel_config.reset_gpio_num = DISPLAY_RESET_PIN;", active_text)
        self.assertIn("esp_lcd_new_panel_jd9366", active_text)
        self.assertIn("esp_lcd_dpi_panel_enable_dma2d(panel)", active_text)
        self.assertIn("esp_lcd_panel_reset(panel)", active_text)
        self.assertIn("esp_lcd_panel_init(panel)", active_text)
        self.assertIn("esp_lcd_panel_disp_on_off(panel, true)", active_text)
        self.assertIn("new OsptekLcdDisplay(panel_io, panel)", active_text)

        self.assertIn("InitializeTouch()", active_text)
        self.assertIn("TOUCH_I2C_ADDR", active_text)
        self.assertIn("TOUCH_I2C_CLK_HZ", active_text)
        self.assertIn("TOUCH_RST_PIN", active_text)
        self.assertIn("TOUCH_INT_PIN", active_text)
        self.assertIn("esp_lcd_new_panel_io_i2c(codec_i2c_bus_", active_text)
        self.assertIn("esp_lcd_touch_new_i2c_jd9366", active_text)
        self.assertIn("lvgl_port_add_touch", active_text)
        self.assertIn("touch->data.points = 0;", active_text)

        self.assertRegex(
            active_text,
            r"virtual\s+Display\s*\*\s*GetDisplay\s*\(\s*\)\s*override\b",
        )

        # Stage 1.4 SC2336 MIPI-CSI camera (EspVideo) contracts
        self.assertIn('#include "esp_video.h"', active_text)
        self.assertIn("InitializeCamera()", active_text)
        self.assertIn("GPIO_MODE_OUTPUT_OD", active_text)
        self.assertIn("GPIO_PULLUP_DISABLE", active_text)
        self.assertIn("GPIO_PULLDOWN_DISABLE", active_text)
        self.assertIn("CAMERA_RESET_PIN", active_text)
        self.assertRegex(active_text, r"\.init_sccb\s*=\s*false\b")
        self.assertRegex(active_text, r"\.i2c_handle\s*=\s*codec_i2c_bus_\b")
        self.assertRegex(active_text, r"\.freq\s*=\s*CAMERA_SCCB_CLK_HZ\b")
        self.assertRegex(active_text, r"\.reset_pin\s*=\s*GPIO_NUM_NC\b")
        self.assertRegex(active_text, r"\.pwdn_pin\s*=\s*CAMERA_PWDN_PIN\b")
        self.assertRegex(active_text, r"\bnew\s+EspVideo\b")
        self.assertRegex(
            active_text,
            r"virtual\s+Camera\s*\*\s*GetCamera\s*\(\s*\)\s*override\b",
        )

        # Stage 2.1 PwmBacklight (GPIO20, 25 kHz) & PowerSaveTimer idle sleep/wake contracts
        self.assertIn('#include "power_save_timer.h"', active_text)
        self.assertRegex(
            active_text,
            r"virtual\s+Backlight\s*\*\s*GetBacklight\s*\(\s*\)\s*override\s*\{[^}]*"
            r"static\s+PwmBacklight\s+backlight\s*\(\s*"
            r"DISPLAY_BACKLIGHT_PIN\s*,\s*"
            r"DISPLAY_BACKLIGHT_OUTPUT_INVERT\s*,\s*"
            r"DISPLAY_BACKLIGHT_PWM_FREQ_HZ\s*\)\s*;\s*return\s+&backlight\s*;",
        )
        self.assertRegex(
            active_text,
            r"OsptekEsp32P4c5Board\s*\(\s*\)[^{]*\{[^}]*"
            r"InitializeI2cBus\s*\(\s*\)\s*;[^}]*"
            r"InitializeLcd\s*\(\s*\)\s*;[^}]*"
            r"GetBacklight\s*\(\s*\)\s*->\s*RestoreBrightness\s*\(\s*\)\s*;[^}]*"
            r"InitializeTouch\s*\(\s*\)\s*;[^}]*"
            r"InitializePowerSaveTimer\s*\(\s*\)\s*;",
        )
        self.assertRegex(
            active_text,
            r"new\s+PowerSaveTimer\s*\(\s*-1\s*,\s*"
            r"DISPLAY_IDLE_DIM_SECONDS\s*,\s*"
            r"DISPLAY_IDLE_OFF_SECONDS\s*\)",
        )
        self.assertIn("power_save_timer_->SetEnabled(true);", active_text)
        self.assertIn("DISPLAY_IDLE_DIM_BRIGHTNESS", active_text)
        self.assertRegex(
            active_text,
            r"virtual\s+void\s+SetPowerSaveLevel\s*\(\s*PowerSaveLevel\s+level\s*\)\s*override\s*\{[^}]*"
            r"if\s*\(\s*level\s*!=\s*PowerSaveLevel::LOW_POWER\s*\)\s*\{\s*"
            r"NotifyActivityFromBackground\s*\(\s*\)\s*;\s*\}\s*"
            r"WifiBoard::SetPowerSaveLevel\s*\(\s*level\s*\)\s*;",
        )
        self.assertRegex(
            active_text,
            r"bool\s+IsScreenAsleep\s*\(\s*\)\s*const\s*\{[^}]*"
            r"display_sleep_state_\.load\([^)]*\)\s*==\s*DisplaySleepState::kScreenOff\s*;",
        )
        self.assertNotRegex(
            active_text,
            r"IsScreenAsleep\s*\([^)]*\)[^{]*\{[^}]*brightness\s*\(\s*\)",
        )
        self.assertRegex(
            active_text,
            r"void\s+OsptekLcdDisplay::OnTap\s*\([^)]*\)\s*\{[^}]*"
            r"OsptekEsp32P4c5Board::ConsumeWakeTapSuppression\s*\(\s*\)",
        )
        self.assertIn("GetBacklight()->SetBrightness(0);", active_text)
        self.assertNotIn("esp_lcd_panel_disp_sleep", active_text)
        self.assertNotRegex(
            active_text,
            r"esp_lcd_panel_disp_on_off\s*\([^,]+,\s*false\s*\)",
        )

        # No unused Stage 2 Adapter J3 / GPIO23 or Stage 3 XVF3800 bleed
        for deferred_pattern in (
            r"\bGPIO_NUM_(?:4|5|6|21|23)\b",
            r"\bXvf3800AudioCodec\b",
            r"\bXVF3800\b",
            r"\bI2S_NUM_1\b",
            r"\b0x2[Cc]\b",
            r"\bGPIO_NUM_(?:27|28|29|30)\b",
        ):
            self.assertNotRegex(
                active_text,
                deferred_pattern,
                f"Stage 2.1 board .cc leaked deferred symbol {deferred_pattern}",
            )


if __name__ == "__main__":
    unittest.main()
