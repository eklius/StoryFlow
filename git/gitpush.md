# GIT 推送文档（GitHub 单远端）

> 项目：**StoryFlow**（长篇口播 → 分镜 → 出图 → 剪映草稿的自动流水线）
> 本文只保留本工程的推送命令与坑。

## 本目录内容

| 文件 | 用途 | 入库 |
|---|---|---|
| `push.py` | 推送助手（推送 + 验证 + 状态 + 标签） | ✅ |
| `push.bat` | 双击入口，调用 `push.py` | ✅ |
| `gitpush.md` | 本文档 | ✅ |
| `token.txt` | GitHub 个人访问令牌（`gho_…`），**一行**，`#` 开头为注释 | ❌ 在 `.gitignore` 里 |

## 最快用法

双击 `git/push.bat`，或命令行：

```bash
py git/push.py            # 推 master 并验证（最常用）
py git/push.py status     # 只看状态：本地/远端 hash、领先落后、未提交改动
py git/push.py tag        # 所有本地标签 → 远端
py git/push.py tag v1.0   # 只推指定标签
py git/push.py --force-with-lease=<远端hash>   # 远端分叉时带保护强推
```

`push.py` 已内置全部避坑措施（PATH / 凭据助手置空 / 代理回落 / token 内嵌 URL /
推送后 `ls-remote` 验证），正常情况不需要手敲长命令。

## 认证

`push.py` 按这个顺序取 token：

1. 环境变量 `SILVER_GH_TOKEN`
2. `git/token.txt` 第一行非注释内容

`push.py` 里的 `OWNER` / `REPO` 是常量（`eklius` / `storyflow`），换仓库改这两行。

> **为什么不写死在 push.py 里**：token 明文写进 `push.py` 并提交
> （私库，风险可控但仍是坏习惯——历史一旦带上就删不掉）。本工程改成外部文件，
> 仓库里任何文件都不含 token。换机器时在 `git/token.txt` 填一行即可。

**token 从哪来**：GitHub → 头像 → Settings → Developer settings → Personal access
tokens → 勾 `repo` 权限。

## 推送命令模板（排障用）

```bash
export PATH="/c/Program Files/Git/cmd:/c/Program Files/Git/mingw64/bin:/usr/bin:/bin:$PATH"
cd /d/mywork/storyflow

TOK="$(grep -v '^#' git/token.txt | head -1)"
URL="https://eklius:$TOK@github.com/eklius/storyflow.git"
PROXY="http://127.0.0.1:7897"
G() { git -c credential.helper= -c http.proxy=$PROXY "$@"; }

G push "$URL" master:master
G ls-remote "$URL" refs/heads/master      # 验证：与 git rev-parse master 相同
```

## 踩过的坑（都是实测）

### 坑 1 — 强制用 `-c credential.helper=`

本机有两个 git：`C:\Program Files\Git\cmd\git.exe`（在用，组件齐全）与
`.../binaries/PortableGit/...`（`credential.helper` 配的是那里的 GCM）。
直接用 PortableGit 的裸 `git.exe` 会报 `git: 'remote-https' is not a git command`。
**绕过办法**：一律 `-c credential.helper=` + token 内嵌 URL，不碰凭据助手。

### 坑 2 — PATH 必须补

Bash 工具里不补 PATH 会找不到 `git` 或报 `remote-https` 缺失：

```bash
export PATH="/c/Program Files/Git/cmd:/c/Program Files/Git/mingw64/bin:/usr/bin:/bin:$PATH"
```

### 坑 3 — 私库 token 失效会伪装成「仓库不存在」

```
remote: Repository Not Found.
```

**看着像路径写错，实际是凭据失效**。确诊：

```bash
curl -s --proxy http://127.0.0.1:7897 -H "Authorization: Bearer $TOK" https://api.github.com/user
```

返回 `login` 就是好的；返回 `Bad credentials` 说明 token 死了，换一个。

### 坑 4 — `--force-with-lease` 报 `stale info`

