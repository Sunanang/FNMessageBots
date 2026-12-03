# fnOS 应用签名与上架 SOP（学习笔记 + 本项目落地清单）

> 来源：https://pre.allfather.top/p/fnos-fpk-sign-sop/ （SOP · 第三方应用上架，更新 2026-12，工具 fnpack ≥ 1.3.3，打包环境 Linux）
> 本文是学习笔记 + 本仓库（以及家底 jiadi）的落地核对结果，不是官方文档副本。
> 核对时间：2026-12-03，核对方式：本地 fnpack / NAS 上 fnpack 1.3.3 实测 + 包结构实测。

## 一、五步流程（只做一次的部分标 ★）

1. ★ 生成私钥与 CSR（私钥终身不换）
2. ★ 上传 CSR 换开发者证书（**一年有效**）
3. ★ `fnpack cert import -key developer.key -crt developer.crt`，之后 `fnpack build` 自动签名
4. 在 **Linux** 上打包
5. 上传应用中心提交审核（版本号必须大于线上）

两个最常见的坎：
- 「安装文件缺少可信签名信息」→ 第 2、3 步没做；
- 「安装文件不属于当前应用」→ manifest 的 `appname` 与平台登记的不一致。

## 二、只有三样东西必须一字不差

| 对齐点 | 两边来自 | 对不上的表现 |
| --- | --- | --- |
| 签名证书 | 平台签发 → 本地导入 | 安装文件缺少可信签名信息 |
| 包名 appname | 平台建应用时填的 × manifest | 安装文件不属于当前应用 |
| 桌面入口 ID | manifest 的 `desktop_applaunchname` × `app/ui/config` 的键 | 打包失败，或装上点图标没反应 |

平台只签证书，**私钥永不离开本机**，所以签名必须在能跑 fnpack 的机器上做。

## 三、证书（★ 只做一次）

```bash
# 私钥放仓库之外（如 ~/.fnos/），绝不入 Git
openssl req -new -newkey rsa:2048 -nodes \
  -keyout developer.key -out developer.csr \
  -subj "/CN=fnOS Development/O=fnOS/OU=P1"
openssl req -in developer.csr -noout -subject -verify   # 自检
```

**坑**：官方示例的 `-subj "*/CN=..."` 开头那个 `*` 会让 OpenSSL 3 直接报
`req: subject name is expected to be in the format /type0=value0/...` —— 去掉 `*`。

**私钥红线**：`developer.key` 不外传、不进 Git、不贴聊天；CSR 与证书是公开信息。

导入与查看：

```bash
fnpack cert import -key developer.key -crt developer.crt
fnpack cert status     # 打印主体/签发者/有效期/指纹；默认存 ~/.config/fnpack/certificates/
```

**续期**：同一把私钥重新生成 CSR 换新证书即可。注意**过期后打包仍会「成功」**，只是签名不被平台接受，报错完全不像证书问题 → 提前一个月设提醒。

## 四、打包目录与 manifest

```
myapp/
├── manifest            # INI，无扩展名，行尾必须 LF
├── ICON.PNG            # 64×64，文件名全大写
├── ICON_256.PNG        # 256×256
├── app/                # 运行文件 → 安装后 = $TRIM_APPDEST
│   ├── ui/config       # 桌面入口定义（JSON）
│   └── docker/docker-compose.yaml
├── cmd/                # 生命周期脚本，必须可执行
├── config/privilege    # 权限声明
├── config/resource     # 端口 / 共享 / Docker 项目
└── wizard/
```

manifest 关键字段：`appname`（= 平台包名，决定 `/vol<X>/@appdata/<appname>`）、
`version`（x.y.z，必须大于线上）、`display_name`、`desc`（**支持 HTML**）、
`source=thirdparty`、`platform`、`desktop_applaunchname`（≤32 字符）、`service_port`。

三个硬约束：
1. 入口 ID ≤ 32 字符（超了直接 `Packing failed ... exceeds the 32-character limit`）；
2. **manifest 行尾必须 LF**（CRLF 会解析错甚至装不上）；
3. `appname` 就是身份证 —— 改了等于换应用，数据目录也换，老实例并存不覆盖。

