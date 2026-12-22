#!/usr/bin/env python3
"""Empirically cross-compile EVERY runtime file of totk-linux-native-recomp
for PS5 (x86_64-sie-ps5, -march=znver2) to map exact compile passes and failures.
"""

from __future__ import annotations

import concurrent.futures
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TOTK_ROOT = Path(os.environ.get("TOTK_UPSTREAM_SRC", str(Path(__file__).resolve().parent.parent.parent / "totk-linux-native-recomp")))
TOTK_RT = TOTK_ROOT / "runtime"
KIT_ROOT = PROJECT_ROOT / "third_party" / "ps5-kit"
GEN_DIR = PROJECT_ROOT / "build" / "gen"
PROBE_OBJ_DIR = PROJECT_ROOT / "build" / "probe_rt_obj"
VMA_SRC = Path(os.environ.get("VMA_HEADER", str(Path(__file__).resolve().parent.parent / "third_party" / "vma" / "vk_mem_alloc.h")))
VMA_DIR = PROJECT_ROOT / "third_party" / "vma"


def ensure_generated_headers() -> None:
    GEN_DIR.mkdir(parents=True, exist_ok=True)
    if not (GEN_DIR / "layout.h").is_file():
        sys.path.insert(0, str(TOTK_ROOT / "recomp"))
        import layout  # type: ignore

        mods = layout.layout(os.environ.get("TOTK_EXEFS", "./exefs"))
        if not mods:
            # Game-free bootstrap build (fresh clone with no ExeFS present):
            # libtotkrt_ps5.a only reads MOD_MAIN_BASE (invariant FIRST_BASE = 0x7000000000);
            # per-game sizes and module tables are generated fresh when building a game.
            mods = [
                ("main", layout.FIRST_BASE, 0x05000000),
                ("subsdk0", layout.align_up(layout.FIRST_BASE + 0x05000000), 0x00400000),
                ("sdk", layout.align_up(layout.FIRST_BASE + 0x05400000), 0x01000000),
            ]
        layout.write(mods, str(GEN_DIR))

    patches_h = GEN_DIR / "patches.h"
    if not patches_h.is_file():
        patches_h.write_text(
            "#pragma once\n"
            "#define RT_PATCH_PAGE 0x7003b00000ull\n"
            "#define RT_PATCH_COUNT 0\n"
            "#define RT_PATCH_PICK_COUNT 0\n"
            "#define RT_PATCH_SETS(X)\n"
            "#define RT_PATCH_PICKS(X)\n"
            "#define RT_PLUGIN_COUNT 0\n"
            "#define RT_PLUGINS(X)\n"
            "#define RT_PLUGIN_WRITES(X)\n",
            encoding="utf-8",
        )

    romfs_cfg = GEN_DIR / "romfs_config.h"
    romfs_cfg.write_text(
        '#pragma once\n'
        '#define ROMFS_IMAGE_SHA256 "0000000000000000000000000000000000000000000000000000000000000000"\n'
        '#define ROMFS_INDEX_SHA256 "0000000000000000000000000000000000000000000000000000000000000000"\n'
        '#define ROMFS_FILE_COUNT 0\n'
        '#define ROMFS_IMAGE_SIZE 0ull\n',
        encoding="utf-8",
    )

    VMA_DIR.mkdir(parents=True, exist_ok=True)
    if not (VMA_DIR / "vk_mem_alloc.h").is_file() and VMA_SRC.is_file():
        shutil.copy2(VMA_SRC, VMA_DIR / "vk_mem_alloc.h")


SKIP_RT_FILES = {
    "platform/linux.c",
    "gfx_window_sdl.c",
    "folder_pick_sdl.c",
    "input_sdl.c",
    "swkbd_sdl.c",
    "ui/menu_sdl.cpp",
}


def collect_sources() -> list[tuple[Path, str]]:
    """Return [(source_path, kind)] mirroring tools/build_game.py runtime_sources()."""
    pats = (
        ("*.c", "rt_c"),
        ("*.cpp", "rt_cpp"),
        ("platform/*.c", "plat"),
        ("ui/*.cpp", "ui"),
        ("third_party/imgui/*.cpp", "imgui"),
        ("third_party/imgui/backends/*.cpp", "imgui_backend"),
        ("third_party/FidelityFX/sdk/src/shared/*.cpp", "ffx"),
        ("third_party/FidelityFX/sdk/src/backends/vk/*.cpp", "ffx"),
        ("third_party/FidelityFX/sdk/src/components/*/*.cpp", "ffx"),
    )
    out: list[tuple[Path, str]] = []
    for pat, kind in pats:
        for p in sorted(TOTK_RT.glob(pat)):
            stem = p.stem
            rel = p.relative_to(TOTK_RT).as_posix()
            if stem.endswith("_win") or p.name in ("win32.c", "totk.rc") or rel in SKIP_RT_FILES:
                continue
            out.append((p, kind))
    return out


