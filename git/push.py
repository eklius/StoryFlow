"""StoryFlow 推送助手 —— 只推 GitHub（单远端）。

1. **单远端**：只上 GitHub，没有交互菜单，命令退化成「直接跑 = 推送 + 验证」。
2. **token 不入库**：从环境变量 ``SILVER_GH_TOKEN`` 或同目录 ``token.txt`` 读，
   ``token.txt`` 在 .gitignore 里。换机器时自己填一行即可。

用法::

    py git/push.py            # 推送 master 并验证（最常用）
    py git/push.py status     # 只看状态，不推送
    py git/push.py tag        # 把所有本地标签推到远端
    py git/push.py tag v1.0   # 只推指定标签
    py git/push.py --force-with-lease=<远端hash>   # 远端分叉时带保护强推

也可以双击 ``git/push.bat``。

踩坑要点（详见同目录 gitpush.md）：
- 必须用 `-c credential.helper=` 绕开本机 GCM 路径问题；
- 必须把 git 目录补进 PATH，否则报 `git: 'remote-https' is not a git command`；
- PowerShell 会吞 git 报错，排障请用 bash / cmd；
- 验证只信 `ls-remote` 的结果，不要信 push 的本地输出；
- ⛔ 本环境绝不跑 `git gc` / `gc --prune`（沙箱删除保护会摧毁 .git/）。
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

# ─────────────────────────── 配置 ───────────────────────────

ROOT = Path(__file__).resolve().parent.parent      # 本文件在 <root>/git/push.py
OWNER = "eklius"
REPO = "storyflow"
BRANCH = "master"
LABEL = "GitHub"

TOKEN_FILE = Path(__file__).resolve().parent / "token.txt"

# 代理：优先环境变量（Clash 开着时系统里就有），否则回落到本机 Clash 端口。
DEFAULT_PROXY = "http://127.0.0.1:7897"

GIT_CANDIDATES = [
    r"C:\Program Files\Git\cmd\git.exe",
    r"C:\Program Files (x86)\Git\cmd\git.exe",
    "git",
]

BOLD, DIM = "\033[1m", "\033[2m"
RED, GREEN, YELLOW, CYAN, RESET = "\033[31m", "\033[32m", "\033[33m", "\033[36m", "\033[0m"


# ─────────────────────────── 基础设施 ───────────────────────────


def _find_git() -> str:
    for c in GIT_CANDIDATES:
        if c == "git" or Path(c).exists():
            return c
    return "git"


GIT = _find_git()


def enable_ansi() -> None:
    if os.name == "nt":
        try:
            import ctypes

            k = ctypes.windll.kernel32
            k.SetConsoleMode(k.GetStdHandle(-11), 7)
        except Exception:
            pass


def run(args: list[str], *, capture: bool = True) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    git_dir = str(Path(GIT).parent) if GIT != "git" else ""
    if git_dir:
        env["PATH"] = git_dir + os.pathsep + env.get("PATH", "")
    return subprocess.run(args, cwd=str(ROOT), env=env, capture_output=capture,
                          text=True, encoding="utf-8", errors="replace")


def git(*args: str) -> subprocess.CompletedProcess:
    return run([GIT, *args])


def git_net(*args: str, proxy: str | None = None) -> subprocess.CompletedProcess:
    """联网命令：置空凭据助手 + 走代理（proxy 传空串 = 直连）。"""
    p = DEFAULT_PROXY if proxy is None else proxy
    base = [GIT, "-c", "credential.helper="]
    if p:
        base += ["-c", f"http.proxy={p}"]
    return run([*base, *args])


def out(res: subprocess.CompletedProcess) -> str:
    return ((res.stdout or "") + (res.stderr or "")).strip()


def proxies() -> list[str]:
    """先试配置的代理，再试直连：Clash 关着时也能推。"""
    env_proxy = (os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy") or "").strip()
    first = env_proxy or DEFAULT_PROXY
    return [first, ""] if first else [""]


def token() -> str:
    tok = (os.environ.get("SILVER_GH_TOKEN") or "").strip()
    if tok:
        return tok
    if TOKEN_FILE.is_file():
        for line in TOKEN_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                return line
    print(f"{RED}✗ 找不到 GitHub token{RESET}")
    print(f"  二选一：① 设环境变量 SILVER_GH_TOKEN")
    print(f"          ② 在 {TOKEN_FILE} 里写一行 token（该文件不入库）")
    raise SystemExit(2)


def url_with(tok: str) -> str:
    return f"https://{OWNER}:{tok}@github.com/{OWNER}/{REPO}.git"


# ─────────────────────────── 查询与推送 ───────────────────────────


def local_head() -> str:
    return out(git("rev-parse", BRANCH))


def local_dirty() -> int:
    res = git("status", "--porcelain")
    return len([x for x in (res.stdout or "").splitlines() if x.strip()])


def remote_head(tok: str) -> tuple[str, str]:
    """返回 (远端 hash, 错误首行)。拿不到就是 ("", 原因)。"""
    last = ""
    for p in proxies():
        res = git_net("ls-remote", url_with(tok), f"refs/heads/{BRANCH}", proxy=p)
        if res.returncode == 0:
            for line in (res.stdout or "").splitlines():
                parts = line.split("\t")
                if len(parts) == 2 and parts[1].strip() == f"refs/heads/{BRANCH}":
                    return parts[0].strip(), ""
            return "", "远端还没有这个分支"
        text = (res.stderr or res.stdout or "").strip()
        last = text.splitlines()[0] if text else f"exit {res.returncode}"
    return "", last


def show_status(tok: str) -> tuple[int, int]:
    """打印状态，返回 (本地领先, 本地落后)。无法判断时 (-1, -1)。"""
    lh = local_head()
    rh, err = remote_head(tok)
    print(f"\n{BOLD}── 状态 ──{RESET}")
    print(f"  本地 {BRANCH}: {lh or '（还没有提交）'}")
    print(f"  远端 {LABEL}: {rh or '（空仓库）'}")
    if err:
        print(f"  {YELLOW}⚠ {err}{RESET}")
    dirty = local_dirty()
    print(f"  未提交改动: {dirty} 个文件" if dirty else f"  未提交改动: 无")

    if not lh:
        return -1, -1
    if not rh:
        return 1, 0
    if rh == lh:
        print(f"  {GREEN}✓ 本地与远端一致{RESET}")
        return 0, 0
    res = git("rev-list", "--left-right", "--count", f"{rh}...{lh}")
    if res.returncode != 0:
        return -1, -1
    parts = out(res).split()
    if len(parts) != 2:
        return -1, -1
    behind, ahead = int(parts[0]), int(parts[1])
    print(f"  本地领先 {ahead} 个提交，落后 {behind} 个")
    return ahead, behind


def push(tok: str, *, force_lease: str = "") -> bool:
    url = url_with(tok)
    refspec = f"{BRANCH}:{BRANCH}"
    extra = [f"--force-with-lease={BRANCH}:{force_lease}"] if force_lease else []
    for p in proxies():
        tag = f"（代理 {p}）" if p else "（直连）"
        print(f"{DIM}→ push {LABEL} {tag}{RESET}")
        res = git_net("push", url, *extra, refspec, proxy=p)
        text = out(res)
        if res.returncode == 0:
            print(text if text else "  已是最新，无需推送")
            return True
        print(f"{YELLOW}{text}{RESET}")
        if "already up to date" in text.lower() or "Everything up-to-date" in text:
            return True
        # 网络/代理类错误才换下一种连接方式；鉴权或分叉类错误直接停。
        if any(k in text for k in ("Failed to connect", "Could not resolve", "timed out",
                                   "Connection refused", "unable to access")):
            continue
        if "non-fast-forward" in text or "fetch first" in text:
            print(f"{YELLOW}  远端有新提交。先比对：py git/push.py status{RESET}")
            print(f"{YELLOW}  确需覆盖时：py git/push.py --force-with-lease=<上面显示的远端hash>{RESET}")
        if "Repository not found" in text or "403" in text:
            print(f"{RED}  私库鉴权失败：token 过期或没有仓库权限（不是路径写错）{RESET}")
        return False
    return False


def verify(tok: str) -> bool:
    rh, err = remote_head(tok)
    lh = local_head()
    if rh and rh == lh:
        print(f"{GREEN}✓ 验证通过：远端 {BRANCH} = {rh[:12]}{RESET}")
        return True
    print(f"{RED}✗ 验证失败：远端 {rh or err or '未知'}，本地 {lh}{RESET}")
    return False


def push_tags(tok: str, names: list[str]) -> bool:
    res = git("tag", "--list")
    have = [x.strip() for x in (res.stdout or "").splitlines() if x.strip()]
    if not have:
        print(f"{YELLOW}本地没有标签，跳过{RESET}")
        return True
    targets = names or have
    missing = [n for n in targets if n not in have]
    if missing:
        print(f"{RED}✗ 本地没有这些标签：{' '.join(missing)}{RESET}")
        return False
    # 只推指定 refspec，不用 --tags（避免顺手动到别的标签）
    specs = [f"refs/tags/{n}:refs/tags/{n}" for n in targets]
    for p in proxies():
        res = git_net("push", url_with(tok), *specs, proxy=p)
        text = out(res)
        if res.returncode == 0:
            print(f"{GREEN}✓ 标签已推：{' '.join(targets)}{RESET}")
            return True
        print(f"{YELLOW}{text}{RESET}")
    return False


# ─────────────────────────── 入口 ───────────────────────────


def main() -> int:
    enable_ansi()
    tok = token()
    args = [a for a in sys.argv[1:] if a]
    cmd = args[0].lower() if args else ""

    force_lease = ""
    for a in args:
        if a.startswith("--force-with-lease="):
            force_lease = a.split("=", 1)[1]

    if cmd == "status":
        show_status(tok)
        return 0

    if cmd == "tag":
        names = [a for a in args[1:] if not a.startswith("-")]
        return 0 if push_tags(tok, names) else 1

    if cmd in ("-h", "--help", "help"):
        print(__doc__)
        return 0

    ahead, behind = show_status(tok)
    if behind > 0 and not force_lease:
        print(f"{RED}✗ 远端有你本地没有的提交，先拉或确认后再强推{RESET}")
        return 1
    if local_dirty():
        print(f"{YELLOW}⚠ 还有未提交的改动（不会被推上去，先 commit）{RESET}")

    print()
    if not push(tok, force_lease=force_lease):
        return 1
    print()
    return 0 if verify(tok) else 1


if __name__ == "__main__":
    raise SystemExit(main())
