#!/usr/bin/env bash
# fnOS 开发者证书：本地生成私钥与 CSR，导回证书，并把两个 GitHub Secret 配好。
#
# 用法：
#   bash scripts/fnos-signing-setup.sh keygen     # 只做一次：生成私钥 + CSR（打印 CSR 路径）
#   bash scripts/fnos-signing-setup.sh import <developer.crt>   # 平台签发后：导入证书 + 写 GitHub Secrets
#   bash scripts/fnos-signing-setup.sh status     # 查看当前证书
#
# 红线：私钥永不入 Git、不打印、不进聊天记录。本脚本只显示路径与指纹。
set -euo pipefail

DIR="${FNOS_CERT_DIR:-$HOME/.fnos}"
KEY="$DIR/developer.key"
CSR="$DIR/developer.csr"
CRT="$DIR/developer.crt"
REPO="Sunanang/FNMessageBots"

require_openssl() {
    command -v openssl >/dev/null || { echo "错误: 找不到 openssl" >&2; exit 1; }
}

cmd_keygen() {
    require_openssl
    mkdir -p "$DIR"; chmod 700 "$DIR"
    if [ -f "$KEY" ]; then
        echo "已存在 ${KEY}，不覆盖（私钥终身不必更换）"
    else
        # -subj 不要带 */ 前缀，OpenSSL 3 会拒绝（SOP 第 3.1 节）
        openssl req -new -newkey rsa:2048 -nodes \
            -keyout "$KEY" -out "$CSR" \
            -subj "/CN=fnOS Development/O=fnOS/OU=P1" 2>/dev/null
        chmod 600 "$KEY"
        echo "已生成私钥：${KEY}（权限 600）"
    fi
    [ -f "$CSR" ] || openssl req -new -key "$KEY" -out "$CSR" -subj "/CN=fnOS Development/O=fnOS/OU=P1"
    echo "自检："
    openssl req -in "$CSR" -noout -subject -verify
    echo
    echo "下一步：把下面这个文件上传到开发者平台「开发者证书」换证书："
    echo "  $CSR"
    echo "拿到 developer.crt 后再执行："
    echo "  bash scripts/fnos-signing-setup.sh import /path/to/developer.crt"
}

cmd_import() {
    local crt="${1:-}"
    [ -n "$crt" ] && [ -f "$crt" ] || { echo "用法: $0 import <developer.crt>" >&2; exit 1; }
    [ -f "${KEY}" ] || { echo "错误: 找不到私钥 ${KEY}，先跑 keygen" >&2; exit 1; }
    cp -f "$crt" "$CRT"; chmod 644 "$CRT"
    openssl x509 -in "$CRT" -noout -subject -dates | sed 's/^/  /'

    # 证书必须与本地私钥配对，否则签出来的包平台不认（SOP 第 3 节）
    local cert_pub key_pub
    cert_pub="$(openssl x509 -in "$CRT" -noout -pubkey | openssl sha256)"
    key_pub="$(openssl rsa -in "$KEY" -pubout 2>/dev/null | openssl sha256)"
    if [ "$cert_pub" != "$key_pub" ]; then
        echo "错误: 证书与私钥不配对，公钥指纹不一致；请确认上传的 CSR 是用这把私钥生成的" >&2
        exit 1
    fi
    echo "  ✓ 证书与私钥配对"

    if command -v fnpack >/dev/null && fnpack --help 2>&1 | grep -q cert; then
        fnpack cert import -key "$KEY" -crt "$CRT"
        fnpack cert status
    else
        echo "提示: 本机 fnpack 不是 1.3.3+（没有 cert 子命令），跳过本地导入；CI 会自己导入。"
    fi

    if command -v gh >/dev/null; then
        echo "写入 GitHub Secrets（不打印内容）："
        gh secret set FNOS_DEV_KEY --repo "$REPO" < "$KEY"
        gh secret set FNOS_DEV_CRT --repo "$REPO" < "$CRT"
        gh secret list --repo "$REPO" | grep -E 'FNOS_DEV_(KEY|CRT)' || true
    else
        echo "未找到 gh，请手工到仓库 Settings → Secrets and variables → Actions 添加："
        echo "  FNOS_DEV_KEY = （$KEY 的全文）"
        echo "  FNOS_DEV_CRT = （$CRT 的全文）"
    fi
}

cmd_status() {
    if command -v fnpack >/dev/null; then fnpack --help 2>&1 | grep -q cert \
        && fnpack cert status || echo "本机 fnpack 版本过低（无 cert 子命令）"; fi
    [ -f "$CSR" ] && openssl req -in "$CSR" -noout -subject
    [ -f "$CRT" ] && openssl x509 -in "$CRT" -noout -subject -dates
}

case "${1:-}" in
    keygen) cmd_keygen ;;
    import) shift; cmd_import "${1:-}" ;;
    status) cmd_status ;;
    *) echo "用法: $0 {keygen|import <crt>|status}" >&2; exit 1 ;;
esac