def prepare_ps5_override(src: Path, rel: Path) -> Path:
    """Create PS5-specific compile-time copies of menu.cpp / cfg.c inside build/ without touching upstream."""
    rel_posix = rel.as_posix()
    override_dir = PROJECT_ROOT / "build" / "ps5_rt_overrides"
    if rel_posix == "ui/menu.cpp":
        txt = src.read_text(encoding="utf-8")
        repls = [
            (
                '#include "ui/menu.h"',
                '#include "ui/menu.h"\n#include "trophies_ps5.h"',
            ),
            (
                'enum { TAB_SCREEN, TAB_GAME, TAB_SOUND, TAB_CONTROLS, TAB_AMIIBO, TAB_ADVANCED, TAB_MODS, TAB_CHEATS, TAB_COUNT };',
                'enum { TAB_SCREEN, TAB_CONTROLS, TAB_MODS, TAB_TROPHIES, TAB_COUNT, TAB_GAME = TAB_SCREEN, TAB_SOUND = TAB_CONTROLS, TAB_AMIIBO = -1, TAB_ADVANCED = -2, TAB_CHEATS = -3 };',
            ),
            (
                'static const UiTextId kTabNames[TAB_COUNT] = {UI_MENU_TAB_SCREEN,   UI_MENU_TAB_GAME,   UI_MENU_TAB_SOUND,\n'
                '                                              UI_MENU_TAB_CONTROLS, UI_MENU_TAB_AMIIBO, UI_MENU_TAB_ADVANCED,\n'
                '                                              UI_MENU_TAB_MODS,     UI_MENU_TAB_CHEATS};',
                'static const UiTextId kTabNames[TAB_COUNT] = {UI_MENU_TAB_SCREEN, UI_MENU_TAB_CONTROLS, UI_MENU_TAB_MODS, UI_MENU_TAB_MODS};\n'
                'static bool ps5_menu_is_es(void) {\n'
                '    const char *ml = menu_text_lang();\n'
                '    return ml && strncmp(ml, "es", 2) == 0;\n'
                '}\n'
                'static const char *ps5_tab_label(int k) {\n'
                '    bool es = ps5_menu_is_es();\n'
                '    switch (k) {\n'
                '    case TAB_SCREEN:   return "Video";\n'
                '    case TAB_CONTROLS: return es ? "Audio y Control" : "Audio & Input";\n'
                '    case TAB_MODS:     return "Mods";\n'
                '    case TAB_TROPHIES: return es ? "Trofeos" : "Trophies";\n'
                '    default:           return menu_text(kTabNames[k]);\n'
                '    }\n'
                '}\n'
                'static std::atomic<int> g_ps5_hud_toggle_req{0};\n'
                'static float g_ps5_fps = 0.0f;\n'
                'static float g_ps5_ms = 0.0f;\n'
                'static int ps5_hud_mode_from_str(const char *v) {\n'
                '    if (!v || !*v || !strcmp(v, "1") || !strcmp(v, "badge")) return 1;\n'
                '    if (!strcmp(v, "2") || !strcmp(v, "compact")) return 2;\n'
                '    if (!strcmp(v, "3") || !strcmp(v, "full") || !strcmp(v, "detailed")) return 3;\n'
                '    if (!strcmp(v, "0") || !strcmp(v, "off")) return 0;\n'
                '    return 1;\n'
                '}\n'
                'static const char *ps5_hud_mode_key(int m) {\n'
                '    static const char *const k[] = {"off", "badge", "compact", "full"};\n'
                '    return (m >= 0 && m < 4) ? k[m] : "badge";\n'
                '}\n'
                'static int ps5_hud_pos_from_str(const char *v) {\n'
                '    if (!v || !*v || !strcmp(v, "tr")) return 3;\n'
                '    if (!strcmp(v, "tl")) return 1;\n'
                '    if (!strcmp(v, "tc")) return 2;\n'
                '    if (!strcmp(v, "bl")) return 4;\n'
                '    if (!strcmp(v, "br")) return 5;\n'
                '    return 3;\n'
                '}\n'
                'static const char *ps5_hud_pos_key(int idx) {\n'
                '    static const char *const k[] = {"tl", "tc", "tr", "bl", "br"};\n'
                '    return (idx >= 1 && idx <= 5) ? k[idx - 1] : "tr";\n'
                '}\n'
                'extern "C" void ps5_hud_toggle_l3r3(void) {\n'
                '    g_ps5_hud_toggle_req.fetch_add(1, std::memory_order_release);\n'
                '}\n'
                'static void ps5_hud_apply_mode(int nxt) {\n'
                '    cfg_set("TOTK_PS5_HUD_MODE", ps5_hud_mode_key(nxt));\n'
                '    if (nxt == 0) cfg_set("TOTK_PERF_OVERLAY", "off");\n'
                '    else if (nxt == 3) cfg_set("TOTK_PERF_OVERLAY", "full");\n'
                '    else cfg_set("TOTK_PERF_OVERLAY", "fps");\n'
                '    opt_save_soon();\n'
                '}\n'
                'static void ps5_hud_apply_toggle_if_needed(void) {\n'
                '    int req = g_ps5_hud_toggle_req.exchange(0, std::memory_order_acq_rel);\n'
                '    if (req <= 0) return;\n'
                '    int cur = ps5_hud_mode_from_str(cfg_value("TOTK_PS5_HUD_MODE"));\n'
                '    /* Cycle: 1 (Zonai Pill) -> 2 (Compact FPS) -> 3 (Detailed) -> 0 (Off) -> 1 */\n'
                '    static const int next_map[4] = {1, 2, 3, 0};\n'
                '    ps5_hud_apply_mode(next_map[cur & 3]);\n'
                '}\n'
                'static ImVec2 ps5_hud_anchor(const MenuTarget *t, float bw, float bh, float margin) {\n'
                '    float w = (float)t->width, h = (float)t->height;\n'
                '    int pos = ps5_hud_pos_from_str(cfg_value("TOTK_PS5_HUD_POS"));\n'
                '    switch (pos) {\n'
                '    case 1: return ImVec2(margin, margin);\n'
                '    case 2: return ImVec2((w - bw) * 0.5f, margin);\n'
                '    case 3: return ImVec2(w - margin - bw, margin);\n'
                '    case 4: return ImVec2(margin, h - margin - bh);\n'
                '    case 5: return ImVec2(w - margin - bw, h - margin - bh);\n'
                '    default: return ImVec2(w - margin - bw, margin);\n'
                '    }\n'
                '}\n'
                'static void ps5_res_label(char *buf, size_t cap) {\n'
                '    unsigned out[2] = {2560, 1440}, scene[2] = {2560, 1440};\n'
                '    res_sizes(out, scene);\n'
                '    const char *out_s = out[1] >= 2100 ? "4K" : out[1] >= 1400 ? "1440p" : "1080p";\n'
                '    if (scene[1] + 40 < out[1]) {\n'
                '        unsigned sh = scene[1] >= 1400 ? 1440 : scene[1] >= 1040 ? 1080 : scene[1];\n'
                '        snprintf(buf, cap, "%up > %s FSR", sh, out_s);\n'
                '    } else {\n'
                '        snprintf(buf, cap, "%s", out_s);\n'
                '    }\n'
                '}\n'
                'static void ps5_hud_window_anchor(const MenuTarget *t, float margin, ImVec2 &pos, ImVec2 &pivot) {\n'
                '    float w = (float)t->width, h = (float)t->height;\n'
                '    int hp = ps5_hud_pos_from_str(cfg_value("TOTK_PS5_HUD_POS"));\n'
                '    switch (hp) {\n'
                '    case 1: pos = ImVec2(margin, margin); pivot = ImVec2(0.0f, 0.0f); break;\n'
                '    case 2: pos = ImVec2(w * 0.5f, margin); pivot = ImVec2(0.5f, 0.0f); break;\n'
                '    case 3: pos = ImVec2(w - margin, margin); pivot = ImVec2(1.0f, 0.0f); break;\n'
                '    case 4: pos = ImVec2(margin, h - margin); pivot = ImVec2(0.0f, 1.0f); break;\n'
                '    case 5: pos = ImVec2(w - margin, h - margin); pivot = ImVec2(1.0f, 1.0f); break;\n'
                '    default: pos = ImVec2(w - margin, margin); pivot = ImVec2(1.0f, 0.0f); break;\n'
                '    }\n'
                '}\n'
                'static void ps5_perf_full_draw(const MenuTarget *t, float scale) {\n'
                '    PerfStats s;\n'
                '    perfmon_snapshot(&s);\n'
                '    ImVec2 anchor, pivot;\n'
                '    ps5_hud_window_anchor(t, 16.0f * scale, anchor, pivot);\n'
                '    ImGui::SetNextWindowPos(anchor, ImGuiCond_Always, pivot);\n'
                '    ImGui::SetNextWindowBgAlpha(0.88f);\n'
                '    ImGui::PushStyleColor(ImGuiCol_WindowBg, ImVec4(10.0f/255.0f, 18.0f/255.0f, 17.0f/255.0f, 0.90f));\n'
                '    ImGui::PushStyleColor(ImGuiCol_Border, ImVec4(235.0f/255.0f, 196.0f/255.0f, 84.0f/255.0f, 0.82f));\n'
                '    ImGui::PushStyleVar(ImGuiStyleVar_WindowBorderSize, 1.3f * scale);\n'
                '    ImGui::PushStyleVar(ImGuiStyleVar_WindowRounding, 10.0f * scale);\n'
                '    ImGui::Begin("##ps5_perf_card", nullptr,\n'
                '                 ImGuiWindowFlags_NoDecoration | ImGuiWindowFlags_AlwaysAutoResize |\n'
                '                 ImGuiWindowFlags_NoInputs | ImGuiWindowFlags_NoNav |\n'
                '                 ImGuiWindowFlags_NoFocusOnAppearing | ImGuiWindowFlags_NoSavedSettings);\n'
                '    if (g_open.load(std::memory_order_relaxed)) ImGui::BringWindowToDisplayBack(ImGui::GetCurrentWindow());\n'
                '    else ImGui::BringWindowToDisplayFront(ImGui::GetCurrentWindow());\n'
                '    ImGui::SetWindowFontScale(0.76f);\n'
                '    const ImVec4 gold_c(235.0f/255.0f, 196.0f/255.0f, 84.0f/255.0f, 1.0f);\n'
                '    const ImVec4 em_c(42.0f/255.0f, 232.0f/255.0f, 176.0f/255.0f, 1.0f);\n'
                '    const ImVec4 text_c(238.0f/255.0f, 242.0f/255.0f, 236.0f/255.0f, 0.95f);\n'
                '    char hdr[80];\n'
                '    if (s.low1_fps > 0.0f)\n'
                '        snprintf(hdr, sizeof hdr, "totk-ps5-recomp  \\xC2\\xB7  %.0f FPS (1%% %.0f)  %.1f ms", s.fps, s.low1_fps, s.frame_ms_avg);\n'
                '    else\n'
                '        snprintf(hdr, sizeof hdr, "totk-ps5-recomp  \\xC2\\xB7  %.0f FPS  (%.1f ms)", s.fps, s.frame_ms_avg);\n'
                '    ImGui::TextColored(gold_c, "%s", hdr);\n'
                '    float top = s.frame_ms_max > 50.0f ? s.frame_ms_max : 50.0f;\n'
                '    ImGui::PushStyleColor(ImGuiCol_PlotLines, em_c);\n'
                '    ImGui::PushStyleColor(ImGuiCol_FrameBg, ImVec4(16.0f/255.0f, 28.0f/255.0f, 26.0f/255.0f, 0.90f));\n'
                '    ImGui::PlotLines("##ft", s.frame_ms, PERF_HISTORY, 0, nullptr, 0.0f, top, ImVec2(290.0f * scale, 44.0f * scale));\n'
                '    ImGui::PopStyleColor(2);\n'
                '    unsigned out[2] = {0, 0}, scene[2] = {0, 0};\n'
                '    res_sizes(out, scene);\n'
                '    if (ImGui::BeginTable("##ps5_perf_tbl", 2, ImGuiTableFlags_SizingFixedFit)) {\n'
                '        ImGui::TableSetupColumn("##l", ImGuiTableColumnFlags_WidthStretch);\n'
                '        ImGui::TableSetupColumn("##v", ImGuiTableColumnFlags_WidthFixed, 195.0f * scale);\n'
                '        auto row = [&](const char *lbl, const char *val, const ImVec4 &col) {\n'
                '            ImGui::TableNextColumn();\n'
                '            ImGui::TextColored(col, "%s", lbl);\n'
                '            ImGui::TableNextColumn();\n'
                '            float pad = ImGui::GetContentRegionAvail().x - ImGui::CalcTextSize(val).x;\n'
                '            if (pad > 0) ImGui::SetCursorPosX(ImGui::GetCursorPosX() + pad);\n'
                '            ImGui::TextColored(text_c, "%s", val);\n'
                '        };\n'
                '        char v_res[64], v_rep[32], v_gpu[32], v_ram[48];\n'
                '        if (scene[0] && out[0] && (scene[0] != out[0] || scene[1] != out[1]))\n'
                '            snprintf(v_res, sizeof v_res, "%ux%u > %ux%u", scene[0], scene[1], out[0], out[1]);\n'
                '        else\n'
                '            snprintf(v_res, sizeof v_res, "%ux%u", out[0] ? out[0] : t->width, out[1] ? out[1] : t->height);\n'
                '        snprintf(v_rep, sizeof v_rep, "%.2f ms", s.replay_ms);\n'
                '        if (s.gpu_ms >= 0.0f) snprintf(v_gpu, sizeof v_gpu, "%.2f ms", s.gpu_ms);\n'
                '        else snprintf(v_gpu, sizeof v_gpu, "--");\n'
                '        snprintf(v_ram, sizeof v_ram, "%.1f / %.1f GB", s.ram_game_mb / 1024.0f, s.ram_total_mb / 1024.0f);\n'
                '        row("Render", v_res, em_c);\n'
                '        row("CPU Replay", v_rep, text_c);\n'
                '        row("GPU Busy", v_gpu, text_c);\n'
                '        row("PS5 RAM", v_ram, gold_c);\n'
                '        ImGui::EndTable();\n'
                '    }\n'
                '    ImGui::End();\n'
                '    ImGui::PopStyleVar(2);\n'
                '    ImGui::PopStyleColor(2);\n'
                '}\n'
                'static void tab_ps5_video(float scale) {\n'
                '    bool es = ps5_menu_is_es();\n'
                '    opt_begin("##ps5_video", scale);\n'
                '    opt_group_text(es ? "Resolucion y Rendimiento" : "Display & Performance");\n'
                '    const char *or_v = cfg_value("TOTK_OUTPUT_RES");\n'
                '    const char *rs_v = cfg_value("TOTK_RENDER_SCALE");\n'
                '    int dcur = 0;\n'
                '    if (or_v && !strcmp(or_v, "3840x2160")) dcur = (rs_v && !strcmp(rs_v, "100")) ? 2 : 1;\n'
                '    else if (or_v && !strcmp(or_v, "1920x1080")) dcur = 3;\n'
                '    const char *dnames_es[] = {"1440p Nativo", "4K FSR (1440p > 4K)", "4K Nativo", "1080p Nativo"};\n'
                '    const char *dnames_en[] = {"1440p Native", "4K FSR (1440p > 4K)", "4K Native", "1080p Native"};\n'
                '    int dstep = opt_text_row("##ps5_display_mode", es ? "Modo de Pantalla" : "Display Mode",\n'
                '                             (es ? dnames_es : dnames_en)[dcur], es ? "Al reiniciar" : "After restart",\n'
                '                             es ? "1440p Nativo, 4K FSR (1440p > 4K) o 4K Nativo."\n'
                '                                : "1440p Native, 4K FSR (1440p > 4K), or 4K Native.",\n'
                '                             false, true);\n'
                '    if (dstep == 2 || dstep == 1 || dstep == -1) {\n'
                '        int nxt = (dcur + (dstep == -1 ? 3 : 1)) % 4;\n'
                '        cfg_set("TOTK_FRAME_GEN", "off");\n'
                '        cfg_set("TOTK_DYNAMIC_RES", "0");\n'
                '        cfg_set("TOTK_UPSCALER", "fsr");\n'
                '        if (nxt == 0) { cfg_set("TOTK_OUTPUT_RES", "2560x1440"); cfg_set("TOTK_WINDOW_SIZE", "2560x1440"); cfg_set("TOTK_RENDER_SCALE", "100"); }\n'
                '        else if (nxt == 1) { cfg_set("TOTK_OUTPUT_RES", "3840x2160"); cfg_set("TOTK_WINDOW_SIZE", "3840x2160"); cfg_set("TOTK_RENDER_SCALE", "67"); }\n'
                '        else if (nxt == 2) { cfg_set("TOTK_OUTPUT_RES", "3840x2160"); cfg_set("TOTK_WINDOW_SIZE", "3840x2160"); cfg_set("TOTK_RENDER_SCALE", "100"); }\n'
                '        else { cfg_set("TOTK_OUTPUT_RES", "1920x1080"); cfg_set("TOTK_WINDOW_SIZE", "1920x1080"); cfg_set("TOTK_RENDER_SCALE", "100"); }\n'
                '        opt_save_soon();\n'
                '    }\n'
                '    static const char *const fps_vals[] = {"30", "60"};\n'
                '    static const char *const fps_names[] = {"30 FPS", "60 FPS"};\n'
                '    opt_choice_list("TOTK_FPS_LIMIT", UI_MENU_FPS_LIMIT, fps_vals, fps_names, 2, UI_MENU_FPS_LIMIT_DESC);\n'
                '    opt_group_text(es ? "HUD de FPS (Atajo: L3 + R3)" : "FPS HUD (Shortcut: L3 + R3)");\n'
                '    int mcur = ps5_hud_mode_from_str(cfg_value("TOTK_PS5_HUD_MODE"));\n'
                '    const char *mnames_es[] = {"Oculto", "Estandar (FPS + Res + ms)", "Reducido (Solo FPS)", "Detallado"};\n'
                '    const char *mnames_en[] = {"Off", "Standard (FPS + Res + ms)", "Compact (FPS Only)", "Detailed"};\n'
                '    int mstep = opt_text_row("##ps5_hud_mode", es ? "Modo del HUD" : "HUD Mode",\n'
                '                             (es ? mnames_es : mnames_en)[mcur], nullptr,\n'
                '                             es ? "L3 + R3 alterna: Estandar -> Reducido -> Detallado -> Oculto."\n'
                '                                : "L3 + R3 cycles: Standard -> Compact -> Detailed -> Off.",\n'
                '                             false, true);\n'
                '    if (mstep == 2 || mstep == 1 || mstep == -1) {\n'
                '        int nxt = (mcur + (mstep == -1 ? 3 : 1)) % 4;\n'
                '        ps5_hud_apply_mode(nxt);\n'
                '    }\n'
                '    int hcur = ps5_hud_pos_from_str(cfg_value("TOTK_PS5_HUD_POS"));\n'
                '    const char *hud_names_es[] = {"Arriba Izq.", "Arriba Centro", "Arriba Der.", "Abajo Izq.", "Abajo Der."};\n'
                '    const char *hud_names_en[] = {"Top-Left", "Top-Center", "Top-Right", "Bottom-Left", "Bottom-Right"};\n'
                '    int hstep = opt_text_row("##ps5_hud_pos", es ? "Posicion del HUD" : "HUD Position",\n'
                '                             (es ? hud_names_es : hud_names_en)[hcur - 1], nullptr,\n'
                '                             es ? "Coloca el contador de FPS en cualquiera de las 5 posiciones."\n'
                '                                : "Place the FPS counter in any of the 5 positions.",\n'
                '                             false, true);\n'
                '    if (hstep == 2 || hstep == 1 || hstep == -1) {\n'
                '        int nxt = ((hcur - 1 + (hstep == -1 ? 4 : 1)) % 5) + 1;\n'
                '        cfg_set("TOTK_PS5_HUD_POS", ps5_hud_pos_key(nxt));\n'
                '        opt_save_soon();\n'
                '    }\n'
                '    opt_end();\n'
                '}\n'
                'static void tab_ps5_audio_input(float scale) {\n'
                '    opt_begin("##ps5_audio_input", scale);\n'
                '    opt_group_text("Audio");\n'
                '    opt_slider("TOTK_VOLUME", UI_MENU_VOLUME, 0, 100, UI_MENU_VOLUME_DESC, 5, "%.0f %%");\n'
                '    opt_group_text("DualSense");\n'
                '    static const char *const lay_vals[] = {"nintendo", "xbox"};\n'
                '    const char *lay_names[] = {"Nintendo (O=A / X=B)", "PlayStation (X=A / O=B)"};\n'
                '    opt_choice_list("TOTK_PAD_LAYOUT", UI_MENU_PAD_LAYOUT, lay_vals, lay_names, 2, UI_MENU_PAD_LAYOUT_DESC);\n'
                '    static const char *const pr_vals[] = {"playstation", "nintendo", "xbox"};\n'
                '    static const char *const pr_names[] = {"PlayStation", "Nintendo", "Xbox"};\n'
                '    opt_choice_list("TOTK_PROMPTS", UI_MENU_PROMPTS, pr_vals, pr_names, 3, UI_MENU_PROMPTS_DESC);\n'
                '    opt_toggle("TOTK_MOTION", UI_MENU_MOTION, UI_MENU_MOTION_DESC);\n'
                '    opt_slider("TOTK_RUMBLE_STRENGTH", UI_MENU_RUMBLE_STRENGTH, 0, 300, UI_MENU_RUMBLE_STRENGTH_DESC, 10, "%.0f %%");\n'
                '    opt_end();\n'
                '}\n'
                'static ImVec4 ps5_trophy_color(Ps5TrophyTier tier, float a) {\n'
                '    switch (tier) {\n'
                '    case PS5_TROPHY_PLATINUM: return ImVec4(0.50f, 0.86f, 1.00f, a);\n'
                '    case PS5_TROPHY_GOLD:     return ImVec4(1.00f, 0.84f, 0.25f, a);\n'
                '    case PS5_TROPHY_SILVER:   return ImVec4(0.80f, 0.84f, 0.88f, a);\n'
                '    default:                  return ImVec4(0.84f, 0.54f, 0.30f, a);\n'
                '    }\n'
                '}\n'
                'static const char *ps5_trophy_tier_tag(Ps5TrophyTier tier) {\n'
                '    switch (tier) {\n'
                '    case PS5_TROPHY_PLATINUM: return "PLATINO";\n'
                '    case PS5_TROPHY_GOLD:     return "ORO";\n'
                '    case PS5_TROPHY_SILVER:   return "PLATA";\n'
                '    default:                  return "BRONCE";\n'
                '    }\n'
                '}\n'
                'static void tab_trophies(float scale) {\n'
                '    int total = ps5_trophies_count(), unlocked = 0, b = 0, s = 0, g = 0, p = 0;\n'
                '    ps5_trophies_summary(&unlocked, &b, &s, &g, &p);\n'
                '    float pct = total > 0 ? (float)unlocked / (float)total : 0.0f;\n'
                '    ImGui::TextColored(ImVec4(0.50f, 0.86f, 1.00f, 1.0f),\n'
                '                       "Trofeos PS5 (%s)  —  %d / %d (%.0f%%)",\n'
                '                       ps5_trophies_user_label(), unlocked, total, pct * 100.0f);\n'
                '    ImGui::TextDisabled("Platino: %d   |   Oro: %d   |   Plata: %d   |   Bronce: %d", p, g, s, b);\n'
                '    ImGui::ProgressBar(pct, ImVec2(-1.0f, 10.0f * scale), "");\n'
                '    ImGui::Spacing();\n'
                '    if (ImGui::BeginChild("##trophy_list", ImVec2(0, -48.0f * scale), false)) {\n'
                '        for (int i = 0; i < total; ++i) {\n'
                '            Ps5TrophyView tv;\n'
                '            if (!ps5_trophies_get(i, &tv)) continue;\n'
                '            ImVec4 col = tv.unlocked ? ps5_trophy_color(tv.tier, 1.0f) : ImVec4(0.50f, 0.53f, 0.56f, 0.85f);\n'
                '            ImGui::PushID(i);\n'
                '            ImGui::TextColored(col, "%s  [%s]  %s", tv.unlocked ? "[OK]" : "[  ]", ps5_trophy_tier_tag(tv.tier), tv.title);\n'
                '            if (tv.target > 1) {\n'
                '                ImGui::SameLine();\n'
                '                ImGui::TextDisabled("(%d / %d)", tv.cur > tv.target ? tv.target : tv.cur, tv.target);\n'
                '            }\n'
                '            ImGui::Indent(20.0f * scale);\n'
                '            ImGui::TextDisabled("%s", tv.desc);\n'
                '            ImGui::Unindent(20.0f * scale);\n'
                '            ImGui::Separator();\n'
                '            ImGui::PopID();\n'
                '        }\n'
                '    }\n'
                '    ImGui::EndChild();\n'
                '}\n'
                'static void ps5_trophies_draw_banner(uint32_t w, uint32_t h, float scale) {\n'
                '    Ps5TrophyView tv;\n'
                '    float alpha = 0.0f;\n'
                '    if (!ps5_trophies_current_banner(&tv, &alpha) || alpha <= 0.01f) return;\n'
                '    (void)h;\n'
                '    float bw = 460.0f * scale;\n'
                '    float pad = 24.0f * scale;\n'
                '    ImGui::SetNextWindowPos(ImVec2((float)w - bw - pad, pad), ImGuiCond_Always);\n'
                '    ImGui::SetNextWindowSize(ImVec2(bw, 0.0f), ImGuiCond_Always);\n'
                '    ImGui::SetNextWindowBgAlpha(0.88f * alpha);\n'
                '    ImGui::PushStyleVar(ImGuiStyleVar_WindowRounding, 10.0f * scale);\n'
                '    ImGui::PushStyleVar(ImGuiStyleVar_WindowBorderSize, 2.5f * scale);\n'
                '    ImGui::PushStyleColor(ImGuiCol_Border, ps5_trophy_color(tv.tier, alpha));\n'
                '    if (ImGui::Begin("##ps5_trophy_toast", nullptr,\n'
                '                     ImGuiWindowFlags_NoDecoration | ImGuiWindowFlags_NoInputs |\n'
                '                     ImGuiWindowFlags_NoNav | ImGuiWindowFlags_NoSavedSettings |\n'
                '                     ImGuiWindowFlags_AlwaysAutoResize)) {\n'
                '        ImGui::TextColored(ps5_trophy_color(tv.tier, alpha), "TROFEO %s DESBLOQUEADO", ps5_trophy_tier_tag(tv.tier));\n'
                '        ImGui::TextColored(ImVec4(1.0f, 1.0f, 1.0f, alpha), "%s", tv.title);\n'
                '        ImGui::TextColored(ImVec4(0.78f, 0.82f, 0.86f, alpha), "%s", tv.desc);\n'
                '    }\n'
                '    ImGui::End();\n'
                '    ImGui::PopStyleColor(1);\n'
                '    ImGui::PopStyleVar(2);\n'
                '}\n'
                'static uint64_t g_ps5_boot_toast_start_ns = 0;\n'
                'static bool g_ps5_boot_toast_done = false;\n'
                'static bool ps5_boot_toast_active(void) {\n'
                '    if (g_ps5_boot_toast_done) return false;\n'
                '    uint64_t now = plat_now_ns();\n'
                '    if (g_ps5_boot_toast_start_ns == 0 && now > 0) g_ps5_boot_toast_start_ns = now;\n'
                '    if (g_ps5_boot_toast_start_ns == 0) return true;\n'
                '    uint64_t elapsed = now >= g_ps5_boot_toast_start_ns ? (now - g_ps5_boot_toast_start_ns) : 0;\n'
                '    if (elapsed >= 4500000000ull) {\n'
                '        g_ps5_boot_toast_done = true;\n'
                '        return false;\n'
                '    }\n'
                '    return true;\n'
                '}\n'
                'static void ps5_boot_toast_draw(uint32_t w, uint32_t h, float scale) {\n'
                '    if (!ps5_boot_toast_active()) return;\n'
                '    uint64_t now = plat_now_ns();\n'
                '    uint64_t elapsed = now >= g_ps5_boot_toast_start_ns ? (now - g_ps5_boot_toast_start_ns) : 0;\n'
                '    float a = 1.0f;\n'
                '    if (elapsed > 3500000000ull) {\n'
                '        float t = (float)(elapsed - 3500000000ull) / 1000000000.0f;\n'
                '        a = t >= 1.0f ? 0.0f : (1.0f - t);\n'
                '    }\n'
                '    if (a <= 0.01f) return;\n'
                '    const char *label = "PS5 PORT // GITHUB.COM/CLOUDINY";\n'
                '    ImDrawList *dl = ImGui::GetForegroundDrawList();\n'
                '    ImFont *font = ImGui::GetFont();\n'
                '    float size = ImGui::GetFontSize() * 0.85f;\n'
                '    float pad_x = 12.0f * scale, pad_y = 6.0f * scale, margin = 16.0f * scale;\n'
                '    ImVec2 sz = font->CalcTextSizeA(size, FLT_MAX, 0, label);\n'
                '    float bw = sz.x + 2.0f * pad_x, bh = sz.y + 2.0f * pad_y;\n'
                '    ImVec2 p((float)w - bw - margin, (float)h - bh - margin);\n'
                '    ImVec2 q(p.x + bw, p.y + bh);\n'
                '    dl->AddRectFilled(p, q, IM_COL32(14, 18, 22, (int)(190.0f * a)), 6.0f * scale);\n'
                '    dl->AddRect(p, q, IM_COL32(237, 194, 84, (int)(140.0f * a)), 6.0f * scale, 0, 1.0f * scale);\n'
                '    dl->AddText(font, size, ImVec2(p.x + pad_x, p.y + pad_y), IM_COL32(235, 232, 220, (int)(235.0f * a)), label);\n'
                '}',
            ),
            (
                '    ImGui::TextColored(ImVec4(0.93f, 0.76f, 0.33f, 1), "%s", menu_text(UI_MENU_TITLE));\n'
                '    // the port version and the game update, right-aligned on the title line: what a bug report needs first\n'
                '    char game[16], version[96];\n'
                '    snprintf(game, sizeof game, "%d.%d.%d", rt_game_version / 100, rt_game_version / 10 % 10, rt_game_version % 10);\n'
                '    snprintf(version, sizeof version, menu_text(UI_MENU_VERSION), rt_port_version, game);\n'
                '    ImGui::SameLine(ImGui::GetWindowWidth() - ImGui::GetStyle().WindowPadding.x - ImGui::CalcTextSize(version).x);\n'
                '    ImGui::TextDisabled("%s", version);',
                '    ImGui::TextColored(ImVec4(0.92f, 0.77f, 0.33f, 1.0f), "totk-ps5-recomp");\n'
                '    const char *gh = "github.com/Cloudiny";\n'
                '    ImGui::SameLine(ImGui::GetWindowWidth() - ImGui::GetStyle().WindowPadding.x - ImGui::CalcTextSize(gh).x);\n'
                '    ImGui::TextColored(ImVec4(0.16f, 0.91f, 0.69f, 0.90f), "%s", gh);',
            ),
            (
                '            bool badge = k == TAB_GAME && u.phase == updates::Available;\n'
                '            snprintf(label, sizeof label, "  %s%s  ###tab%d", menu_text(kTabNames[k]), badge ? "   " : "", k);',
                '            bool badge = false;\n'
                '            snprintf(label, sizeof label, "  %s  ###tab%d", ps5_tab_label(k), k);',
            ),
            (
                '            switch (k) {\n'
                '            case TAB_SCREEN: tab_screen(scale); break;\n'
                '            case TAB_GAME: tab_game(scale, u); break;\n'
                '            case TAB_MODS: tab_mods(scale); break;\n'
                '            case TAB_SOUND: tab_sound(scale); break;\n'
                '            case TAB_CONTROLS: tab_controls(scale); break;\n'
                '            case TAB_AMIIBO: tab_amiibo(scale); break;\n'
                '            case TAB_CHEATS:\n'
                '                if (tab_cheats(scale)) {\n'
                '                    restart_rebuild = true;\n'
                '                    ImGui::OpenPopup("##restart_confirm");\n'
                '                }\n'
                '                restart_confirm();\n'
                '                break;\n'
                '            case TAB_ADVANCED: tab_advanced(scale); break;\n'
                '            }',
                '            switch (k) {\n'
                '            case TAB_SCREEN: tab_ps5_video(scale); break;\n'
                '            case TAB_CONTROLS: tab_ps5_audio_input(scale); break;\n'
                '            case TAB_MODS: tab_mods(scale); break;\n'
                '            case TAB_TROPHIES: tab_trophies(scale); break;\n'
                '            }',
            ),
            (
                '    const char *cont = menu_text(UI_MENU_CONTINUE), *restart = menu_text(UI_MENU_RESTART_YES), *quit = menu_text(UI_MENU_QUIT);\n'
                '    float labels = ImGui::CalcTextSize(cont).x + ImGui::CalcTextSize(restart).x + ImGui::CalcTextSize(quit).x;\n'
                '    float avail = ImGui::GetContentRegionAvail().x - st.ItemSpacing.x * 2;\n'
                '    float pad = fminf(st.FramePadding.x * 4, fmaxf(0, (avail - labels) / 3));\n'
                '    ImGui::SetCursorPosX(ImGui::GetCursorPosX() + fmaxf(0, avail - labels - pad * 3));\n'
                '    if (ImGui::Button(cont, ImVec2(ImGui::CalcTextSize(cont).x + pad, 0))) set_open(0);\n'
                '    ImGui::SameLine();\n'
                '    if (ImGui::Button(restart, ImVec2(ImGui::CalcTextSize(restart).x + pad, 0))) {\n'
                '        restart_rebuild = false;\n'
                '        ImGui::OpenPopup("##footer_restart");\n'
                '    }\n'
                '    ImGui::SameLine();\n'
                '    if (ImGui::Button(quit, ImVec2(ImGui::CalcTextSize(quit).x + pad, 0))) gfx_window_request_close();\n'
                '    restart_confirm(true);',
                '    const char *cont = menu_text(UI_MENU_CONTINUE);\n'
                '    ImGui::TextDisabled("L1/R1: Tabs   |   L3+R3: FPS HUD");\n'
                '    float bw = ImGui::CalcTextSize(cont).x + st.FramePadding.x * 4;\n'
                '    ImGui::SameLine(ImGui::GetWindowWidth() - st.WindowPadding.x - bw);\n'
                '    if (ImGui::Button(cont, ImVec2(bw, 0))) set_open(0);',
            ),
            (
                '            double drawn = g_perf_frames * 1e9 / g_perf_win_ns;\n'
                '            if (g_shown_fps > 0) snprintf(g_perf_text, sizeof g_perf_text, menu_text(UI_PERF_LINE_FPS_GEN), drawn, g_shown_fps);\n'
                '            else snprintf(g_perf_text, sizeof g_perf_text, menu_text(UI_PERF_LINE_FPS), drawn);',
                '            double drawn = g_perf_frames * 1e9 / g_perf_win_ns;\n'
                '            g_ps5_fps = (float)drawn;\n'
                '            g_ps5_ms = drawn > 0.1 ? (float)(1000.0 / drawn) : 0.0f;\n'
                '            snprintf(g_perf_text, sizeof g_perf_text, "%.0f FPS", drawn);',
            ),
            (
                'static void perf_draw(const MenuTarget *t, float scale) {\n'
                '    if (g_perf_mode == 2) return perf_full_draw(t, scale);\n'
                '    float w = (float)t->width;\n'
                '    if (!g_perf_mode || !g_perf_text[0]) return;\n'
                '    // with the menu open: under its window, over the dimming layout_menu drew before\n'
                '    ImDrawList *dl = g_open.load(std::memory_order_relaxed) ? ImGui::GetBackgroundDrawList() : ImGui::GetForegroundDrawList();\n'
                '    ImVec2 sz = ImGui::CalcTextSize(g_perf_text);\n'
                '    float pad = 6 * scale;\n'
                '    ImVec2 p(w - 12 * scale - sz.x - pad * 2, 12 * scale);   // the top right corner: the game\'s HUD leaves it empty\n'
                '    dl->AddRectFilled(p, ImVec2(p.x + sz.x + pad * 2, p.y + sz.y + pad * 2), IM_COL32(0, 0, 0, 150), 4 * scale);\n'
                '    dl->AddText(ImVec2(p.x + pad, p.y + pad), IM_COL32(255, 255, 255, 235), g_perf_text);\n'
                '}',
                'static void perf_draw(const MenuTarget *t, float scale) {\n'
                '    int mode = ps5_hud_mode_from_str(cfg_value("TOTK_PS5_HUD_MODE"));\n'
                '    if (mode == 0) return;\n'
                '    if (mode == 3 || g_perf_mode == 2) return ps5_perf_full_draw(t, scale);\n'
                '    if (!g_perf_mode || !g_perf_text[0]) return;\n'
                '    ImDrawList *dl = g_open.load(std::memory_order_relaxed) ? ImGui::GetBackgroundDrawList() : ImGui::GetForegroundDrawList();\n'
                '    ImFont *font = ImGui::GetFont();\n'
                '    /* Tears of the Kingdom Zonai Palette: Zonai Gold (#EBC454), Zonai Emerald (#2AE8B0), Deep Hyrule Slate (#0A1211) */\n'
                '    const ImU32 c_gold = IM_COL32(235, 196, 84, 255);\n'
                '    const ImU32 c_emerald = IM_COL32(42, 232, 176, 255);\n'
                '    const ImU32 c_slate = IM_COL32(10, 18, 17, 228);\n'
                '    const ImU32 c_ivory = IM_COL32(238, 242, 236, 230);\n'
                '    if (mode == 2) {\n'
                '        /* Compact FPS only (DKB-style bold outlined number + emerald FPS tag) */\n'
                '        char num[16];\n'
                '        snprintf(num, sizeof num, "%.0f", g_ps5_fps);\n'
                '        const char *lbl = "FPS";\n'
                '        float big = 28.0f * scale, small = 13.0f * scale, gap = 4.0f * scale;\n'
                '        float o = scale > 1.0f ? scale : 1.0f;\n'
                '        float nw = font->CalcTextSizeA(big, FLT_MAX, 0.0f, num).x;\n'
                '        float lw = font->CalcTextSizeA(small, FLT_MAX, 0.0f, lbl).x;\n'
                '        ImVec2 p = ps5_hud_anchor(t, nw + gap + lw, big, 16.0f * scale);\n'
                '        float ly = p.y + 13.0f * scale;\n'
                '        for (int dy = -1; dy <= 1; dy++) for (int dx = -1; dx <= 1; dx++) if (dx || dy) {\n'
                '            dl->AddText(font, big, ImVec2(p.x + dx * o, p.y + dy * o), IM_COL32(8, 14, 13, 240), num);\n'
                '            dl->AddText(font, small, ImVec2(p.x + nw + gap + dx * o, ly + dy * o), IM_COL32(8, 14, 13, 240), lbl);\n'
                '        }\n'
                '        dl->AddText(font, big, p, c_gold, num);\n'
                '        dl->AddText(font, small, ImVec2(p.x + nw + gap, ly), c_emerald, lbl);\n'
                '        return;\n'
                '    }\n'
                '    /* Standard Zonai Pill (DKB-style): [emerald bar] 60 FPS · 16.6 ms  [1440p / 1440p > 4K FSR] */\n'
                '    float fps_fs = ImGui::GetFontSize() * 0.92f;\n'
                '    float ms_fs = ImGui::GetFontSize() * 0.80f;\n'
                '    float tag_fs = ImGui::GetFontSize() * 0.74f;\n'
                '    char ms_buf[32], res_buf[32];\n'
                '    snprintf(ms_buf, sizeof ms_buf, "  \\xC2\\xB7  %.1f ms", g_ps5_ms);\n'
                '    ps5_res_label(res_buf, sizeof res_buf);\n'
                '    ImVec2 fps_sz = font->CalcTextSizeA(fps_fs, FLT_MAX, 0.0f, g_perf_text);\n'
                '    ImVec2 ms_sz = font->CalcTextSizeA(ms_fs, FLT_MAX, 0.0f, ms_buf);\n'
                '    ImVec2 tag_sz = font->CalcTextSizeA(tag_fs, FLT_MAX, 0.0f, res_buf);\n'
                '    float pad_x = 12.0f * scale, pad_y = 7.0f * scale, accent_w = 3.5f * scale, accent_gap = 9.0f * scale;\n'
                '    float tag_pad_x = 7.0f * scale, tag_gap = 10.0f * scale, tag_w = tag_sz.x + tag_pad_x * 2.0f;\n'
                '    float content_h = fmaxf(fps_sz.y, ms_sz.y);\n'
                '    float bw = pad_x + accent_w + accent_gap + fps_sz.x + ms_sz.x + tag_gap + tag_w + pad_x;\n'
                '    float bh = content_h + pad_y * 2.0f;\n'
                '    ImVec2 p = ps5_hud_anchor(t, bw, bh, 16.0f * scale);\n'
                '    ImVec2 p1(p.x + bw, p.y + bh);\n'
                '    dl->AddRectFilled(p, p1, c_slate, 8.0f * scale);\n'
                '    dl->AddRect(p, p1, IM_COL32(235, 196, 84, 215), 8.0f * scale, 0, 1.3f * scale);\n'
                '    dl->AddRectFilled(ImVec2(p.x + 6.0f * scale, p.y + 5.0f * scale), ImVec2(p.x + 6.0f * scale + accent_w, p1.y - 5.0f * scale), c_emerald, 2.0f * scale);\n'
                '    float x = p.x + pad_x + accent_w + accent_gap * 0.55f;\n'
                '    float fps_y = p.y + (bh - fps_sz.y) * 0.5f;\n'
                '    dl->AddText(font, fps_fs, ImVec2(x + 0.7f * scale, fps_y), c_gold, g_perf_text);\n'
                '    dl->AddText(font, fps_fs, ImVec2(x, fps_y), c_gold, g_perf_text);\n'
                '    x += fps_sz.x;\n'
                '    dl->AddText(font, ms_fs, ImVec2(x, p.y + (bh - ms_sz.y) * 0.5f), c_ivory, ms_buf);\n'
                '    x += ms_sz.x + tag_gap;\n'
                '    float th = tag_sz.y + 4.0f * scale, ty0 = p.y + (bh - th) * 0.5f;\n'
                '    dl->AddRectFilled(ImVec2(x, ty0), ImVec2(x + tag_w, ty0 + th), IM_COL32(16, 36, 32, 240), 4.0f * scale);\n'
                '    dl->AddRect(ImVec2(x, ty0), ImVec2(x + tag_w, ty0 + th), IM_COL32(42, 232, 176, 195), 4.0f * scale, 0, 1.0f * scale);\n'
                '    dl->AddText(font, tag_fs, ImVec2(x + tag_pad_x, ty0 + (th - tag_sz.y) * 0.5f), c_emerald, res_buf);\n'
                '}',
            ),
            (
                '        } else if (!g_perf_mode && !toast_live() && notice_left <= 0) {',
                '        } else if (!g_perf_mode && !toast_live() && notice_left <= 0 && !ps5_trophies_toast_active() && !ps5_boot_toast_active() && !g_ps5_hud_toggle_req.load(std::memory_order_acquire)) {',
            ),
            (
                '    toast_draw(t, scale);\n    ImGui::Render();',
                '    ps5_hud_apply_toggle_if_needed();\n    toast_draw(t, scale);\n    ps5_trophies_draw_banner(t->width, t->height, scale);\n    if (!open) ps5_boot_toast_draw(t->width, t->height, scale);\n    ImGui::Render();',
            ),
        ]
        for old, new in repls:
            if old not in txt:
                raise RuntimeError(f"PS5 menu.cpp override failed: missing {old[:60]!r}")
            txt = txt.replace(old, new, 1)
        dst = override_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(txt, encoding="utf-8")
        return dst
    if rel_posix == "ov_system.c":
        txt = src.read_text(encoding="utf-8")
        old_fn = (
            'const char *ov_shared_font_dir(char *buf, size_t n) {\n'
            '    const char *e = cfg_get("TOTK_SHARED_FONTS");\n'
            '    if (e && *e) snprintf(buf, n, "%s", e);\n'
            '    else {\n'
            '        char exe[PLAT_PATH_MAX], probe[PLAT_PATH_MAX + 40];   // shared-fonts next to totk.exe (tools/package_build.py), else the repo\'s\n'
            '        int len = plat_exe_path(exe, sizeof exe);\n'
            '        char *cut = len && len < sizeof exe ? plat_last_sep(exe) : NULL;\n'
            '        if (cut) *cut = 0;\n'
            '        snprintf(probe, sizeof probe, "%s/shared-fonts/0-standard.bfttf", exe);\n'
            '        if (cut && plat_file_exists(probe)) snprintf(buf, n, "%s/shared-fonts", exe);\n'
            '        else snprintf(buf, n, "%s/../../firmware/shared-fonts", rt_config()->romfs);\n'
            '    }\n'
            '    return buf;\n'
            '}'
        )
        new_fn = (
            'static int ps5_dir_has_shared_fonts(const char *dir) {\n'
            '    static const char *const probes[] = {\n'
            '        "manifest.json", "0-standard.bfttf", "0-standard.ttf", "0-standard.otf",\n'
            '        "nintendo_udsg-r_std_003.bfttf", "FontStandard.ttf",\n'
            '        "1-chinese-simplified.bfttf", "1-chinese-simplified.ttf",\n'
            '    };\n'
            '    char probe[PLAT_PATH_MAX + 64];\n'
            '    for (size_t i = 0; i < sizeof probes / sizeof *probes; i++) {\n'
            '        snprintf(probe, sizeof probe, "%s/%s", dir, probes[i]);\n'
            '        if (plat_file_exists(probe)) return 1;\n'
            '    }\n'
            '    return 0;\n'
            '}\n'
            'const char *ov_shared_font_dir(char *buf, size_t n) {\n'
            '    const char *e = cfg_get("TOTK_SHARED_FONTS");\n'
            '    if (e && *e) snprintf(buf, n, "%s", e);\n'
            '    else {\n'
            '        char exe[PLAT_PATH_MAX], cand[PLAT_PATH_MAX + 32];\n'
            '        int len = plat_exe_path(exe, sizeof exe);\n'
            '        char *cut = len && len < sizeof exe ? plat_last_sep(exe) : NULL;\n'
            '        if (cut) *cut = 0;\n'
            '        snprintf(cand, sizeof cand, "%s/shared-fonts", exe);\n'
            '        if (cut && ps5_dir_has_shared_fonts(cand)) snprintf(buf, n, "%s", cand);\n'
            '        else snprintf(buf, n, "%s/../../firmware/shared-fonts", rt_config()->romfs);\n'
            '    }\n'
            '    return buf;\n'
            '}\n'
            'static int ps5_manifest_font_file(const char *dir, int64_t t, char *out, size_t cap) {\n'
            '    char mpath[PLAT_PATH_MAX + 32];\n'
            '    snprintf(mpath, sizeof mpath, "%s/manifest.json", dir);\n'
            '    uint64_t msz = 0;\n'
            '    uint8_t *mdata = plat_file_read(mpath, &msz);\n'
            '    if (!mdata || msz == 0 || msz > (1 << 20)) { free(mdata); return 0; }\n'
            '    char *txt = (char *)malloc((size_t)msz + 1);\n'
            '    if (!txt) { free(mdata); return 0; }\n'
            '    memcpy(txt, mdata, (size_t)msz); txt[msz] = 0; free(mdata);\n'
            '    int found = 0;\n'
            '    const char *p = txt;\n'
            '    while ((p = strchr(p, \'{\')) != NULL) {\n'
            '        const char *end = strchr(p, \'}\');\n'
            '        if (!end) break;\n'
            '        const char *tk = strstr(p, "\\"type\\"");\n'
            '        if (!tk || tk > end) tk = strstr(p, "\\"id\\"");\n'
            '        if (tk && tk < end) {\n'
            '            const char *colon = strchr(tk, \':\');\n'
            '            if (colon && colon < end) {\n'
            '                char *ep = NULL;\n'
            '                long tv = strtol(colon + 1, &ep, 10);\n'
            '                if (ep && ep != colon + 1 && tv == (long)t) {\n'
            '                    static const char *const keys[] = {"\\"path\\"", "\\"filename\\"", "\\"file\\""};\n'
            '                    for (size_t ki = 0; ki < sizeof keys / sizeof *keys; ki++) {\n'
            '                        const char *fk = strstr(p, keys[ki]);\n'
            '                        if (!fk || fk > end) continue;\n'
            '                        const char *fc = strchr(fk + strlen(keys[ki]), \':\');\n'
            '                        if (!fc || fc > end) continue;\n'
            '                        const char *q1 = strchr(fc, \'"\');\n'
            '                        if (!q1 || q1 >= end) continue;\n'
            '                        const char *q2 = strchr(q1 + 1, \'"\');\n'
            '                        if (!q2 || q2 > end) continue;\n'
            '                        size_t flen = (size_t)(q2 - (q1 + 1));\n'
            '                        if (flen > 0 && flen < 256) {\n'
            '                            char fname[256];\n'
            '                            memcpy(fname, q1 + 1, flen); fname[flen] = 0;\n'
            '                            if (fname[0] == \'/\') snprintf(out, cap, "%s", fname);\n'
            '                            else snprintf(out, cap, "%s/%s", dir, fname);\n'
            '                            if (plat_file_exists(out)) { found = 1; break; }\n'
            '                        }\n'
            '                    }\n'
            '                    if (found) break;\n'
            '                }\n'
            '            }\n'
            '        }\n'
            '        p = end + 1;\n'
            '    }\n'
            '    free(txt);\n'
            '    return found;\n'
            '}\n'
            'static int ps5_resolve_shared_font_path(const char *dir, int64_t t, char *out, size_t cap) {\n'
            '    static const char *const cands[SHARED_FONT_TYPES][6] = {\n'
            '        {"0-standard.bfttf", "0-standard.ttf", "0-standard.otf", "nintendo_udsg-r_std_003.bfttf", "FontStandard.ttf", NULL},\n'
            '        {"1-chinese-simplified.bfttf", "1-chinese-simplified.ttf", "1-chinese-simplified.otf", "nintendo_udsg-r_org_zh-cn_003.bfttf", "FontChineseSimplified.ttf", NULL},\n'
            '        {"2-chinese-simplified-extension.bfttf", "2-chinese-simplified-extension.ttf", "2-chinese-simplified-extension.otf", "nintendo_udsg-r_ext_zh-cn_003.bfttf", "FontExtendedChineseSimplified.ttf", NULL},\n'
            '        {"3-chinese-traditional.bfttf", "3-chinese-traditional.ttf", "3-chinese-traditional.otf", "nintendo_udjxh-db_zh-tw_003.bfttf", "FontChineseTraditional.ttf", NULL},\n'
            '        {"4-korean.bfttf", "4-korean.ttf", "4-korean.otf", "nintendo_udsg-r_ko_003.bfttf", "FontKorean.ttf", NULL},\n'
            '        {"5-nintendo-extension.bfttf", "5-nintendo-extension.ttf", "5-nintendo-extension.otf", "nintendo_ext_003.bfttf", "FontNintendoExtended.ttf", NULL},\n'
            '    };\n'
            '    if (ps5_manifest_font_file(dir, t, out, cap)) return 1;\n'
            '    for (int i = 0; cands[t][i]; i++) {\n'
            '        snprintf(out, cap, "%s/%s", dir, cands[t][i]);\n'
            '        if (plat_file_exists(out)) return 1;\n'
            '    }\n'
            '    snprintf(out, cap, "%s/%s", dir, font_files[t]);\n'
            '    return 0;\n'
            '}'
        )
        old_load = (
            '        char dir[PLAT_PATH_MAX], path[PLAT_PATH_MAX + 64], lr[96];\n'
            '        snprintf(path, sizeof path, "%s/%s", ov_shared_font_dir(dir, sizeof dir), font_files[t]);\n'
            '        FILE *f = fopen(path, "rb");\n'
            '        if (!f)\n'
            '            rt_fatal("nn::pl::%s(%lld) from %s: no shared font %s (needed for Chinese and Korean text); run "\n'
            '                     "tools/extract_fonts.py --firmware <firmware NCA dir> or set TOTK_SHARED_FONTS", fn, (long long)t,\n'
            '                     caller(c, lr, sizeof lr), path);\n'
            '        plat_fseek64(f, 0, SEEK_END);\n'
            '        int64_t len = plat_ftell64(f);\n'
            '        plat_fseek64(f, 0, SEEK_SET);\n'
            '        if (len < 12 || len > (64 << 20)) rt_fatal("nn::pl: shared font %s: size %lld", path, (long long)len);\n'
            '        uint8_t *p = mem_kernel_alloc((uint64_t)len, 16);\n'
            '        size_t got = fread(p, 1, (size_t)len, f);\n'
            '        fclose(f);\n'
            '        uint64_t size = got == (size_t)len ? ov_bfttf_size(p, (uint64_t)len) : 0;\n'
            '        if (!size) rt_fatal("nn::pl: shared font %s is not a BFTTF font", path);\n'
            '        // Decode the font in place; the words are big-endian, so byte i of each word takes key byte i.\n'
            '        uint32_t key = be32(p) ^ BFTTF_MAGIC;\n'
            '        for (int64_t i = 8; i < len; i++) p[i] ^= (uint8_t)(key >> (24 - 8 * (i & 3)));\n'
            '        if (memcmp(p + 8, "\\0\\1\\0\\0", 4) && memcmp(p + 8, "OTTO", 4))\n'
            '            rt_fatal("nn::pl: shared font %s is not an sfnt font after decoding", path);\n'
            '        fonts.size[t] = size;'
        )
        new_load = (
            '        char dir[PLAT_PATH_MAX], path[PLAT_PATH_MAX + 64], lr[96];\n'
            '        ov_shared_font_dir(dir, sizeof dir);\n'
            '        ps5_resolve_shared_font_path(dir, t, path, sizeof path);\n'
            '        FILE *f = fopen(path, "rb");\n'
            '        if (!f)\n'
            '            rt_fatal("nn::pl::%s(%lld) from %s: no shared font in %s (tried manifest.json and %s; needed for Chinese/Korean text) — place Switch shared fonts in /data/totk-ps5/shared-fonts/ or set shared_fonts in totk.ini", fn, (long long)t,\n'
            '                     caller(c, lr, sizeof lr), dir, path);\n'
            '        plat_fseek64(f, 0, SEEK_END);\n'
            '        int64_t len = plat_ftell64(f);\n'
            '        plat_fseek64(f, 0, SEEK_SET);\n'
            '        if (len < 12 || len > (64 << 20)) rt_fatal("nn::pl: shared font %s: size %lld", path, (long long)len);\n'
            '        uint8_t hdr[12] = {0};\n'
            '        if (fread(hdr, 1, 12, f) != 12) { fclose(f); rt_fatal("nn::pl: short read on %s", path); }\n'
            '        plat_fseek64(f, 0, SEEK_SET);\n'
            '        int is_plain_sfnt = (!memcmp(hdr, "\\0\\1\\0\\0", 4) || !memcmp(hdr, "OTTO", 4) || !memcmp(hdr, "true", 4));\n'
            '        uint8_t *p = NULL;\n'
            '        uint64_t size = 0;\n'
            '        if (is_plain_sfnt) {\n'
            '            p = mem_kernel_alloc((uint64_t)len + 8, 16);\n'
            '            memset(p, 0, 8);\n'
            '            size_t got = fread(p + 8, 1, (size_t)len, f);\n'
            '            fclose(f);\n'
            '            if (got != (size_t)len) rt_fatal("nn::pl: short read on %s", path);\n'
            '            size = (uint64_t)len;\n'
            '        } else {\n'
            '            p = mem_kernel_alloc((uint64_t)len, 16);\n'
            '            size_t got = fread(p, 1, (size_t)len, f);\n'
            '            fclose(f);\n'
            '            size = got == (size_t)len ? ov_bfttf_size(p, (uint64_t)len) : 0;\n'
            '            if (!size) rt_fatal("nn::pl: shared font %s is neither a valid BFTTF nor an sfnt TTF/OTF font", path);\n'
            '            uint32_t key = be32(p) ^ BFTTF_MAGIC;\n'
            '            for (int64_t i = 8; i < len; i++) p[i] ^= (uint8_t)(key >> (24 - 8 * (i & 3)));\n'
            '            if (memcmp(p + 8, "\\0\\1\\0\\0", 4) && memcmp(p + 8, "OTTO", 4))\n'
            '                rt_fatal("nn::pl: shared font %s is not an sfnt font after decoding", path);\n'
            '        }\n'
            '        fonts.size[t] = size;'
        )
        for old, new in ((old_fn, new_fn), (old_load, new_load)):
            if old not in txt:
                raise RuntimeError(f"PS5 ov_system.c override failed: missing {old[:60]!r}")
            txt = txt.replace(old, new, 1)
        dst = override_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(txt, encoding="utf-8")
        return dst
    if rel_posix == "fs_host.c":
        txt = src.read_text(encoding="utf-8")
        repls = [
            (
                '#include "host.h"',
                '#include "host.h"\nextern void ps5_trophies_scan_save(const char *save_root) __attribute__((weak));',
            ),
            (
                '    rt_log("host save storage: %s", save_root);\n    return;',
                '    rt_log("host save storage: %s", save_root);\n    if (ps5_trophies_scan_save) ps5_trophies_scan_save(save_root);\n    return;',
            ),
            (
                '    rt_log("fs commit save: %d files, %d changed (%.1f MiB written), %d unchanged linked, in %.0f ms%s", nfiles,\n'
                '           nfiles - linked, bytes / 1048576.0, linked, (plat_now_ns() - t0) / 1e6, waits ? "; waits in save-tx" : "");\n'
                '    return 0;',
                '    rt_log("fs commit save: %d files, %d changed (%.1f MiB written), %d unchanged linked, in %.0f ms%s", nfiles,\n'
                '           nfiles - linked, bytes / 1048576.0, linked, (plat_now_ns() - t0) / 1e6, waits ? "; waits in save-tx" : "");\n'
                '    if (ps5_trophies_scan_save) ps5_trophies_scan_save(save_root);\n'
                '    return 0;',
            ),
        ]
        for old, new in repls:
            if old not in txt:
                raise RuntimeError(f"PS5 fs_host.c override failed: missing {old[:60]!r}")
            txt = txt.replace(old, new, 1)
        dst = override_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(txt, encoding="utf-8")
        return dst
    if rel_posix == "third_party/FidelityFX/sdk/src/backends/vk/ffx_vk.cpp":
        txt = src.read_text(encoding="utf-8")
        old_conv = (
            "void ConvertUTF8ToUTF16(const char* inputName, wchar_t* outputBuffer, size_t outputLen)\n"
            "{\n"
            "    memset(outputBuffer, 0, outputLen * sizeof(wchar_t));\n"
            "    std::wstring_convert<std::codecvt_utf8<wchar_t>, wchar_t> converter;\n"
            "    wcscpy_s(outputBuffer, outputLen, converter.from_bytes(inputName).c_str());\n"
            "}\n"
            "void ConvertUTF16ToUTF8(const wchar_t* inputName, char* outputBuffer, size_t outputLen)\n"
            "{\n"
            "    memset(outputBuffer, 0, outputLen * sizeof(char));\n"
            "    std::wstring_convert<std::codecvt_utf8<wchar_t>, wchar_t> converter;\n"
            "    strcpy_s(outputBuffer, outputLen, converter.to_bytes(inputName).c_str());\n"
            "}"
        )
        new_conv = (
            "/* PS5 fix: x86_64-sie-ps5 has 2-byte wchar_t, while ps5-kit libc++.a compiled\n"
            " * std::codecvt_utf8<wchar_t> with 4-byte ucs4_to_utf8/utf8_to_ucs4, which throws\n"
            " * std::range_error -> std::terminate() -> SIGABRT on UTF-16 input and corrupts\n"
            " * CreatePipelineVK binding names. Use simple exception-free 2-byte conversion. */\n"
            "void ConvertUTF8ToUTF16(const char* inputName, wchar_t* outputBuffer, size_t outputLen)\n"
            "{\n"
            "    if (!outputBuffer || outputLen == 0) return;\n"
            "    memset(outputBuffer, 0, outputLen * sizeof(wchar_t));\n"
            "    if (!inputName) return;\n"
            "    size_t i = 0;\n"
            "    for (; i + 1 < outputLen && inputName[i]; ++i)\n"
            "        outputBuffer[i] = (wchar_t)(unsigned char)inputName[i];\n"
            "    outputBuffer[i] = 0;\n"
            "}\n"
            "void ConvertUTF16ToUTF8(const wchar_t* inputName, char* outputBuffer, size_t outputLen)\n"
            "{\n"
            "    if (!outputBuffer || outputLen == 0) return;\n"
            "    memset(outputBuffer, 0, outputLen * sizeof(char));\n"
            "    if (!inputName) return;\n"
            "    size_t i = 0;\n"
            "    for (; i + 1 < outputLen && inputName[i]; ++i)\n"
            "        outputBuffer[i] = (inputName[i] < 0x80) ? (char)inputName[i] : '?';\n"
            "    outputBuffer[i] = 0;\n"
            "}"
        )
        if old_conv not in txt:
            raise RuntimeError("PS5 ffx_vk.cpp override failed: ConvertUTF8ToUTF16/ConvertUTF16ToUTF8 not found")
        txt = txt.replace(old_conv, new_conv, 1)
        dst = override_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(txt, encoding="utf-8")
        return dst
    if rel_posix == "gfx_shader.c":
        txt = src.read_text(encoding="utf-8")
        old_tx = '    if (look && (s = disk_load(look, look_iid))) return plat_inc64(&n_hits), mem_insert(s);\n\n    uint64_t skip = stage == GFX_STAGE_CS ? 0 : CODE_SKIP;'
        new_tx = (
            '    if (look && (s = disk_load(look, look_iid))) return plat_inc64(&n_hits), mem_insert(s);\n'
            '    /* PS5 port: no runtime totk_xlate binary exists on console. Avoid writing/deleting\n'
            '     * temp .code files and spamming rt_log on rare cache misses (e.g. unseen mvprev variants). */\n'
            '    if (!xlate_exe[0]) {\n'
            '        static volatile int32_t ps5_no_xlate_log;\n'
            '        if (plat_inc32(&ps5_no_xlate_log) <= 5)\n'
            '            rt_log("gfx_shader: PS5 cache miss (no runtime translator); suppressing further miss logs");\n'
            '        return NULL;\n'
            '    }\n\n'
            '    uint64_t skip = stage == GFX_STAGE_CS ? 0 : CODE_SKIP;'
        )
        if old_tx not in txt:
            raise RuntimeError("PS5 gfx_shader.c override failed: translate_one anchor not found")
        txt = txt.replace(old_tx, new_tx, 1)
        dst = override_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(txt, encoding="utf-8")
        return dst
    if rel_posix == "gfx_present.c":
        txt = src.read_text(encoding="utf-8")
        old_sc = (
            '    vk_queue_lock();\n'
            '    vkDeviceWaitIdle(c->device);\n'
            '    VkSwapchainKHR old = g_sc;\n'
            '    VkSwapchainLatencyCreateInfoNV sci = {\n'
            '        .sType = VK_STRUCTURE_TYPE_SWAPCHAIN_LATENCY_CREATE_INFO_NV,\n'
            '        .latencyModeEnable = VK_TRUE\n'
            '    };\n'
            '    VkSwapchainCreateInfoKHR ci = {\n'
            '        .sType = VK_STRUCTURE_TYPE_SWAPCHAIN_CREATE_INFO_KHR,\n'
            '        .pNext = (c->has_nv_reflex) ? &sci : NULL,\n'
            '        .surface = g_surface, .minImageCount = count,\n'
            '        .imageFormat = sf.format, .imageColorSpace = sf.colorSpace, .imageExtent = ext, .imageArrayLayers = 1,\n'
            '        .imageUsage = VK_IMAGE_USAGE_TRANSFER_DST_BIT | VK_IMAGE_USAGE_TRANSFER_SRC_BIT |\n'
            '                      VK_IMAGE_USAGE_COLOR_ATTACHMENT_BIT,   // every surface supports it (the menu overlay draws into it)\n'
            '        .imageSharingMode = VK_SHARING_MODE_EXCLUSIVE, .preTransform = caps.currentTransform,\n'
            '        .compositeAlpha = VK_COMPOSITE_ALPHA_OPAQUE_BIT_KHR, .presentMode = pick_present_mode(c->phys), .clipped = VK_TRUE,\n'
            '        .oldSwapchain = old};\n'
            '    VkSwapchainKHR replacement = VK_NULL_HANDLE;\n'
            '    VkResult r = vkCreateSwapchainKHR(c->device, &ci, NULL, &replacement);\n'
            '    if (r != VK_SUCCESS) {\n'
            '        rt_log("gfx: vkCreateSwapchainKHR failed (%d)", (int)r);\n'
            '        // old was retired by this call. Drop it and retry with oldSwapchain = NULL at the next present, rather\n'
            '        // than acquiring its released images or passing the retired handle into another create.\n'
            '        destroy_swapchain_locked(c);\n'
            '        vk_queue_unlock();\n'
            '        return 0;\n'
            '    }\n'
            '    destroy_swapchain_locked(c);'
        )
        new_sc = (
            '    vk_queue_lock();\n'
            '    vkDeviceWaitIdle(c->device);\n'
            '    destroy_swapchain_locked(c);\n'
            '    VkSwapchainLatencyCreateInfoNV sci = {\n'
            '        .sType = VK_STRUCTURE_TYPE_SWAPCHAIN_LATENCY_CREATE_INFO_NV,\n'
            '        .latencyModeEnable = VK_TRUE\n'
            '    };\n'
            '    VkSwapchainCreateInfoKHR ci = {\n'
            '        .sType = VK_STRUCTURE_TYPE_SWAPCHAIN_CREATE_INFO_KHR,\n'
            '        .pNext = (c->has_nv_reflex) ? &sci : NULL,\n'
            '        .surface = g_surface, .minImageCount = count,\n'
            '        .imageFormat = sf.format, .imageColorSpace = sf.colorSpace, .imageExtent = ext, .imageArrayLayers = 1,\n'
            '        .imageUsage = VK_IMAGE_USAGE_TRANSFER_DST_BIT | VK_IMAGE_USAGE_TRANSFER_SRC_BIT |\n'
            '                      VK_IMAGE_USAGE_COLOR_ATTACHMENT_BIT,   // every surface supports it (the menu overlay draws into it)\n'
            '        .imageSharingMode = VK_SHARING_MODE_EXCLUSIVE, .preTransform = caps.currentTransform,\n'
            '        .compositeAlpha = VK_COMPOSITE_ALPHA_OPAQUE_BIT_KHR, .presentMode = pick_present_mode(c->phys), .clipped = VK_TRUE,\n'
            '        .oldSwapchain = VK_NULL_HANDLE};\n'
            '    VkSwapchainKHR replacement = VK_NULL_HANDLE;\n'
            '    VkResult r = vkCreateSwapchainKHR(c->device, &ci, NULL, &replacement);\n'
            '    if (r != VK_SUCCESS) {\n'
            '        rt_log("gfx: vkCreateSwapchainKHR failed (%d)", (int)r);\n'
            '        vk_queue_unlock();\n'
            '        return 0;\n'
            '    }'
        )
        if old_sc not in txt:
            raise RuntimeError("PS5 gfx_present.c override failed: build_swapchain block not found")
        txt = txt.replace(old_sc, new_sc, 1)
        dst = override_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(txt, encoding="utf-8")
        return dst
    if rel_posix == "vk_fg.cpp":
        txt = src.read_text(encoding="utf-8")
        repls = [
            (
                '    void *p = aligned_alloc(256, n);',
                '    void *p = nullptr;\n    if (posix_memalign(&p, 256, n) != 0) p = nullptr;',
            ),
            (
                '        vk_present_drain();\n        vk_queue_lock();',
                '        vk_present_drain();\n        rec_drain();\n        vk_queue_lock();',
            ),
            (
                '        VkCtx *c = vk_ctx();\n'
                '        vk_queue_lock();\n'
                '        vkDeviceWaitIdle(c->device);\n'
                '        vk_queue_unlock();\n'
                '        sdk_destroy();',
                '        VkCtx *c = vk_ctx();\n'
                '        if (g.live) vk_present_drain();\n'
                '        rec_drain();\n'
                '        vk_queue_lock();\n'
                '        vkDeviceWaitIdle(c->device);\n'
                '        vk_queue_unlock();\n'
                '        g.show_out = g.show_hl = g.show_win = VK_NULL_HANDLE;\n'
                '        sdk_destroy();',
            ),
        ]
        for old, new in repls:
            if old not in txt:
                raise RuntimeError(f"PS5 vk_fg.cpp override failed: missing {old[:60]!r}")
            txt = txt.replace(old, new, 1)
        dst = override_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(txt, encoding="utf-8")
        return dst
    if rel_posix == "vk_fsr3.cpp":
        txt = src.read_text(encoding="utf-8")
        old_alloc = '    void *p = aligned_alloc(256, n);'
        new_alloc = '    void *p = nullptr;\n    if (posix_memalign(&p, 256, n) != 0) p = nullptr;'
        if old_alloc not in txt:
            raise RuntimeError("PS5 vk_fsr3.cpp override failed: aligned_alloc not found")
        txt = txt.replace(old_alloc, new_alloc, 1)
        dst = override_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(txt, encoding="utf-8")
        return dst
    if rel_posix == "vk_astc.c":
        txt = src.read_text(encoding="utf-8")
        old_inc = '#include "astc_decode_spv.h"'
        new_inc = '#include "ps5_astc_decode_spv.h"'
        if old_inc not in txt:
            raise RuntimeError("PS5 vk_astc.c override failed: astc_decode_spv.h include not found")
        txt = txt.replace(old_inc, new_inc, 1)
        dst = override_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(txt, encoding="utf-8")
        return dst
    if rel_posix == "vk_pipeline.c":
        txt = src.read_text(encoding="utf-8")
        repls = [
            (
                '#include "tex.h"',
                '#include "tex.h"\n#include "prepare_threads.h"\n#include "spirv_radv_mesh_nwg.h"',
            ),
            (
                '    uint64_t demoted_n = 0;\n'
                '    uint32_t *demoted = spirv_demote(w, words, &demoted_n);\n'
                '    if (demoted) free(fixed), fixed = demoted, w = demoted, words = demoted_n;',
                '    uint64_t demoted_n = 0;\n'
                '    uint32_t *demoted = spirv_demote(w, words, &demoted_n);\n'
                '    if (demoted) free(fixed), fixed = demoted, w = demoted, words = demoted_n;\n'
                '    /* RADV < 26.2.5 MeshEXT NumWorkgroups liveness guard (PS5 ships Mesa RADV 26.2.0; Longshot #2338). */\n'
                '    if (vk_caps.mesa && vk_caps.amd) {\n'
                '        VkCtx *vc = vk_ctx();\n'
                '        if (vc && vc->props.driverVersion < VK_MAKE_VERSION(26, 2, 5)) {\n'
                '            uint64_t nwg_n = 0;\n'
                '            uint32_t *nwg = spirv_radv_keep_num_workgroups(w, words, &nwg_n);\n'
                '            if (nwg) free(fixed), fixed = nwg, w = nwg, words = nwg_n;\n'
                '        }\n'
                '    }',
            ),
            (
                '    int cpus = (int)plat_cpu_usable(), k = 0, max_t = vk_caps.intel_igpu_win ? 4 : JR_SLOTS;',
                '    const char *pt_env = cfg_get("TOTK_PREPARE_THREADS");\n'
                '    if (!pt_env || !*pt_env) pt_env = cfg_get("PS5_PREPARE_THREADS");\n'
                '    int cpus = ps5_prepare_threads((int)plat_cpu_usable(), pt_env && *pt_env ? atoi(pt_env) : 0), k = 0, max_t = vk_caps.intel_igpu_win ? 4 : JR_SLOTS;',
            ),
            (
                '    int cpus = (int)plat_cpu_usable();\n'
                '    const char *pe = cfg_get("TOTK_PREWARM_XLATE");',
                '    const char *pt_env = cfg_get("TOTK_PREPARE_THREADS");\n'
                '    if (!pt_env || !*pt_env) pt_env = cfg_get("PS5_PREPARE_THREADS");\n'
                '    int cpus = ps5_prepare_threads((int)plat_cpu_usable(), pt_env && *pt_env ? atoi(pt_env) : 0);\n'
                '    const char *pe = cfg_get("TOTK_PREWARM_XLATE");',
            ),
        ]
        for old, new in repls:
            if old not in txt:
                raise RuntimeError(f"PS5 vk_pipeline.c override failed: missing anchor {old[:60]!r}")
            txt = txt.replace(old, new, 1)
        dst = override_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(txt, encoding="utf-8")
        return dst
    if rel_posix == "ov_movie.c":
        txt = src.read_text(encoding="utf-8")
        repls = [
            (
                "static volatile int32_t g_count;                // live host decoders: movie_tick returns at once when 0",
                "static volatile int32_t g_count;                // live host decoders: movie_tick returns at once when 0\n"
                "extern void vk_sampler_bump_gen(void) __attribute__((weak));\n"
                "int ps5_movie_active(void) { return __atomic_load_n(&g_count, __ATOMIC_RELAXED) > 0; }",
            ),
            (
                "    plat_inc32(&g_count);",
                "    if (plat_inc32(&g_count) == 1 && vk_sampler_bump_gen) vk_sampler_bump_gen();",
            ),
            (
                "            plat_dec32(&g_count);",
                "            if (plat_dec32(&g_count) == 0 && vk_sampler_bump_gen) vk_sampler_bump_gen();",
            ),
        ]
        for old, new in repls:
            if old not in txt:
                raise RuntimeError(f"PS5 ov_movie.c override failed: missing {old[:60]!r}")
            txt = txt.replace(old, new, 1)
        dst = override_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(txt, encoding="utf-8")
        return dst
    if rel_posix == "vk_texture.c":
        txt = src.read_text(encoding="utf-8")
        repls = [
            (
                "uint32_t vk_sampler_gen(void) { return __atomic_load_n(&samp_gen, __ATOMIC_RELAXED); }",
                "uint32_t vk_sampler_gen(void) { return __atomic_load_n(&samp_gen, __ATOMIC_ACQUIRE); }",
            ),
            (
                "    sslots[id].used = 1;\n    samp_gen++;",
                "    sslots[id].used = 1;\n    __atomic_add_fetch(&samp_gen, 1, __ATOMIC_RELEASE);",
            ),
            (
                "        for (int i = 0; i < nsslots; i++) sslots[i].s = sslots[i].sp = VK_NULL_HANDLE;   // looked up again (the key moves)\n"
                "        samp_gen++;",
                "        for (int i = 0; i < nsslots; i++) sslots[i].s = sslots[i].sp = VK_NULL_HANDLE;   // looked up again (the key moves)\n"
                "        __atomic_add_fetch(&samp_gen, 1, __ATOMIC_RELEASE);",
            ),
            (
                "        s->sp = sampler_for(c, &k);\n"
                "    }\n"
                "    return s->sp;\n"
                "}",
                "        s->sp = sampler_for(c, &k);\n"
                "    }\n"
                "    return s->sp;\n"
                "}\n"
                "\n"
                "VkSampler vk_sampler_movie_linear_locked(int id) {\n"
                "    VkCtx *c = vk_ctx();\n"
                "    if (!c) return VK_NULL_HANDLE;\n"
                "    samp_par k;\n"
                "    memset(&k, 0, sizeof k);\n"
                "    if (id >= 0 && id < nsslots && sslots[id].used) k = sslots[id].p;\n"
                "    else k.ws = k.wt = k.wr = NVN_WRAP_MODE_CLAMP_TO_EDGE;\n"
                "    k.magf = NVN_MAG_FILTER_LINEAR;\n"
                "    k.minf = NVN_MIN_FILTER_LINEAR;\n"
                "    k.aniso = 1;\n"
                "    k.ws = NVN_WRAP_MODE_CLAMP_TO_EDGE;\n"
                "    k.wt = NVN_WRAP_MODE_CLAMP_TO_EDGE;\n"
                "    return sampler_for(c, &k);\n"
                "}\n"
                "\n"
                "void vk_sampler_bump_gen(void) { __atomic_add_fetch(&samp_gen, 1, __ATOMIC_RELEASE); }",
            ),
        ]
        for old, new in repls:
            if old not in txt:
                raise RuntimeError(f"PS5 vk_texture.c override failed: missing {old[:60]!r}")
            txt = txt.replace(old, new, 1)
        dst = override_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(txt, encoding="utf-8")
        return dst
    if rel_posix == "vk_exec_draw.c":
        txt = src.read_text(encoding="utf-8")
        repls = [
            (
                "static void tex_info_full(VkExec *ex, const GfxShaderRes *r, uint64_t h, int storage, int separate,",
                "extern int ps5_movie_active(void) __attribute__((weak));\n"
                "extern VkSampler vk_sampler_movie_linear_locked(int id);\n"
                "static void tex_info_full(VkExec *ex, const GfxShaderRes *r, uint64_t h, int storage, int separate,",
            ),
            (
                "            samp = point ? vk_sampler_point_by_id_locked(sid) : vk_sampler_by_id_locked(sid);",
                "            int movie_plane = !point && ps5_movie_active && ps5_movie_active() && img && img->levels == 1 && img->layers == 1 &&\n"
                "                              ((img->format == VK_FORMAT_R8_UNORM && img->width == 1920 && img->height == 1080) ||\n"
                "                               (img->format == VK_FORMAT_R8G8_UNORM && img->width == 960 && img->height == 540));\n"
                "            samp = point ? vk_sampler_point_by_id_locked(sid)\n"
                "                 : movie_plane ? vk_sampler_movie_linear_locked(sid)\n"
                "                 : vk_sampler_by_id_locked(sid);",
            ),
        ]
        for old, new in repls:
            if old not in txt:
                raise RuntimeError(f"PS5 vk_exec_draw.c override failed: missing {old[:60]!r}")
            txt = txt.replace(old, new, 1)
        dst = override_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(txt, encoding="utf-8")
        return dst
    if rel_posix == "cfg.c":
        txt = src.read_text(encoding="utf-8")
        repls = [
            (
                '#include "cfg.h"',
                '#include "cfg.h"\nextern const char *ps5_system_lang_code(int for_menu) __attribute__((weak));',
            ),
            (
                '    "ZSTD_CHECK",\n    "ZSTD_NATIVE",',
                '    "PS5_CCX",\n    "PS5_DISPLAY",\n    "PS5_HUD_MODE",\n    "PS5_HUD_POS",\n    "PS5_HZ",\n    "PS5_PREPARE_THREADS",\n    "PS5_WATCHDOG",\n    "ZERO_LOCALS",\n    "ZSTD_CHECK",\n    "ZSTD_NATIVE",',
            ),
            (
                '    {"PERF_OVERLAY", "off", "off|fps|full", LIVE},',
                '    {"PERF_OVERLAY", "fps", "off|fps|full", LIVE},\n    {"PS5_HUD_MODE", "badge", "off|badge|compact|full", LIVE},\n    {"PS5_HUD_POS", "tr", "tl|tc|tr|bl|br", LIVE},',
            ),
            (
                '{"PAD_LAYOUT", "auto", "auto|nintendo|xbox", LIVE}',
                '{"PAD_LAYOUT", "nintendo", "auto|nintendo|xbox", LIVE}',
            ),
            (
                '{"PROMPTS", "live", "nintendo|xbox|playstation|pc|auto|live", RESTART}',
                '{"PROMPTS", "playstation", "nintendo|xbox|playstation|pc|auto|live", RESTART}',
            ),
            (
                '{"ASYNC_PREEMPT", "1", "0|1|2", RESTART},',
                '{"ASYNC_PREEMPT", "2", "0|1|2", RESTART},',
            ),
            (
                '{"REPLAY_ASYNC", "0", "0|1", RESTART},',
                '{"REPLAY_ASYNC", "1", "0|1", RESTART},',
            ),
            (
                '{"REPLAY_WORKERS", "0", "0..16", RESTART},',
                '{"REPLAY_WORKERS", "3", "0..16", RESTART},',
            ),
            (
                '{"CUBEMAP_DIV", "0", "0|1|ab", RESTART},',
                '{"CUBEMAP_DIV", "1", "0|1|ab", RESTART},',
            ),
            (
                '{"WINDOW_SIZE", "1920x1080", NULL, LIVE}',
                '{"WINDOW_SIZE", "2560x1440", NULL, LIVE}',
            ),
            (
                '{"OUTPUT_RES", "1920x1080", NULL, RESTART},',
                '{"OUTPUT_RES", "2560x1440", NULL, RESTART},',
            ),
            (
                '{"RENDER_SCALE", "game", "game|50|67|75|100|125|150|200", RESTART},',
                '{"RENDER_SCALE", "100", "game|50|67|75|100|125|150|200", RESTART},',
            ),
            (
                '{"DYNAMIC_RES", "1", "0|1", LIVE},',
                '{"DYNAMIC_RES", "0", "0|1", LIVE},',
            ),
            (
                '{"SHARPNESS", "80", "0..100", LIVE},',
                '{"SHARPNESS", "35", "0..100", LIVE},',
            ),
            (
                '{"ANISO", "game", "game|2|4|8|16", RESTART},',
                '{"ANISO", "8", "game|2|4|8|16", RESTART},',
            ),
            (
                '{"FRAME_GEN", "off", "off|fsr3", LIVE},',
                '{"FRAME_GEN", "off", "off|fsr3", LIVE},',
            ),
            (
                '    if (v) return v;\n    int p = profile_of();',
                '    if (v) return v;\n'
                '    if (ps5_system_lang_code && !strcasecmp(name + PREFIX_LEN, "LANG")) return ps5_system_lang_code(0);\n'
                '    if (ps5_system_lang_code && !strcasecmp(name + PREFIX_LEN, "MENU_LANG")) return ps5_system_lang_code(1);\n'
                '    int p = profile_of();',
            ),
        ]
        for old, new in repls:
            if old not in txt:
                raise RuntimeError(f"PS5 cfg.c override failed: missing {old}")
            txt = txt.replace(old, new, 1)
        dst = override_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(txt, encoding="utf-8")
        return dst
    return src


