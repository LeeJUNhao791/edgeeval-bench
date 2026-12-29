"""Runnable offline demo comparing Q8 clean loops vs Q4_K_M thrashing (FAIL, exit 3) and Q4_K_M tuned (PASS, exit 0)."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
TRANSCRIPT_PATH = ROOT / "docs" / "assets" / "loop-drift-demo-transcript.txt"
GIF_PATH = ROOT / "docs" / "assets" / "loop-drift-demo.gif"


def _sanitize_output(text: str) -> str:
    """Dynamically redact current host user/home/workspace paths without hardcoded literals."""
    result = text
    candidates: list[str] = []
    for raw in (str(ROOT), str(Path.home()), os.path.expanduser("~")):
        if not raw or raw == "~":
            continue
        norm = raw.rstrip("\\/")
        for form in (norm, norm.replace("\\", "/"), norm.replace("/", "\\")):
            if form and form not in candidates:
                candidates.append(form)
    candidates.sort(key=len, reverse=True)
    for item in candidates:
        repl = "<REPO_ROOT>" if item.lower() in {str(ROOT).lower(), str(ROOT).replace("\\", "/").lower()} else "<USER_HOME>"
        result = re.sub(re.escape(item), repl, result, flags=re.IGNORECASE if os.name == "nt" else 0)
    for pat in (
        re.compile(r"(?i)[A-Za-z]:\\Users\\[^\\/\s\"'<>|]+"),
        re.compile(r"(?i)[A-Za-z]:/Users/[^\\/\s\"'<>|]+"),
        re.compile(r"/Users/[^/\s\"'<>|]+"),
        re.compile(r"/home/[^/\s\"'<>|]+"),
    ):
        result = pat.sub("<USER_HOME>", result)
    return result


def run_step(title: str, args: list[str]) -> tuple[int, str, str]:
    cmd_line = "$ python -m edgeeval " + " ".join(args)
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "edgeeval", *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    out = _sanitize_output(proc.stdout or "")
    err = _sanitize_output(proc.stderr or "")
    block_lines = [f"## {title}", cmd_line]
    if out:
        block_lines.append(out.rstrip())
    if err:
        block_lines.append(err.rstrip())
    block_lines.append(f"Exit code: {proc.returncode}")
    return proc.returncode, cmd_line, "\n".join(block_lines)


def _load_mono_font(size: int):
    from PIL import ImageFont

    candidates = [
        "C:/Windows/Fonts/consola.ttf",
        "C:/Windows/Fonts/cour.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf",
    ]
    for path in candidates:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue
    return ImageFont.load_default()


def _line_color(line: str) -> tuple[int, int, int]:
    if line.startswith("$ "):
        return (125, 211, 252)
    if (
        "STATUS: FAIL" in line
        or "Exit code: 3" in line
        or "[LD101]" in line
        or "[LD201]" in line
        or "[LD301]" in line
        or "[LD401]" in line
    ):
        return (248, 113, 113)
    if "STATUS: PASS" in line or "Exit code: 0" in line:
        return (74, 222, 128)
    if line.startswith("EdgeEval-Bench") or line.startswith("## "):
        return (250, 204, 21)
    if line.startswith("Multi-Turn Loop") or line.startswith("Gate Violations") or line.startswith("Flagged Trajectories"):
        return (196, 181, 253)
    if line.startswith("  Metric"):
        return (148, 163, 184)
    return (226, 232, 240)


def _render_terminal_frame(
    title: str,
    badge: str,
    badge_bg: tuple[int, int, int],
    visible_lines: list[str],
    progress_frac: float,
    width: int = 1080,
    height: int = 660,
):
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (width, height), (15, 23, 42))
    draw = ImageDraw.Draw(img)
    font_title = _load_mono_font(16)
    font_body = _load_mono_font(14)
    font_small = _load_mono_font(12)

    draw.rounded_rectangle([14, 14, width - 14, height - 14], radius=12, fill=(11, 18, 32), outline=(51, 65, 85), width=2)
    draw.rounded_rectangle([16, 16, width - 16, 56], radius=10, fill=(30, 41, 59))
    draw.rectangle([16, 44, width - 16, 56], fill=(30, 41, 59))
    for cx, col in ((38, (239, 68, 68)), (58, (245, 158, 11)), (78, (34, 197, 94))):
        draw.ellipse([cx - 6, 30, cx + 6, 42], fill=col)

    draw.text((100, 27), title, font=font_title, fill=(248, 250, 252))

    pill_w = 216
    draw.rounded_rectangle([width - pill_w - 28, 24, width - 28, 48], radius=11, fill=badge_bg)
    draw.text((width - pill_w - 16, 29), badge, font=font_small, fill=(248, 250, 252))

    y = 70
    line_h = 20
    for line in visible_lines[-27:]:
        clipped = line if len(line) <= 122 else line[:119] + "..."
        draw.text((32, y), clipped, font=font_body, fill=_line_color(clipped))
        y += line_h

    draw.line([(26, height - 42), (width - 26, height - 42)], fill=(30, 41, 59), width=1)
    draw.text(
        (32, height - 34),
        "edgeeval-bench v0.6.0 · loop-drift · offline synthetic replay · zero network · Python 3.11+ stdlib",
        font=font_small,
        fill=(148, 163, 184),
    )
    bar_x0, bar_x1 = width - 220, width - 32
    draw.rounded_rectangle([bar_x0, height - 30, bar_x1, height - 22], radius=4, fill=(30, 41, 59))
    fill_x1 = int(bar_x0 + (bar_x1 - bar_x0) * max(0.0, min(1.0, progress_frac)))
    if fill_x1 > bar_x0 + 2:
        draw.rounded_rectangle([bar_x0, height - 30, fill_x1, height - 22], radius=4, fill=(56, 189, 248))
    return img


def write_demo_assets(step1_block: str, step2_block: str) -> None:
    transcript = "\n".join([
        "# EdgeEval-Bench loop-drift Offline Demo Transcript (synthetic fixtures)",
        "# Generated from real offline CLI execution; zero personal host paths.",
        "",
        step1_block,
        "",
        step2_block,
        "",
    ])
    TRANSCRIPT_PATH.parent.mkdir(parents=True, exist_ok=True)
    TRANSCRIPT_PATH.write_text(transcript, encoding="utf-8", newline="\n")

    s1_lines = step1_block.splitlines()
    s2_lines = step2_block.splitlines()

    frame_specs: list[tuple[str, str, tuple[int, int, int], list[str], int]] = []
    cmd1 = s1_lines[1]
    frame_specs.append(("edgeeval loop-drift — Step 1/2: Q8 vs Q4_K_M Thrashing", "SYNTHETIC · OFFLINE", (51, 65, 85), [s1_lines[0], cmd1[:44] + "_"], 650))
    frame_specs.append(("edgeeval loop-drift — Step 1/2: Q8 vs Q4_K_M Thrashing", "SYNTHETIC · OFFLINE", (51, 65, 85), [s1_lines[0], cmd1], 750))
    for cut in (6, 12, 18, 24, len(s1_lines)):
        is_end = cut >= len(s1_lines)
        badge = "STATUS: FAIL (exit 3)" if is_end else "AUDITING LOOPS..."
        col = (185, 28, 28) if is_end else (30, 64, 175)
        dur = 2600 if is_end else 700
        frame_specs.append(("edgeeval loop-drift — Step 1/2: Q8 vs Q4_K_M Thrashing", badge, col, s1_lines[:cut], dur))

    cmd2 = s2_lines[1]
    frame_specs.append(("edgeeval loop-drift — Step 2/2: Q8 vs Q4_K_M Tuned", "SYNTHETIC · OFFLINE", (51, 65, 85), [s2_lines[0], cmd2[:44] + "_"], 650))
    frame_specs.append(("edgeeval loop-drift — Step 2/2: Q8 vs Q4_K_M Tuned", "SYNTHETIC · OFFLINE", (51, 65, 85), [s2_lines[0], cmd2], 750))
    for cut in (6, 12, len(s2_lines)):
        is_end = cut >= len(s2_lines)
        badge = "STATUS: PASS (exit 0)" if is_end else "AUDITING LOOPS..."
        col = (21, 128, 61) if is_end else (30, 64, 175)
        dur = 2900 if is_end else 750
        frame_specs.append(("edgeeval loop-drift — Step 2/2: Q8 vs Q4_K_M Tuned", badge, col, s2_lines[:cut], dur))

    summary_lines = [
        "=== EdgeEval-Bench loop-drift Summary (Synthetic Fixtures) ===",
        "",
        "1) Q8 clean vs Q4_K_M thrashing   -> STATUS: FAIL (exit 3)",
        "   - LD101: Consecutive + period-2 no-op thrashing (max streak 3)",
        "   - LD201: Early (T1-3) 100% -> Late (T4+) schema contract collapse",
        "   - LD301: Error-blind retries on unknown flag & missing file",
        "   - LD401: Housekeeping token waste spike & token/step bloat",
        "",
        "2) Q8 clean vs Q4_K_M tuned       -> STATUS: PASS (exit 0)",
        "   - LD101: 0.0% repeat thrash, max_consecutive_noops=0",
        "   - LD201: 100.0% -> 100.0% early/late schema stability (0.0pp drop)",
        "   - LD301: 0 error-blind retries (clean error adaptation)",
        "   - LD401: 0.0% housekeeping waste, stable tokens/progress",
        "",
        "Zero third-party runtime dependencies · Pure-SVG CSP-hardened HTML timeline",
    ]
    frame_specs.append(("edgeeval loop-drift — Gate Summary", "EXIT 3 -> EXIT 0", (21, 128, 61), summary_lines, 2400))

    total_frames = len(frame_specs)
    images = []
    durations = []
    for idx, (title, badge, badge_bg, lines, dur) in enumerate(frame_specs):
        frac = (idx + 1) / total_frames
        images.append(_render_terminal_frame(title, badge, badge_bg, lines, frac))
        durations.append(dur)

    images[0].save(
        GIF_PATH,
        save_all=True,
        append_images=images[1:],
        duration=durations,
        loop=0,
        optimize=True,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run offline loop-drift demo.")
    parser.add_argument(
        "--write-assets",
        action="store_true",
        help="Also write docs/assets/loop-drift-demo-transcript.txt and loop-drift-demo.gif (requires Pillow)",
    )
    args = parser.parse_args(argv)

    rc_fail, _, step1_block = run_step(
        "Step 1: Q8 clean baseline vs Q4_K_M thrashing candidate (expected FAIL, exit 3)",
        [
            "loop-drift",
            "--baseline", "examples/loop_drift/q8_clean_loops.jsonl",
            "--candidate", "examples/loop_drift/q4km_thrashing_loops.jsonl",
        ],
    )
    rc_pass, _, step2_block = run_step(
        "Step 2: Q8 clean baseline vs Q4_K_M tuned candidate (expected PASS, exit 0)",
        [
            "loop-drift",
            "--baseline", "examples/loop_drift/q8_clean_loops.jsonl",
            "--candidate", "examples/loop_drift/q4km_tuned_loops.jsonl",
        ],
    )
    print(step1_block)
    print()
    print(step2_block)

    if rc_fail != 3 or rc_pass != 0:
        print(f"Unexpected demo exit codes: fail={rc_fail}, pass={rc_pass}", file=sys.stderr)
        return 1

    if args.write_assets:
        write_demo_assets(step1_block, step2_block)
    return 0


if __name__ == "__main__":
    sys.exit(main())
