"""沿用原数据目录的升级与恢复。

线上旧版本是用有缺陷的扁平 HTML 布局构建的（``output/pages/<id>.html``，
``with_suffix`` 会让 ``guide.v1`` / ``guide.v2`` 指向同一个文件）。本模块在
应用启动时扫描 ``builds/`` 下留存的构建目录，用提交时快照下来的 Markdown 与
公共片段**重新渲染**，恢复成每页独占目录的新布局：

  * 保留原构建 ID、版本号（``published_id``）与页面链接（页面 id 不变）
  * 页面源文仍在          -> 重新渲染，纠正从更早基准版带过来的错页
  * 源文缺失              -> 该页标记为不可用（阅读时返回 404 并说明原因），
                            其他页面照常浏览，不影响整站
  * 已是新布局（format 2）-> 只修补缺失/不可用的页面，正常构建完全跳过

恢复按构建逐个隔离，单个构建的任何异常都不会拖垮其他构建或线上服务。
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from typing import Any

from . import builder, storage
from .builder import BuildError, extract_title, render_page, sha256_bytes
from .storage import LAYOUT_VERSION, Paths, connect, now_iso


def upgrade_data_dir(paths: Paths) -> dict[str, Any]:
    """扫描数据目录并恢复所有历史构建。返回汇总信息（主要用于测试/日志）。"""
    summary: dict[str, Any] = {"recovered": [], "skipped": [], "failed": []}
    if not paths.builds.is_dir():
        return summary

    build_dirs = sorted(
        (p for p in paths.builds.iterdir() if p.is_dir() and p.name.isdigit()),
        key=lambda p: int(p.name),
    )
    for build_dir in build_dirs:
        build_id = int(build_dir.name)
        try:
            changed = _recover_one(paths, build_id, build_dir)
            (summary["recovered"] if changed else summary["skipped"]).append(build_id)
        except Exception as exc:  # 单个构建失败不影响其他构建与线上版
            summary["failed"].append({"build_id": build_id, "error": repr(exc)})

    _sync_db_rows(paths, build_dirs)
    return summary


# --------------------------------------------------------------------------- #
# 单构建恢复
# --------------------------------------------------------------------------- #

def _recover_one(paths: Paths, build_id: int, build_dir: Path) -> bool:
    """恢复单个构建目录。返回是否写入了新产物。"""
    manifest_file = build_dir / "manifest.json"
    try:
        manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        manifest = None

    sources = build_dir / "sources"
    pages_root = sources / "pages"
    fragments_root = sources / "fragments"
    have_sources = pages_root.is_dir()

    if manifest is not None and _manifest_format(manifest) >= LAYOUT_VERSION:
        # 新布局：只修补缺失 HTML 或被标记不可用、但源文现已存在的页面
        return _repair_v2(paths, build_id, manifest, pages_root, fragments_root)

    legacy_pages = {
        p["id"]: p for p in (manifest or {}).get("pages", []) if p.get("id")
    }
    if not have_sources:
        # 没有恢复所需的源码：保留页面清单但全部标记不可用
        return _emit_unavailable(build_id, build_dir, manifest, legacy_pages)

    fragments, bad_fragments = _load_fragments_tolerant(fragments_root)
    page_entries: list[dict[str, Any]] = []
    rendered: list[tuple[Path, str]] = []  # (目标文件, HTML)

    for page_path in builder.discover_pages(pages_root):
        page_id = builder.page_id_of(page_path, pages_root)
        raw = page_path.read_bytes()
        source_hash = sha256_bytes(raw)
        try:
            text = page_path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            page_entries.append(
                _unavailable_entry(
                    page_id, legacy_pages, source_hash, "页面源文不是合法的 UTF-8 文本"
                )
            )
            continue

        refs = storage.FRAGMENT_RE.findall(text)
        missing = [r for r in refs if r not in fragments]
        blocked = [r for r in refs if r in bad_fragments]
        if missing:
            reason = f"缺少恢复所需的公共片段: {', '.join(missing)}"
        elif blocked:
            reason = f"公共片段存在嵌套引用，无法恢复: {', '.join(blocked)}"
        else:
            reason = ""

        fragment_hash = sha256_bytes(
            b"\x00".join(fragments[r].encode("utf-8") for r in refs if r in fragments)
        )
        if reason:
            page_entries.append(
                _unavailable_entry(page_id, legacy_pages, source_hash, reason)
            )
            continue

        try:
            html = render_page(text, fragments)
        except BuildError as exc:
            page_entries.append(
                _unavailable_entry(page_id, legacy_pages, source_hash, str(exc))
            )
            continue

        target = builder.output_path(build_dir / "output", page_id)
        rendered.append((target, html))
        page_entries.append(
            {
                "id": page_id,
                "title": extract_title(text, page_id),
                "available": True,
                "source_hash": source_hash,
                "fragment_hash": fragment_hash,
                "fragments": refs,
            }
        )

    # 旧清单里有、但源文已缺失的页面：链接保留，标记不可用（阅读返回 404）
    recovered_ids = {e["id"] for e in page_entries}
    for page_id, info in legacy_pages.items():
        if page_id not in recovered_ids:
            page_entries.append(
                _unavailable_entry(
                    page_id,
                    legacy_pages,
                    info.get("source_hash", ""),
                    "页面 Markdown 源文已缺失，无法恢复正文",
                )
            )
    page_entries.sort(key=lambda e: e["id"])

    new_manifest = {
        "format": LAYOUT_VERSION,
        "build_id": build_id,
        "baseline_id": (manifest or {}).get("baseline_id"),
        "created_at": (manifest or {}).get("created_at") or now_iso(),
        "recovered_at": now_iso(),
        "pages": page_entries,
    }
    _atomic_write_output(build_dir, rendered, new_manifest)
    return True


def _repair_v2(
    paths: Paths,
    build_id: int,
    manifest: dict[str, Any],
    pages_root: Path,
    fragments_root: Path,
) -> bool:
    """新布局构建的增量修补：只重建缺失或不可用且源文可恢复的页面。"""
    fragments, bad_fragments = _load_fragments_tolerant(fragments_root)
    rendered: list[tuple[Path, str]] = []
    changed = False
    out_root = paths.output(build_id)

    for entry in manifest.get("pages", []):
        page_id = entry.get("id")
        if not page_id:
            continue
        target = paths.page_html(build_id, page_id)
        if entry.get("available", True) and target.is_file():
            continue  # 正常页面：不动
        source_path = pages_root / Path(page_id + ".md")
        if not pages_root.is_dir() or not source_path.is_file():
            continue  # 仍然没有源码，维持不可用状态
        try:
            text = source_path.read_text(encoding="utf-8")
            refs = storage.FRAGMENT_RE.findall(text)
            if any(r not in fragments for r in refs) or any(
                r in bad_fragments for r in refs
            ):
                continue
            html = render_page(text, fragments)
        except (UnicodeDecodeError, BuildError):
            continue
        rendered.append((target, html))
        entry.update(
            {
                "available": True,
                "unavailable_reason": None,
                "title": extract_title(text, page_id),
                "source_hash": sha256_bytes(source_path.read_bytes()),
                "fragment_hash": sha256_bytes(
                    b"\x00".join(
                        fragments[r].encode("utf-8") for r in refs if r in fragments
                    )
                ),
                "fragments": refs,
            }
        )
        changed = True

    if changed:
        staging = build_dir_staging(out_root)
        for target, html in rendered:
            final = staging / target.relative_to(out_root)
            final.parent.mkdir(parents=True, exist_ok=True)
            final.write_text(html, encoding="utf-8")
        _replace_dir(staging, out_root)
        paths.manifest(build_id).write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    return changed


def _emit_unavailable(
    build_id: int,
    build_dir: Path,
    manifest: dict[str, Any] | None,
    legacy_pages: dict[str, dict],
) -> bool:
    """源码整体缺失：清单中的页面一律标记不可用，站点其余构建照常服务。"""
    entries = [
        _unavailable_entry(
            page_id,
            legacy_pages,
            info.get("source_hash", ""),
            "页面 Markdown 源文已缺失，无法恢复正文",
        )
        for page_id, info in sorted(legacy_pages.items())
    ]
    if not entries:
        return False
    new_manifest = {
        "format": LAYOUT_VERSION,
        "build_id": build_id,
        "baseline_id": (manifest or {}).get("baseline_id"),
        "created_at": (manifest or {}).get("created_at") or now_iso(),
        "recovered_at": now_iso(),
        "pages": entries,
    }
    _atomic_write_output(build_dir, [], new_manifest)
    return True


# --------------------------------------------------------------------------- #
# 辅助
# --------------------------------------------------------------------------- #

def _manifest_format(manifest: dict[str, Any]) -> int:
    try:
        return int(manifest.get("format", 1))
    except (TypeError, ValueError):
        return 1


def _load_fragments_tolerant(
    fragments_root: Path,
) -> tuple[dict[str, str], set[str]]:
    """恢复模式下片段问题不判整站失败：坏片段只影响引用它的页面。"""
    fragments: dict[str, str] = {}
    bad: set[str] = set()
    if not fragments_root.is_dir():
        return fragments, bad
    for fp in sorted(fragments_root.glob("*.md")):
        try:
            text = fp.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            bad.add(fp.name)
            continue
        if storage.FRAGMENT_RE.findall(text):
            bad.add(fp.name)  # 嵌套片段无法展开
        fragments[fp.name] = text
    return fragments, bad


def _unavailable_entry(
    page_id: str,
    legacy_pages: dict[str, dict],
    source_hash: str,
    reason: str,
) -> dict[str, Any]:
    old = legacy_pages.get(page_id, {})
    return {
        "id": page_id,
        "title": old.get("title") or page_id.split("/")[-1],
        "available": False,
        "unavailable_reason": reason,
        "source_hash": source_hash,
        "fragment_hash": old.get("fragment_hash", ""),
        "fragments": old.get("fragments", []),
    }


def build_dir_staging(out_root: Path) -> Path:
    return out_root.parent / f".output.recover.{os.getpid()}"


def _atomic_write_output(
    build_dir: Path,
    rendered: list[tuple[Path, str]],
    new_manifest: dict[str, Any],
) -> None:
    """在暂存目录写完整新站点，再整体替换 output，中途失败不碰线上产物。"""
    out_root = build_dir / "output"
    staging = build_dir_staging(out_root)
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    for target, html in rendered:
        final = staging / target.relative_to(out_root)
        final.parent.mkdir(parents=True, exist_ok=True)
        final.write_text(html, encoding="utf-8")
    _replace_dir(staging, out_root)
    # 清单在构建目录顶层（不在 output 内），先备份旧清单再原子替换
    manifest_file = build_dir / "manifest.json"
    _backup_legacy_manifest(manifest_file)
    manifest_file.write_text(
        json.dumps(new_manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _replace_dir(staging: Path, out_root: Path) -> None:
    """os.replace 整体替换目录；旧产物先改名再删，降低半成品可见窗口。"""
    if out_root.exists() or out_root.is_symlink():
        tombstone = out_root.parent / f".output.old.{os.getpid()}"
        shutil.rmtree(tombstone, ignore_errors=True)
        os.replace(out_root, tombstone)
    else:
        tombstone = None
    os.replace(staging, out_root)
    if tombstone is not None:
        shutil.rmtree(tombstone, ignore_errors=True)


def _backup_legacy_manifest(manifest_file: Path) -> None:
    if not manifest_file.is_file():
        return
    backup = manifest_file.with_suffix(".legacy.json")
    try:
        if not backup.exists():
            shutil.copyfile(manifest_file, backup)
    except OSError:
        pass


def _sync_db_rows(paths: Paths, build_dirs: list[Path]) -> None:
    """数据库缺失/重建后，按磁盘上的构建目录补回记录，版号保持不变。"""
    conn = connect(paths.db_file)
    try:
        max_id = 0
        for build_dir in build_dirs:
            build_id = int(build_dir.name)
            max_id = max(max_id, build_id)
            existing = storage.get_build(conn, build_id)
            try:
                manifest = storage.load_manifest(build_dir)
            except (FileNotFoundError, json.JSONDecodeError):
                manifest = None
            if existing is None:
                status = "PUBLISHED" if manifest is not None else "FAILED"
                conn.execute(
                    """
                    INSERT INTO builds(id, status, baseline_id, error,
                                       rebuilt_pages, reused_count,
                                       page_count, created_at, finished_at)
                    VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        build_id,
                        status,
                        (manifest or {}).get("baseline_id"),
                        None if manifest else "构建记录缺失且无产物清单",
                        "[]",
                        0,
                        len((manifest or {}).get("pages", [])),
                        (manifest or {}).get("created_at") or now_iso(),
                        now_iso(),
                    ),
                )
            elif manifest is not None:
                conn.execute(
                    "UPDATE builds SET page_count=? WHERE id=?",
                    (len(manifest.get("pages", [])), build_id),
                )
        # 让后续 AUTOINCREMENT 从历史最大 ID 之后继续，避免新构建撞号
        if max_id:
            conn.execute(
                "INSERT OR REPLACE INTO sqlite_sequence(name, seq) VALUES('builds', ?)",
                (max_id,),
            )
        if storage.get_published_id(conn) is None:
            cur = paths.current_dir()
            if cur is not None and cur.name.isdigit():
                conn.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES('published_id', ?)",
                    (cur.name,),
                )
        conn.commit()
    finally:
        conn.close()
