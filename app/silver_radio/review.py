"""出图后画面级复核（Phase B，2026-12-03 新增）。

**为什么需要**：S4 以前只验「文件在不在、像素是多少」，不看画面内容。
同一张脸换来换去、两部剧用同一张图、同一部剧里两镜构图一模一样，
程序都看不出来——这正是审计 R4。

**三项检查**（都在出图落盘之后跑，`images.run()` 末尾自动跑一次，
也可以单独 `run.bat review <剧>`）：

1. **剧内重复构图**：本剧所有图片两两比平均哈希（aHash），汉明距离
   ≤ `image.review.ahash_max_distance`（默认 5/64 位）算重复。
2. **跨剧重复图片**：本剧每张图 vs 工作区其它剧 `images/*.png` 的 aHash，
   距离 ≤ 阈值算重复（上一部剧的图又拿来用了）。
3. **正脸检测**：画面里出现正脸（直视镜头）就报——本频道规则是四分之三侧脸
   或背影为主，正脸只在情绪必须时用，默认不该出现。

**依赖说明（不静默加硬依赖）**：

* 哈希只用 Pillow（`image` 可选依赖，本来出图就需要它；没有 Pillow 时
  哈希检查跳过并记 warn，不拦出图）。
* 正脸检测只用 OpenCV（`face` 可选依赖，`pyproject.toml` 里单独列）。
  没装时这一项跳过并记 warn，不拦出图、不报错——装了才启用。
* 命中处理在调用方（`images.run()`）：违规的镜删图重出一次；重出后
  仍然违规的，进 `failed` 清单走正常失败流程（不无限循环）。
"""
from __future__ import annotations

from pathlib import Path

from .project import Project

#: aHash 用 8×8 灰度均值：64 位里差几位都算同一张图的轻微改动。
HASH_SIZE = 8


def ahash(path: Path, hash_size: int = HASH_SIZE) -> int | None:
    """平均哈希（只要 Pillow）。返回 64 位整数；读不出来返回 None。"""
    try:
        from PIL import Image
    except ImportError:
        return None
    try:
        with Image.open(path) as im:
            resample = getattr(Image, "LANCZOS", Image.BICUBIC)
            small = im.convert("L").resize((hash_size, hash_size), resample)
            pixels = list(small.getdata())
    except Exception:
        return None
    avg = sum(pixels) / len(pixels)
    bits = 0
    for px in pixels:
        bits = (bits << 1) | (1 if px >= avg else 0)
    return bits


def hamming(a: int, b: int) -> int:
    """两个哈希的汉明距离：0 = 同一张图，越大越不像。"""
    return bin(a ^ b).count("1")


def _detect_frontal_faces(path: Path, *, min_size: int = 120,
                          min_neighbors: int = 6) -> int | None:
    """正脸个数。没装 OpenCV 返回 None（调用方记 warn，不拦）。

    只认 Haar 正脸级联：侧脸、背影基本不触发，正对镜头的脸才会命中。
    误报可能有（海报、画中画），所以这一项只在装了 OpenCV 的机器上启用，
    且命中后只重出一次、不是死循环。
    """
    try:
        import cv2
    except ImportError:
        return None
    try:
        cascade_path = Path(cv2.data.haarcascades) / "haarcascade_frontalface_default.xml"
        if not cascade_path.is_file():
            return None
        img = cv2.imread(str(path))
        if img is None:
            return None
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        faces = cv2.CascadeClassifier(str(cascade_path)).detectMultiScale(
            gray, scaleFactor=1.1, minNeighbors=min_neighbors,
            minSize=(min_size, min_size))
        return len(faces)
    except Exception:
        return None


def _shot_id_of(path: Path) -> int | None:
    """`images/012.png` → 12；名字不是数字时返回 None。"""
    try:
        return int(path.stem)
    except (TypeError, ValueError):
        return None


