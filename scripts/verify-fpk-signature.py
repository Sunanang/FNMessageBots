#!/usr/bin/env python3
"""核对 fnOS FPK 的签名与上架自检项（SOP 第 06 节）。

用法：
  python3 scripts/verify-fpk-signature.py dist/*.fpk                # 只报告
  python3 scripts/verify-fpk-signature.py --require-signed dist/*.fpk  # 未签名即失败（上架前用）

检查项：
  1. META-INF 三件套：checksums.json / developer.crt / signature.json
  2. checksums.json 里每个文件的 SHA-256 与包内实际一致（不一致 0）
  3. manifest 的 appname / version / desktop_applaunchname，入口 ID ≤32 且与 app/ui/config 键一致
  4. manifest 行尾必须是 LF（CRLF 会被 fnOS 解析错）

注意：signature.json 的签名值无法用 openssl 验（平台对 checksums.json 做了未公开规范化），
所以这里只验结构与校验和一致性，签名链交给平台 CA。
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import sys
import tarfile
from pathlib import Path

REQUIRED_META = ("META-INF/checksums.json", "META-INF/developer.crt", "META-INF/signature.json")
MAX_ENTRY_ID = 32


def _read(tar: tarfile.TarFile, name: str) -> bytes:
    member = tar.extractfile(name)
    if member is None:
        raise KeyError(name)
    return member.read()


def check_package(path: Path, *, require_signed: bool) -> tuple[bool, list[str], bool]:
    errors: list[str] = []
    with tarfile.open(path, "r:gz") as tar:
        names = set(tar.getnames())

        # 1) 签名结构
        signed = all(name in names for name in REQUIRED_META)
        if require_signed and not signed:
            missing = [n for n in REQUIRED_META if n not in names]
            errors.append(f"未签名：缺少 {', '.join(missing)}")
        elif not signed and not any(n.startswith("META-INF/") for n in names):
            print(f"  · {path.name}: 未签名（侧载可用，提交审核会被拒）")

        # 2) 校验和
        if signed:
            try:
                manifest = json.loads(_read(tar, "META-INF/checksums.json").decode("utf-8"))
                files = manifest.get("files") or []
                bad = []
                for item in files:
                    rel = str(item.get("path") or "")
                    want = str(item.get("sha256") or "")
                    if not rel or rel not in names:
                        bad.append(f"{rel}(缺失)")
                        continue
                    got = hashlib.sha256(_read(tar, rel)).hexdigest()
                    if got != want:
                        bad.append(rel)
                if bad:
                    errors.append(f"校验和不一致 {len(bad)} 个：{bad[:5]}")
                else:
                    print(f"  · {path.name}: 校验和 {len(files)} 个文件，不一致 0")
            except Exception as exc:  # 结构坏本身就是问题
                errors.append(f"checksums.json 解析失败：{exc}")
            for name in ("META-INF/signature.json", "META-INF/developer.crt"):
                if name in names and not _read(tar, name).strip():
                    errors.append(f"{name} 是空文件")

        # 3) manifest 三个字段
        try:
            raw = _read(tar, "manifest")
        except KeyError:
            errors.append("包里没有 manifest")
            return False, errors, signed

        if b"\r\n" in raw:
            errors.append("manifest 含 CRLF（fnOS 用 shell 解析，必须 LF）")
        text = raw.decode("utf-8", errors="replace")

        def field(key: str) -> str:
            m = re.search(rf"^{key}\s*=\s*(.*)$", text, re.M)
            return (m.group(1).strip() if m else "")

        appname = field("appname")
        version = field("version")
        entry = field("desktop_applaunchname")
        if not appname:
            errors.append("manifest 缺 appname")
        if not re.fullmatch(r"\d+\.\d+\.\d+", version):
            errors.append(f"version 不是 主.次.修订 纯数字：{version!r}")
        if not entry:
            errors.append("manifest 缺 desktop_applaunchname")
        elif len(entry) > MAX_ENTRY_ID:
            errors.append(f"入口 ID {entry!r} 长度 {len(entry)} 超过 {MAX_ENTRY_ID}")

        # 4) 入口 ID 与 app/ui/config 的键一致
        ui_config_name = next(
            (n for n in names if n in ("app/ui/config", "app.tgz")), None
        )
        if ui_config_name == "app/ui/config" and entry:
            try:
                cfg = json.loads(_read(tar, "app/ui/config").decode("utf-8"))
                keys = list((cfg.get(".url") or {}).keys())
                if keys and entry not in keys:
                    errors.append(f"入口 ID {entry!r} 与 app/ui/config 的键 {keys} 不一致")
            except Exception as exc:
                errors.append(f"app/ui/config 解析失败：{exc}")
        else:
            print(f"  · {path.name}: app 以 {ui_config_name} 形式打包，跳过入口 ID 交叉核对")

        if appname and version and entry and not errors:
            print(f"  · {path.name}: appname={appname} version={version} entry={entry}")

    return not errors, errors, signed


def main() -> int:
    parser = argparse.ArgumentParser(description="核对 fnOS FPK 签名与上架自检项")
    parser.add_argument("packages", nargs="+", type=Path)
    parser.add_argument("--require-signed", action="store_true",
                        help="未签名即失败（提交应用中心审核前使用）")
    args = parser.parse_args()

    failed = False
    for path in args.packages:
        if not path.is_file():
            print(f"错误: 找不到 {path}", file=sys.stderr)
            failed = True
            continue
        print(f"检查 {path}")
        ok, errors, signed = check_package(path, require_signed=args.require_signed)
        for err in errors:
            print(f"  ✗ {err}")
        if ok:
            print(f"  ✓ 通过（{'已签名' if signed else '未签名'}）")
        else:
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