def compile_one(
    src: Path, kind: str, clang: str, base_flags: list[str], inc_flags: list[str]
) -> dict:
    rel = src.relative_to(TOTK_RT)
    actual_src = prepare_ps5_override(src, rel)
    obj = PROBE_OBJ_DIR / rel.with_suffix(".o")
    obj.parent.mkdir(parents=True, exist_ok=True)

    cmd = [clang, *base_flags, *inc_flags]
    if src.suffix == ".cpp":
        cmd += ["-std=c++20"]
    if kind == "ffx" or src.name in ("vk_fg.cpp", "vk_fsr3.cpp"):
        ffx = TOTK_RT / "third_party" / "FidelityFX"
        cmd += [
            "-include",
            "ffx_compat.h",
            "-I",
            str(ffx),
            "-I",
            str(ffx / "sdk" / "src" / "shared"),
            "-w",
        ]
    else:
        cmd += ["-Wno-unused-function", "-Wno-unused-variable"]

    if actual_src != src:
        cmd += ["-I", str(src.parent), "-I", str(PROJECT_ROOT / "ps5"), f"--embed-dir={src.parent}"]
    cmd += ["-c", str(actual_src), "-o", str(obj)]
    res = subprocess.run(cmd, capture_output=True, text=True)
    def sanitize(s: str) -> str:
        return s.replace(str(TOTK_ROOT), "<TOTK_UPSTREAM_SRC>").replace(
            str(PROJECT_ROOT), "<PS5_PROJECT_ROOT>"
        )

    first_errors = []
    if res.returncode != 0:
        for line in res.stderr.splitlines():
            if "error:" in line or "fatal error:" in line:
                first_errors.append(sanitize(line.strip()))
                if len(first_errors) >= 3:
                    break
        if not first_errors:
            first_errors = [sanitize(line) for line in res.stderr.strip().splitlines()[-3:]]

    return {
        "file": rel.as_posix(),
        "kind": kind,
        "ok": res.returncode == 0,
        "errors": first_errors,
    }


