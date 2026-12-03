#!/usr/bin/env bash
# 在独立临时目录组装 FPK；源码、依赖与资源均使用主仓库当前版本。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
FPK_DIR="${ROOT}/fpk"
DIST="${ROOT}/dist"
[ "$#" -le 1 ] || { echo "Usage: $0 [package|root|all]" >&2; exit 1; }
case "${1:-package}" in
    package) VARIANTS=(package) ;;
    root) VARIANTS=(root) ;;
    all) VARIANTS=(package root) ;;
    *) echo "Usage: $0 [package|root|all]" >&2; exit 1 ;;
esac

FNPACK="${FNPACK:-$(command -v fnpack || true)}"
[ -z "${FNPACK}" ] && [ -x "${HOME}/.local/bin/fnpack" ] && FNPACK="${HOME}/.local/bin/fnpack"
if [ -z "${FNPACK}" ]; then
    echo "错误: 未找到 fnpack（可通过 FNPACK=/path/to/fnpack 指定）" >&2
    exit 1
fi

# 本机 fnpack 若没有 cert 子命令（<1.3.3），打出来的包不带开发者签名：
# 侧载/手动安装可以用，提交应用中心审核必须用 CI 产出的签名包。
if ! "${FNPACK}" --help 2>&1 | grep -q 'cert'; then
    echo "提示: 本机 fnpack 不支持签名（无 cert 子命令），本次产物未签名；上架包请用 CI 构建。" >&2
fi
VERSION="$(sed -n 's/^version[[:space:]]*=[[:space:]]*//p' "${FPK_DIR}/manifest" | head -n1 | tr -d '[:space:]')"
[[ "${VERSION}" =~ ^[0-9]+\.[0-9]+\.[0-9]+([.-][0-9A-Za-z.-]+)?$ ]] || { echo "错误: fpk/manifest 版本无效" >&2; exit 1; }

BUILD_DIR="$(mktemp -d "${TMPDIR:-/tmp}/fnmb-fpk.XXXXXX")"
cleanup() { rm -rf -- "${BUILD_DIR}"; }
trap cleanup EXIT

for VARIANT in "${VARIANTS[@]}"; do
STAGE_DIR="${BUILD_DIR}/${VARIANT}"
PAYLOAD="${STAGE_DIR}/payload"
mkdir -p "${PAYLOAD}"
rsync -a --exclude '__pycache__/' --exclude '*.py[cod]' --exclude '.DS_Store' \
    --exclude '.gitignore' --exclude '*.fpk' --exclude 'data/' \
    --exclude 'cmd/fnmessagebots/src/' "${FPK_DIR}/" "${PAYLOAD}/"
CODE_DIR="${PAYLOAD}/cmd/fnmessagebots"
mkdir -p "${CODE_DIR}/src"
rsync -a --delete --exclude '__pycache__/' --exclude '*.py[cod]' --exclude '.DS_Store' --exclude 'data/' \
    "${ROOT}/src/" "${CODE_DIR}/src/"
cp "${ROOT}/requirements.txt" "${CODE_DIR}/requirements.txt"
rsync -a --delete --exclude '.DS_Store' "${ROOT}/assets/" "${CODE_DIR}/assets/"
# 离线依赖轮子（vendor/wheels）：安装时先用它们，装不动才联网
if [ -d "${ROOT}/vendor/wheels" ]; then
    rsync -a --delete --exclude '.DS_Store' "${ROOT}/vendor/wheels/" "${CODE_DIR}/wheels/"
else
    echo "警告: 缺少 vendor/wheels，安装包会退回联网安装依赖（可运行 scripts/update-fpk-wheels.sh 生成）" >&2
fi
python3 "${ROOT}/scripts/verify-fpk.py" --prepare-variant "${VARIANT}" "${PAYLOAD}"

# fnpack 将产物写到当前目录；不在源仓库中生成、删除或覆盖临时源码。
(cd "${STAGE_DIR}" && "${FNPACK}" build --directory "${PAYLOAD}")

PKG="${STAGE_DIR}/FnMessageBot.fpk"
[ -s "${PKG}" ] || { echo "错误: fnpack 未生成非空的 FnMessageBot.fpk" >&2; exit 1; }
mkdir -p "${DIST}"
SUFFIX=""
[ "${VARIANT}" != root ] || SUFFIX="-root"
OUT="${DIST}/FnMessageBot-${VERSION}${SUFFIX}.fpk"
mv -f "${PKG}" "${OUT}"
python3 - "${OUT}" <<'PY'
import hashlib
import sys
from pathlib import Path

package = Path(sys.argv[1])
digest = hashlib.sha256(package.read_bytes()).hexdigest()
Path(str(package) + '.sha256').write_text(f'{digest}  {package.name}\n', encoding='utf-8')
PY
echo "已生成: ${OUT} ($(du -h "${OUT}" | cut -f1))"
done