`file` 把带 HTML 的 manifest 识别成 “HTML document” 是**正常现象**，别误判；要查的是有没有 CRLF。

## 五、打包

```bash
cd myapp          # 必须进到含 manifest 的目录，父目录会报 Required file manifest is missing
fnpack build      # 产物 <appname>.fpk 落在当前目录，务必移出去，否则下次把自己打进去
mv *.fpk ../myapp-1.2.0.fpk
```

- `fnpack` 1.2.3 及更早：**没有 cert 子命令，压根不能签名**；1.3.3+ 才有 `cert`，且 `build` 默认签名（`--nosign` 仅供本地调试）。
- **Windows 版 1.3.3 有已知写盘 bug**（`Compress ... sync ...: Access is denied`，1.2.3 反而正常），所以签名的包要在 Linux（NAS / WSL / Docker / CI）上打。
- **签名后不要再动包**：任何二次修改（改 manifest、重打 tar.gz、补执行位）都会让签名失效 → 必须重新 `fnpack build`。构建脚本里「打包后再修行尾/补权限」的收尾步骤要挪到打包之前。

## 六、签名自检（交付前必跑）

```bash
tar -tzf myapp.fpk | grep META-INF
# 应出现三个文件：
#   META-INF/checksums.json   每个文件的 SHA-256
#   META-INF/developer.crt    开发者证书
#   META-INF/signature.json   RSA-SHA256 + 证书指纹 + 签名值

# 校验和逐个对齐（输出「不一致 0」才算过）
mkdir -p /tmp/v && tar -xzf myapp.fpk -C /tmp/v && cd /tmp/v
python3 - <<'EOF'
import json, hashlib, pathlib
root = pathlib.Path('.')
d = json.load(open('META-INF/checksums.json', encoding='utf-8'))
bad = [f['path'] for f in d['files']
       if not (root/f['path']).exists()
       or hashlib.sha256((root/f['path']).read_bytes()).hexdigest() != f['sha256']]
print(f"{len(d['files'])} 个文件，不一致 {len(bad)}", bad[:5])
EOF

# 三处一致
tar -xzOf myapp.fpk manifest | grep -E '^(appname|version|desktop_applaunchname)'
```

**签名值本身验不了**：飞牛对 `checksums.json` 做了未公开的规范化，用 openssl 拿证书公钥必验不过 —— 这不代表包坏了。人工能验的是结构（RSA-SHA256 / 证书指纹 / 签名值长度）与校验和一致性。

## 七、上传审核与侧载的区别（重要）

- 平台校验顺序一般是：**签名 → 包名 → 版本号**。
- **应用中心「手动安装」= 侧载，不校验签名**。自己用完全不必签；**只有提交审核才必须签**。

## 八、版本升级

- 每次发版只改 `version`，`appname` 一个字符都别动。
- 升级时系统：按 appname 找实例 → 替换程序目录 → **保留** `/vol<X>/@appdata/<appname>` → 跑 `cmd/upgrade_init` 与 `cmd/upgrade_callback` → 按新 compose 重建容器。
- **最容易漏**：`app/docker/docker-compose.yaml` 里若写死镜像 tag（`image: ...:1.2.0`），升级包必须同步改；忘了改会「升级成功但跑的还是老代码」。写 `:latest` 走 watchtower 是另一套策略，别混用。
- 版本号规则：纯数字 `主.次.修订`，不要 `v` 前缀、不要 `-beta`；必须大于线上，**不能靠重提交覆盖已发布版本**。
- 平台**不支持降级上传**：有 bug 只能发更高版本；要退回旧功能只能让用户卸载重装旧包（数据目录保留）。

## 九、报错速查

| 报错片段 | 原因 | 处理 |
| --- | --- | --- |
| 安装文件缺少可信签名信息 | 包未签名 | fnpack ≥1.3.3 + 导入证书重打 |
| 安装文件不属于当前应用 | appname ≠ 平台登记 | 改 manifest；改名无效 |
| exceeds the 32-character limit | 入口 ID 太长 | 缩短 `desktop_applaunchname` 与 ui/config 键 |
| Required file manifest is missing | 不在含 manifest 的目录 | cd 进包根目录 |
| sync ...: Access is denied | Windows 版 fnpack 1.3.3 | 换 Linux 打包 |
| req: subject name is expected to be in the format | `-subj` 带了 `*/` | 去掉 `*` |
| openssl 卡住不动 | 缺 `-nodes` | 补 `-nodes` |
| 本地用户已存在 | appname 撞系统账号名 | 换 appname |
| 装上后点图标没反应 | 入口 ID 与 ui/config 键不一致 | 两边改成一字不差 |