def main() -> int:
    ensure_generated_headers()
    PROBE_OBJ_DIR.mkdir(parents=True, exist_ok=True)

    kit = KIT_ROOT / "kit"
    clang = str(KIT_ROOT / "tools" / "bin" / "clang")
    info = json.loads((kit / "kit.json").read_text())
    place = lambda s: s.replace("{kit}", str(kit))

    base_flags = [place(f) for f in info["target_flags"]] + [
        "-march=znver2",
        "-O3",
        "-DNDEBUG",
        "-mcx16",
        "-fno-omit-frame-pointer",
        "-fno-strict-aliasing",
        "-DRT_CPU_LEVEL=3",
        # PS5 SIE target rejects preserve_most/preserve_all even though clang __has_attribute(...)==1
        "-Dpreserve_most=noinline",
        "-Dpreserve_all=noinline",
        # Avoid symbol collision with Mesa RADV's internal src/vulkan/runtime/vk_sync.c:vk_sync_finish
        "-Dvk_sync_finish=totk_vk_sync_finish",
        "-ffunction-sections",
        "-fdata-sections",
    ]

    ffx = TOTK_RT / "third_party" / "FidelityFX"
    inc_flags = [
        "-I",
        str(PROJECT_ROOT / "third_party" / "ps5_compat_inc"),
        "-I",
        str(TOTK_RT),
        "-I",
        str(GEN_DIR),
        "-I",
        str(VMA_DIR),
        "-I",
        str(TOTK_RT / "third_party" / "imgui"),
        "-I",
        str(ffx / "sdk" / "include"),
        "-I",
        str(ffx / "sdk" / "src" / "backends" / "shared"),
        "-I",
        str(ffx / "spirv"),
        # Provide Vulkan headers (types) cleanly via host /usr/include/vulkan ONLY via wrapper dir?
        # Let's expose ONLY vulkan/ and vk_video/ in a clean shim include dir so Linux glibc headers never leak!
    ]

    # Create a clean Vulkan-only header dir (symlinks to /usr/include/vulkan & /usr/include/vk_video)
    vk_inc = PROJECT_ROOT / "third_party" / "vk_headers"
    vk_inc.mkdir(parents=True, exist_ok=True)
    for sub in ("vulkan", "vk_video"):
        dst = vk_inc / sub
        src_hdr = Path("/usr/include") / sub
        if src_hdr.exists() and not dst.exists():
            dst.symlink_to(src_hdr)
    # Also symlink zstd.h from system (we link against kit/lib/libzstd.a!)
    for hdr in ("zstd.h", "zstd_errors.h"):
        src_hdr = Path("/usr/include") / hdr
        dst = vk_inc / hdr
        if src_hdr.exists() and not dst.exists():
            dst.symlink_to(src_hdr)
    # Also symlink opus headers if installed on host (we link against kit/obj/opus_*.o!)
    if Path("/usr/include/opus").is_dir() and not (vk_inc / "opus").exists():
        (vk_inc / "opus").symlink_to(Path("/usr/include/opus"))

    inc_flags += ["-isystem", str(vk_inc)]

    sources = collect_sources()
    print(f"[probe] Cross-compiling {len(sources)} TOTK runtime files for x86_64-sie-ps5...")

    results = []
    workers = min(12, os.cpu_count() or 4)
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [
            ex.submit(compile_one, src, kind, clang, base_flags, inc_flags)
            for src, kind in sources
        ]
        for fut in concurrent.futures.as_completed(futs):
            results.append(fut.result())

    results.sort(key=lambda r: r["file"])
    passed = [r for r in results if r["ok"]]
    failed = [r for r in results if not r["ok"]]

    report_json = PROJECT_ROOT / "build" / "compile_probe_ps5.json"
    report_json.parent.mkdir(parents=True, exist_ok=True)
    report_json.write_text(
        json.dumps(
            {
                "total": len(results),
                "passed": len(passed),
                "failed": len(failed),
                "results": results,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    print(f"\n=== PS5 CROSS-COMPILE PROBE RESULT: {len(passed)}/{len(results)} PASSED, {len(failed)} FAILED ===\n")
    for r in failed:
        print(f"FAIL [{r['kind']}] {r['file']}")
        for e in r["errors"]:
            print(f"     {e}")

    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
