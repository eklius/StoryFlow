"""S4 出图：读 shots.json，并发生成 N 张 2K 柯达胶片图（N 由配音时长算出）。

协议与并发骨架按「一次请求一张、失败重试、断点续跑」组织，实测踩出来的坑都写在下面：

- -4k 档 size 必须 >= 2048，否则实测掉到 1280x720（比 1k 档还小）
- 响应的 size 字段会照抄请求值，落盘后必须用 PIL 读真实像素校验
- output_format=jpeg/webp/svg 被忽略；多数回 PNG，但 2026-11-19 实测 213 张里 10 张
  回 WebP —— 真图片统一由 net.ensure_png 转成 PNG 落盘，不为封装不同丢一张已付费的图
- 按次计费 ¥0.01，与模型/档位/质量/分辨率无关；usage.output_tokens 静图恒 1158
- skip_existing 让重跑只补失败的（断点续跑，不重复花钱）
"""
from __future__ import annotations

import json
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

from .config import load_raw
from .net import NetError, ensure_png, image_generation
from .project import Project

# 并发上限：默认 10（2026-11-23 出图平台确认支持 10 并发），可在 S4 阶段或
# image.concurrency 手改。上限只防手滑（比如把 10 打成 100 直接把站点限流打满），
# 不参与任何计费口径。
MAX_CONCURRENCY = 16
DEFAULT_CONCURRENCY = 10

#: 一张图超过这么久还没回来就打一行心跳，免得界面/控制台一片安静、
#: 让人以为进程卡死了（实测 4k 高质量单张 20~60s，重试时更久）。
HEARTBEAT_S = 45.0
#: 轮询取消信号的粒度。用小值而不是 HEARTBEAT_S，是为了点「停止」能马上响应。
POLL_S = 2.0


def _workers(img: dict, log=print) -> int:
    """读并发数并夹到 [1, MAX_CONCURRENCY]。

    配置容易被手改成字符串或离谱数字，这里统一兜住并打印实情，
    不让一个笔误把整批出图打成 429。
    """
    raw = img.get("concurrency", DEFAULT_CONCURRENCY)
    try:
        n = int(raw)
    except (TypeError, ValueError):
        log(f"[images] image.concurrency={raw!r} 不是整数，改用 {DEFAULT_CONCURRENCY}")
        return DEFAULT_CONCURRENCY
    if n < 1:
        log(f"[images] image.concurrency={n} < 1，按 1 跑")
        return 1
    if n > MAX_CONCURRENCY:
        log(f"[images] image.concurrency={n} 超过上限，按 {MAX_CONCURRENCY} 跑")
        return MAX_CONCURRENCY
    return n


def _long_side(size: str) -> int:
    """掉档阈值看长边：实测 2048x1152 / 2560x1440 / 3840x2160 都正常出 2K 以上，
    1536x864 掉到 1280x720。用短边会把 2560x1440（短边 1440）误判成会掉档。"""
    try:
        w, h = (int(x) for x in size.lower().split("x"))
        return max(w, h)
    except Exception:
        return 0


def _real_size(png: Path) -> tuple[int, int] | None:
    try:
        from PIL import Image
        with Image.open(png) as im:
            return im.size
    except ImportError:
        return None
    except Exception:
        return None