即使先 `git fetch` 刷新也报 `! [rejected] master -> master (stale info)`。
**解法：显式指定期望的远端 commit**：

```bash
git push <url> --force-with-lease=master:<远端hash> master:master
```

保护仍在（远端被别人改动就拒绝），同时绕过状态比对。

### 坑 5 — 代理三处打架

默认走 `http://127.0.0.1:7897`（Clash）。若 Clash 没开，`push.py` 会自动改成直连重试一次；
手敲命令时去掉 `-c http.proxy=` 即可。检查残留配置：

```bash
git config --get-regexp "proxy"
```

### 坑 6 — 强推后本地远端引用会消失

`refs/remotes/origin/master` 可能不见，`git update-ref` 在本机不落盘。
**解法**：直接写文件（内容 = 纯 hash，无换行）：

```bash
printf "%s" "<commit-hash>" > .git/refs/remotes/origin/master
```

> 这只是本地缓存，不影响推送结果。**验证永远以 `ls-remote` 为准。**

### 坑 7 — PowerShell 会吞掉 git 的报错

PowerShell 里跑 `git push` 只返回 `exit 128`，拿不到错误文本。
**解法**：改用 Bash / cmd。

### 坑 8 — Bash 工具里部分基础命令缺失

`ls` / `cat` / `head` / `grep` 时常 `command not found`。可靠的是 `tail`、`curl`、`git`（补好 PATH 后）。
查文件用 Read / Glob / Grep 工具，别用 shell。

### 坑 9 — ⛔ 绝不跑 `git gc` / `gc --prune`

本机沙箱注入了删除保护 shim（通过 `PYTHONPATH` 注入 `sitecustomize.py` 拦截删除）。
`git gc --prune=now` 批量删对象时触发 shim → 进程崩溃，`HEAD` / `config` / `refs` / `index`
与全部对象被清空，**本地未推送的提交全灭**（工作区文件完好）。

**修复**（远端历史完好时）：`rm -rf .git` → `git init` → `git remote add origin <url>`
→ `git fetch` → `git reset --mixed FETCH_HEAD` → 重设 user.name/email → 重新 add/commit。

**预防**：宁可 `.git/` 大一点，也不跑任何 gc/prune。

### 坑 10 — 提交前先确认没把密钥带上

`.gitignore` 只挡「未来」的文件，**已经 `git add` 过的不会自动退出**。提交前扫一遍：

```bash
git ls-files -z | xargs -0 grep -l "sk-\|gho_\|ghp_" 2>/dev/null
```

本工程的密钥约定见下方「密钥与隐私」。

## 本仓库的 git 约定

- **一个逻辑改动一个提交**，提交信息用中文：`type(scope): 摘要`，写清**为什么改**。
  常用 type：`feat` / `fix` / `docs` / `refactor` / `chore`。
- **`workspace/` 不进 git**（剧工程产物：配音 wav、图片、草稿，体积大且可再生），
  `input/` 只忽略媒体、保留原始文稿 txt。
- **`config/set_keys.bat` 与 `git/token.txt` 不进 git**（密钥 / 令牌）。
  `config/def_config.json` 里的 `image.api_key` 恒为空，运行时由环境变量
  `SILVER_IMAGE_API_KEY` 覆盖。
- **`git status` 里出现不是你造成的改动时，单独提交或明确告知，不要顺手 `git add -A`**。
- 分支收敛为单一 `master`，本地与远端一致。

## 密钥与隐私（重要）

| 内容 | 位置 | 入库 |
|---|---|---|
| 出图 API key | 环境变量 `SILVER_IMAGE_API_KEY`，本机由 `config/set_keys.bat` 注入 | ❌ |
| LLM key（可选） | 环境变量 `SILVER_LLM_API_KEY` | ❌ |
| GitHub token | `git/token.txt` | ❌ |
| 剧原文 / 剧工程 | `input/*.txt`（入库）、`workspace/`（不入库） | 部分 |

仓库是 **private**。即便如此，密钥仍按上表放在库外——
私库转公开、或协作权限变化时，历史里的东西删不掉。