def review_images(project: Project, *, max_distance: int = 5,
                  face_check: bool = True, log=print) -> dict:
    """复核本剧 `images/` 下全部图片。

    返回 {"checked": N, "failures": [...], "warnings": [...],
    "face_check": "on" | "skipped: no cv2" | "skipped: no PIL"}。

    failures 每项：{"shot_id", "file", "kind", "detail"}，
    kind 是 "intra_duplicate" / "cross_duplicate" / "front_face" 三种之一。
    """
    failures: list[dict] = []
    warnings: list[str] = []
    face_status = "on" if face_check else "off"

    own = sorted(project.images.glob("*.png")) if project.images.is_dir() else []
    if not own:
        return {"checked": 0, "failures": failures,
                "warnings": ["images/ 里没有图：先跑 S4 出图"],
                "face_check": face_status}

    hashes: dict[Path, int | None] = {}
    for p in own:
        h = ahash(p)
        hashes[p] = h
        if h is None:
            warnings.append(f"{p.name}：读不出像素（没装 Pillow 或文件损坏），"
                            "哈希检查跳过这一张")

    usable = {p: h for p, h in hashes.items() if h is not None}
    if not usable:
        warnings.append("没有一张图能算哈希：Pillow 缺失或图片损坏，重复检查全部跳过")
        return {"checked": len(own), "failures": failures, "warnings": warnings,
                "face_check": "skipped: no PIL"}

    # -- 1. 剧内重复构图：两两比 --
    items = sorted(usable.items(), key=lambda kv: kv[0].name)
    for i, (pa, ha) in enumerate(items):
        for pb, hb in items[i + 1:]:
            if hamming(ha, hb) <= max_distance:
                failures.append({
                    "shot_id": _shot_id_of(pb),
                    "file": pb.name,
                    "kind": "intra_duplicate",
                    "detail": (f"与本剧 {pa.name} 构图重复"
                               f"（aHash 距离 {hamming(ha, hb)} ≤ {max_distance}）"),
                })

    # -- 2. 跨剧重复图片：vs 工作区其它剧的 images/*.png --
    root = project.root.parent
    prev: list[tuple[str, Path, int]] = []  # (剧名, 路径, 哈希)
    if root.is_dir():
        for d in sorted(root.iterdir()):
            if not d.is_dir() or d.name == project.name or d.name.startswith(("_", ".")):
                continue
            imgs = d / "images"
            if not imgs.is_dir():
                continue
            for p in sorted(imgs.glob("*.png")):
                h = ahash(p)
                if h is not None:
                    prev.append((d.name, p, h))
    for p, h in usable.items():
        for drama, pp, ph in prev:
            if hamming(h, ph) <= max_distance:
                failures.append({
                    "shot_id": _shot_id_of(p),
                    "file": p.name,
                    "kind": "cross_duplicate",
                    "detail": (f"与《{drama}》{pp.name} 过于相似"
                               f"（aHash 距离 {hamming(h, ph)} ≤ {max_distance}）"),
                })
                break  # 一张图只要撞上一部旧剧就够了，不用全列出来

    # -- 3. 正脸检测（可选：没装 OpenCV 就跳过） --
    if face_check:
        probed = False
        for p in own:
            n = _detect_frontal_faces(p)
            if n is None:
                continue
            probed = True
            if n > 0:
                failures.append({
                    "shot_id": _shot_id_of(p),
                    "file": p.name,
                    "kind": "front_face",
                    "detail": f"画面里检测到 {n} 张正脸（本频道默认不用正脸；"
                              "误报时改提示词重出，仍命中则人工确认）",
                })
        if not probed:
            face_status = "skipped: no cv2"
            warnings.append("正脸检查已跳过：未安装 opencv-python（可选依赖，"
                            "见 pyproject [project.optional-dependencies] face）；"
                            "想启用：pip install \"StoryFlow[face]\"")

    # 同一镜多项违规只留一项（去重，调用方按 shot_id 重出）。
    seen: set[int | None] = set()
    deduped: list[dict] = []
    for f in failures:
        key = f["shot_id"]
        if key in seen and key is not None:
            continue
        seen.add(key)
        deduped.append(f)
    return {"checked": len(own), "failures": deduped, "warnings": warnings,
            "face_check": face_status}