def run(project: Project, *, dry_run: bool = False, limit: int = 0,
        cancel=None, on_progress=None, on_log=None,
        review: bool = True) -> dict:
    """S4 出图。

    cancel      — 可选 callable，返回 True 时停止提交新请求（上游的停止信号）。
    on_progress — 可选 callable(done, total, label)，每完成一张回调一次。
    on_log      — 可选 callable(text)，同一行日志同时发给调用方。

    2026-11-18 起两处改动（用户反馈「并发出图好像没在跑」）：
      · **滚动提交**：原来是按 concurrency 分批、等整批结束才提下一批，一张重试就会
        把整批的空槽一起拖住（实测 9 张里 3 张慢 → 18s，满并发只要 8s）。现在完成
        一张立刻补一张，永远占满并发槽。
      · **失败原因进日志**：单张失败原来只 print 首行 160 字，调用方看不到
        （print 只进 stdout）。现在首行给摘要、多行细节缩进跟一行，末尾再汇总
        一次失败清单，不用去猜是审核、网络还是额度。
    """
    def _log(msg: str = "") -> None:
        print(msg, flush=True)
        if on_log is not None:
            try:
                on_log(msg)
            except Exception:       # 日志回调不该影响出图
                pass

    cfg = load_raw()
    img = cfg["image"]
    project.require(project.shots)
    board = json.loads(project.shots.read_text(encoding="utf-8"))
    shots = board["shots"]

    # ---- 出图前的硬校验：别等花钱了才发现尺寸会掉档 ----
    model = img["model"]
    size = img["size"]
    if model.endswith("-4k") and _long_side(size) < 2048:
        raise ValueError(
            f"{model} 配 size={size} 会掉档到 1280x720（实测）。"
            "请把 image.size 改成 >=2048 的值，例如 2560x1440。"
        )
    pending_prompts = [s for s in shots if not s.get("final_prompt")]
    if pending_prompts and not dry_run:
        raise ValueError(
            f"有 {len(pending_prompts)} 镜没有英文画面描述（image_prompt），"
            "先跑通 shots 阶段再出图；否则会拿空提示词白花钱。"
        )
    if pending_prompts and dry_run:
        _log(f"[images] dry-run：{len(pending_prompts)} 镜暂无英文画面描述（预演不校验）")

    project.images.mkdir(parents=True, exist_ok=True)
    todo = []
    for s in shots:
        out = project.image_path(s["id"])
        if out.is_file() and out.stat().st_size > 1024:
            continue
        todo.append((s, out))
    if limit:
        todo = todo[:limit]
    skipped = len(shots) - len(todo)

    est_cost = len(todo) * cfg["cost"]["cny_per_image"]
    if dry_run:
        return {"total": len(shots), "todo": len(todo), "skipped": skipped,
                "model": model, "size": size, "quality": img["quality"],
                "estimated_cny": round(est_cost, 2), "dry_run": True}
    if not todo:
        # 全都有图时原来静默返回，界面上只剩「成功 0 失败 0」，看着像没跑（2026-11-18）
        _log(f"[images] {len(shots)} 镜都已有图，没有要出的（点了也不会花钱）。"
             "想重出某一张：在列表里选中它，点「重出选中这一张」。")
        return {"total": len(shots), "todo": 0, "skipped": skipped, "ok": 0,
                "failed": 0, "estimated_cny": 0}

    if not img.get("api_key"):
        # agent 模式（polish/shots）不需要任何 key，但出图需要。
        # 没有 key 就别发 N 次注定 401 的请求，也别让流程一路跑到 S6 才报「缺图」。
        raise RuntimeError(
            f"没配 image.api_key，无法出图（当前 {len(todo)} 张待生成）。"
            "polish / shots 两步不需要 key，出图要填系统级 config/def_config.json 的 image.api_key，"
            "或设环境变量 SILVER_IMAGE_API_KEY。填好后再跑 images / all。"
        )

    workers = _workers(img, _log)
    _log(f"[images] {len(todo)} 张待生成，跳过 {skipped} 张已有；"
         f"model={model} size={size} quality={img['quality']} "
         f"并发 {workers} 路 预计 ¥{est_cost:.2f}")

    ok, failed = 0, []
    sizes: dict[str, int] = {}
    converted: list[tuple[str, str]] = []      # [(文件名, "WebP→PNG（1.6 MB → 3.4 MB）")]

    def one(shot: dict, out: Path) -> tuple[int, str]:
        png, usage = image_generation(
            base_url=img["base_url"], api_key=img["api_key"], model=model,
            prompt=shot["final_prompt"], size=size, quality=img["quality"],
            timeout_s=img["timeout_s"], retries=img["max_retries"],
        )
        if png is None:
            raise RuntimeError("没拿到图片字节")
        # 上游偶发回 WebP（2026-11-19 实测 213 张里 10 张）：真图片就转成 PNG 存，
        # 不为封装不同丢掉一张已经付过钱的图；WAV / HTML 这类照旧抛错。
        png, note = ensure_png(png)
        if note:
            converted.append((out.name, note))
        out.parent.mkdir(parents=True, exist_ok=True)
        # 先写 .part 再原子替换：中途断电不会留下半张图被下次当成「已有」跳过
        tmp = out.with_name(out.name + ".part")
        tmp.write_bytes(png)
        tmp.replace(out)
        real = _real_size(out)
        if real:
            sizes[f"{real[0]}x{real[1]}"] = sizes.get(f"{real[0]}x{real[1]}", 0) + 1
        return shot["id"], json.dumps(usage or {}, ensure_ascii=False)

    cancelled = False
    done = 0
    pending: dict = {}          # future -> 目标路径
    started_at: dict = {}       # 文件名 -> 提交时刻，心跳用
    it = iter(todo)
    pool = ThreadPoolExecutor(max_workers=workers)

    def submit_next() -> bool:
        """提交下一张；没有待办就返回 False。完成一张补一张，槽位不留空。"""
        try:
            shot, out = next(it)
        except StopIteration:
            return False
        pending[pool.submit(one, shot, out)] = out
        started_at[out.name] = time.time()
        return True

    def finish(fu) -> None:
        nonlocal done, ok
        out = pending.pop(fu)
        started_at.pop(out.name, None)
        if fu.cancelled():
            return          # 还在队列里就被取消，没真发起过，不算账
        done += 1
        try:
            fu.result()
            ok += 1
            _log(f"  [{done}/{len(todo)}] OK  {out.name}")
        except Exception as exc:  # 单张失败不拖垮整批
            detail = str(exc).strip() or type(exc).__name__
            failed.append((out.name, detail[:2000]))
            head, *rest = detail.splitlines()
            _log(f"  [{done}/{len(todo)}] FAIL {out.name} — {head[:200]}")
            for line in rest:
                _log(f"        {line.strip()[:300]}")
        if on_progress is not None:
            on_progress(done, len(todo), out.name)

    try:
        for _ in range(min(workers, len(todo))):
            submit_next()
        last_report = time.time()
        while pending:
            if cancel is not None and cancel():
                cancelled = True
                _log(f"[images] 收到停止：不再发起新的，等已在跑的 {len(pending)} 个请求"
                     f"返回（单张最长 {img['timeout_s']}s×重试）；已出的图都保留")
                break
            finished, _pending = wait(
                list(pending), timeout=POLL_S, return_when=FIRST_COMPLETED)
            if not finished:
                # 一直没有回音：定期报一行「还在跑」，别让人对着不动的进度条猜
                if time.time() - last_report >= HEARTBEAT_S:
                    # 报「等得最久」的那张：提交时刻最小的
                    name, started = min(started_at.items(), key=lambda kv: kv[1])
                    _log(f"  … 仍在跑：{len(pending)} 个请求在路上，"
                         f"最久的是 {name} 已等 {int(time.time() - started)}s"
                         f"（单张超时上限 {img['timeout_s']}s，超过会重试）")
                    last_report = time.time()
                continue
            last_report = time.time()
            for fu in finished:
                finish(fu)
                if not cancelled:
                    submit_next()
    finally:
        pool.shutdown(wait=True, cancel_futures=True)

    # 取消时已经开始的那几张最终会跑完、图也落盘了，补记它们——
    # 否则日志说「完成 0 张」，而 images/ 里凭空多出几张图，账对不上。
    for fu in list(pending):
        finish(fu)

    if cancelled:
        _log(f"[images] 已停止：完成 {ok} 张，失败 {len(failed)} 张，"
             f"{len(todo) - done} 张未发起")
    elif failed:
        _log(f"[images] {len(failed)} 张失败，明细：")
        for name, detail in failed:
            lines = detail.splitlines() or [""]
            _log(f"  ✗ {name} — {lines[0].strip()[:300]}")
            for line in lines[1:]:
                _log(f"      {line.strip()[:300]}")
        _log("[images] 失败的那几张可以在 S4 详情页改词后「保存并重出这一张」，"
             "或直接再点一次出图（已出的不会重跑）")
    else:
        _log(f"[images] 全部成功：{ok}/{len(todo)}")

    if converted:
        shown = "、".join(f"{n} {note}" for n, note in converted[:6])
        more = f" 等 {len(converted)} 张" if len(converted) > 6 else ""
        _log(f"[images] 其中 {len(converted)} 张上游回的不是 PNG（WebP 等），"
             f"已无损转成 PNG 落盘：{shown}{more}")

    # -- Phase B：出图后画面复核（违规的镜删图重出一次） --
    review_info: dict = {}
    if review and not dry_run and not cancelled:
        from . import review as review_mod
        cfg_review = (cfg.get("image") or {}).get("review") or {}
        if cfg_review.get("enabled", True):
            rep = review_mod.review_images(
                project,
                max_distance=int(cfg_review.get("ahash_max_distance", 5)),
                face_check=bool(cfg_review.get("face_check", True)),
                log=_log)
            review_info = rep
            rerendered: list[str] = []
            seen: set[int] = set()
            for f_ in rep["failures"]:
                sid = f_.get("shot_id")
                if sid is None or sid in seen:
                    continue
                seen.add(sid)
                try:
                    regenerate_one(project, int(sid))
                    rerendered.append(project.image_path(int(sid)).name)
                except Exception as exc:  # 重出失败：进 failed，不死循环
                    failed.append((project.image_path(int(sid)).name,
                                   f"复核重出失败：{exc}"))
            if rerendered:
                rep2 = review_mod.review_images(
                    project,
                    max_distance=int(cfg_review.get("ahash_max_distance", 5)),
                    face_check=bool(cfg_review.get("face_check", True)),
                    log=_log)
                for f_ in rep2["failures"]:
                    if f_.get("file") in rerendered:
                        failed.append((f_["file"], f_["detail"]))
                review_info = rep2

    # 按「实际发起过的张数」计费；取消时不会把没跑的算进去
    spent = round((ok + len(failed)) * cfg["cost"]["cny_per_image"], 2)
    project.mark("images", ok=ok, failed=len(failed), sizes=sizes,
                 spent_cny=spent, cancelled=cancelled, converted=len(converted),
                 review_failures=len(review_info.get("failures", [])),
                 review_warnings=len(review_info.get("warnings", [])))
    return {"total": len(shots), "todo": len(todo), "skipped": skipped,
            "ok": ok, "failed": len(failed), "errors": failed,
            "real_sizes": sizes, "spent_cny": spent, "cancelled": cancelled,
            "converted": len(converted), "review": review_info}