## 十、本仓库落地核对（2026-12-03 实测）

**已合规（实测证据）**
- 目录结构：`manifest / ICON.PNG 64×64 / ICON_256.PNG 256×256 / app / cmd / config / wizard` 齐全，图标文件名全大写。
- manifest **LF**：`CRLF 0 / LF 16`；带 HTML 的 `desc` 被 `file` 识别为 HTML document（正常）。
- 入口 ID：`FnMessageBot.Application` = **24 字符**（<32），且与 `fpk/app/ui/config` 的 `.url` 键一字不差。
- 生命周期脚本在包内均为 `-rwxr-xr-x`。
- `cmd/` 脚本与 `config/privilege` 齐备；`platform = all`、`source = thirdparty`。

**原缺口（2026-12-03 已解决）**
- ~~本地 fnpack 1.2.3 无 `cert` 不能签名；CI 也固定 1.2.3~~ → CI 已升到 **1.3.3** 并在有 Secret 时签名。
- 本地 `~/.local/bin/fnpack` 仍是 1.2.3：**本地打包产物不带签名**（侧载可用），上架包只能由 CI 产出。
- 证书已导入、Secret 已配置、CI 签名端到端验证通过（run 47023542253 全绿，含 `--require-signed` 步骤）。

**工具链已验证可用**
- NAS 上 `curl --noproxy '*' https://static2.fnnas.com/fnpack/fnpack-1.3.3-linux-amd64` → HTTP 200，
  4,960,440 字节，`sha256 = 1464d6aa9b995ebecb263c5ec60f0f4a7cbf45e0ce887836755fd65abd647d1e`。
- `fnpack 1.3.3 --help` 有 `cert`；`fnpack cert status` 输出 “Developer certificate is not configured”；
  `fnpack build` 支持 `--key/--cert/--nosign`。
- 注意：`fnpack --version` 不存在该 flag（判断版本看 `--help` 里有没有 `cert`）。

**签名落地方式：GitHub CI（已实现，2026-12-03）**

打包机选 GitHub Actions（`ubuntu-24.04`，符合「必须 Linux」）：

1. 本地跑 `bash scripts/fnos-signing-setup.sh keygen` 生成私钥与 CSR（默认在 `~/.fnos/`，私钥 600 权限、不入 Git）；
2. 把 `~/.fnos/developer.csr` 上传到开发者平台换 `developer.crt`；
3. `bash scripts/fnos-signing-setup.sh import /path/to/developer.crt` —— 校验有效期、本地 `fnpack cert import`（若本机 fnpack ≥1.3.3）、并把 `FNOS_DEV_KEY` / `FNOS_DEV_CRT` 写入仓库 Secrets（`gh secret set`，不打印内容）；
4. CI 的 `fpk` job 已经改好：下载 **fnpack 1.3.3（sha256 校验）** → 若存在 `FNOS_DEV_KEY` 就 `cert import` → `build` 自动签名 → 跑 `scripts/verify-fpk-signature.py --require-signed`；
5. 没有配 Secret 时 job 不会失败，只打一条 warning 产出未签名包（侧载照常可用）。

**签名自检脚本**：`scripts/verify-fpk-signature.py`
- 默认只报告；加 `--require-signed` 则未签名即失败（上架前用）。
- 检查 `META-INF` 三件套齐全、`checksums.json` 里每个文件 sha256 与包内一致、manifest 的 appname/version/入口 ID（≤32 且与 ui/config 键一致）、manifest 无 CRLF。
- 实测：对现有未签名包 `dist/FnMessageBot-2.10.1.fpk` 跑默认模式 → 通过（提示未签名）；加 `--require-signed` → 退出码 1 并列出缺失的三个 META-INF 文件。
