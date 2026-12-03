#!/usr/bin/env python3
"""把完整的 Noto Sans SC 子集化成随包分发的小字体（OFL 许可允许）。

用法：
  python3 scripts/build-font-subset.py <NotoSansSC-Regular.ttf> [输出路径]

子集范围：ASCII + GB2312 一级常用汉字（3755 字）+ 常用标点/单位。
一级字覆盖现代汉语约 99.7% 的使用频率，够画标题、状态、盘名、片名。
"""
from __future__ import annotations

import sys
from pathlib import Path

from fontTools import subset

# 常用标点、单位与符号（画卡片真正会用到的）
EXTRA = (
    "，。、；：？！“”‘’（）《》〈〉【】「」『』—…·～$%‰°±×÷≈≤≥√"
    "①②③④⑤⑥⑦⑧⑨⑩✕✖✔✓△▲▼●○◆◇"
    "‐–‑"
)


def gb2312_level1() -> str:
    chars = []
    for high in range(0xB0, 0xD8):          # 一级汉字区
        for low in range(0xA1, 0xFF):
            try:
                chars.append(bytes([high, low]).decode("gb2312"))
            except UnicodeDecodeError:
                continue
    return "".join(chars)


def build_charset() -> str:
    ascii_chars = "".join(chr(c) for c in range(0x20, 0x7F))
    core = "℃℉％"
    seen, ordered = set(), []
    for ch in ascii_chars + gb2312_level1() + EXTRA + core:
        if ch not in seen:
            seen.add(ch)
            ordered.append(ch)
    return "".join(ordered)


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    src = Path(sys.argv[1])
    if not src.is_file():
        print(f"错误: 找不到 {src}", file=sys.stderr)
        return 1
    dst = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("assets/fonts/NotoSansSC-Subset-Regular.ttf")
    dst.parent.mkdir(parents=True, exist_ok=True)

    charset = build_charset()
    print(f"源字体: {src} ({src.stat().st_size / 1024 / 1024:.1f} MB)")
    print(f"保留字符: {len(charset)} 个")

    args = [
        str(src),
        f"--text={charset}",
        f"--output-file={dst}",
        "--layout-features=*",
        "--glyph-names",
        "--symbol-cmap",
        "--legacy-cmap",
        "--notdef-glyph",
        "--notdef-outline",
        "--recommended-glyphs",
        "--name-IDs=*",
        "--name-legacy",
        "--name-languages=*",
        "--drop-tables+=DSIG",
        "--no-hinting",
    ]
    subset.main(args)
    size_kb = dst.stat().st_size / 1024
    print(f"输出: {dst} ({size_kb:.0f} KB)")
    if size_kb > 4096:
        print("警告: 子集仍然偏大（>4MB），考虑减少字表", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