def regenerate_one(project: Project, idx: int) -> dict:
    """单张重出：只重生成指定镜，不碰其它已有图片。

    不经过 run() 的 skip_existing，所以旧图不用先删；生图失败时旧图原样保留
    （只在拿到合法 PNG 后才 write_bytes 覆盖），不会把已有成果弄丢。
    """
    cfg = load_raw()
    img = cfg["image"]
    project.require(project.shots)
    board = json.loads(project.shots.read_text(encoding="utf-8"))
    match = [s for s in board["shots"] if s["id"] == idx]
    if not match:
        raise ValueError(f"第 {idx} 镜不在 shots.json 里")
    shot = match[0]
    if not shot.get("final_prompt"):
        raise ValueError(f"第 {idx} 镜没有英文画面描述，先跑通 shots 阶段")
    if not img.get("api_key"):
        raise RuntimeError("没配 image.api_key，无法出图")

    png, usage = image_generation(
        base_url=img["base_url"], api_key=img["api_key"], model=img["model"],
        prompt=shot["final_prompt"], size=img["size"], quality=img["quality"],
        timeout_s=img["timeout_s"], retries=img["max_retries"],
    )
    out = project.image_path(idx)
    # 上游可能 200 但回的是 WAV / HTML / 错误 JSON（2026-11-17 实测到 WAV）；
    # 也可能回 WebP（真图片，转成 PNG 收下）。两种都在 ensure_png 里分流。
    try:
        if png is None:
            raise NetError("没拿到图片字节（响应里既没有 b64_json 也没有 url）")
        png, note = ensure_png(png)
    except NetError as exc:
        # 有过旧图就说旧图没被动过——重出一张失败不该让人以为图丢了。
        tail = (f"旧图保持原样（{out.name} 未被覆盖）" if out.is_file()
                else "这一镜仍然是未出图状态")
        raise NetError(f"第 {idx} 镜没拿到 PNG：{exc}；{tail}") from exc
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.name + ".part")
    tmp.write_bytes(png)
    tmp.replace(out)
    real = _real_size(out)
    return {"id": idx, "file": str(out), "real_size": list(real) if real else None,
            "usage": usage or {}, "converted": note}
