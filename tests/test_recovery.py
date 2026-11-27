"""升级恢复测试：沿用原数据目录，从留存的 Markdown/片段纠正历史错页。

模拟线上旧版本（扁平 HTML 布局的缺陷产物 + 空/缺失的数据库），
启动应用后验证：
  * 保留原版号、构建 ID 与页面链接
  * guide.v1/guide.v2 共用文件造成的错页被重新渲染纠正
  * 增量构建复用未改页面的正确 HTML；从旧基准带过来的错页不会再传播
  * 缺少恢复源码的页面只提示该页不可用（404），其他页面照常浏览
"""
import io
import json
import os
import sqlite3
import zipfile

import pytest

from app import storage
from app.web import create_app


def make_zip(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    return buf.getvalue()


def upload(client, files):
    return client.post(
        "/admin",
        data={"package": (io.BytesIO(make_zip(files)), "manual.zip")},
        content_type="multipart/form-data",
        follow_redirects=True,
    )


def make_empty_db(db_path):
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE builds (
            id INTEGER PRIMARY KEY AUTOINCREMENT, status TEXT NOT NULL,
            baseline_id INTEGER, error TEXT, rebuilt_pages TEXT,
            reused_count INTEGER DEFAULT 0, page_count INTEGER DEFAULT 0,
            created_at TEXT NOT NULL, finished_at TEXT);
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        """
    )
    conn.commit()
    conn.close()


def make_legacy_build(
    data_dir,
    build_id,
    baseline_id,
    page_sources: dict[str, str],
    fragment_sources: dict[str, str] | None = None,
    flat_html: dict[str, str] | None = None,
    manifest_pages: list[dict] | None = None,
):
    """按旧版（format 1）磁盘布局手工构造一个历史构建目录。"""
    b = data_dir / "builds" / str(build_id)
    (b / "sources" / "pages").mkdir(parents=True)
    (b / "sources" / "fragments").mkdir(parents=True)
    (b / "output" / "pages").mkdir(parents=True)
    for name, text in page_sources.items():
        (b / "sources" / "pages" / name).write_text(text, encoding="utf-8")
    for name, text in (fragment_sources or {}).items():
        (b / "sources" / "fragments" / name).write_text(text, encoding="utf-8")
    for name, text in (flat_html or {}).items():
        (b / "output" / "pages" / name).write_text(text, encoding="utf-8")
    if manifest_pages is None:
        manifest_pages = [
            {
                "id": name[:-3],
                "title": name,
                "source_hash": "legacy-hash",
                "fragment_hash": "",
                "fragments": [],
            }
            for name in flat_html or {}
        ]
    (b / "manifest.json").write_text(
        json.dumps(
            {
                "build_id": build_id,
                "baseline_id": baseline_id,
                "created_at": f"2026-01-0{build_id}T00:00:00Z",
                "pages": manifest_pages,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return b


@pytest.fixture()
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("SYNC_BUILDS", "1")
    d = tmp_path / "data"
    d.mkdir()
    (d / "builds").mkdir()
    make_empty_db(d / "app.db")
    return d


def boot(data_dir):
    app = create_app(data_dir=data_dir)
    app.config["SYNC_BUILDS"] = True
    return app


def test_recovery_fixes_collided_pages_and_keeps_version_and_links(data_dir):
    page_sources = {
        "guide.v1.md": "# 指南一\n\nv1 独有的正文。\n",
        "guide.v2.md": "# 指南二\n\nv2 独有的正文。\n",
    }
    make_legacy_build(
        data_dir,
        1,
        None,
        page_sources,
        flat_html={"guide.html": "<p>错误：两个链接都显示 v2 正文</p>"},
    )
    os.symlink(data_dir / "builds" / "1", data_dir / "current")

    client = boot(data_dir).test_client()

    # 版号保留
    assert client.get("/healthz").get_json()["published_build"] == 1
    v1 = client.get("/view/guide.v1")
    v2 = client.get("/view/guide.v2")
    assert v1.status_code == 200 and "v1 独有的正文" in v1.get_data(as_text=True)
    assert v2.status_code == 200 and "v2 独有的正文" in v2.get_data(as_text=True)
    assert "错误" not in v1.get_data(as_text=True)

    # 产物与清单升级到新布局，旧清单留备份
    b1 = data_dir / "builds" / "1"
    assert (b1 / "output" / "pages" / "guide.v1" / "index.html").is_file()
    assert (b1 / "output" / "pages" / "guide.v2" / "index.html").is_file()
    manifest = storage.load_manifest(b1)
    assert manifest["format"] == storage.LAYOUT_VERSION
    assert (b1 / "manifest.legacy.json").is_file()

    # 数据库记录按原 ID 补回
    with storage.connect(data_dir / "app.db") as conn:
        assert storage.get_build(conn, 1)["status"] == "PUBLISHED"
        assert storage.get_published_id(conn) == 1


def test_recovery_expands_fragments_and_fixes_inherited_wrong_page_chain(data_dir):
    # 构建 1：片段 + 碰撞错页
    make_legacy_build(
        data_dir,
        1,
        None,
        {"index.md": "# 首页\n\n首页正文。\n<!-- fragment: footer.md -->\n",
         "guide.v1.md": "# g1\n\nAAA 正文。\n",
         "guide.v2.md": "# g2\n\nBBB 正文。\n"},
        fragment_sources={"footer.md": "留存的公共页脚。\n"},
        flat_html={"index.html": "<p>old</p>", "guide.html": "<p>WRONG BBB</p>"},
    )
    # 构建 2（线上版）：增量复用，把构建 1 的错页一路带了过来
    make_legacy_build(
        data_dir,
        2,
        1,
        {"index.md": "# 首页\n\n首页正文。\n<!-- fragment: footer.md -->\n",
         "guide.v1.md": "# g1\n\nAAA 正文。\n",
         "guide.v2.md": "# g2\n\nBBB 正文。\n"},
        fragment_sources={"footer.md": "留存的公共页脚。\n"},
        flat_html={"index.html": "<p>old</p>", "guide.html": "<p>WRONG BBB carried</p>"},
    )
    os.symlink(data_dir / "builds" / "2", data_dir / "current")

    client = boot(data_dir).test_client()
    assert client.get("/healthz").get_json()["published_build"] == 2  # 版号保留

    index = client.get("/view/index").get_data(as_text=True)
    assert "首页正文" in index and "留存的公共页脚" in index  # 片段重新展开
    g1 = client.get("/view/guide.v1").get_data(as_text=True)
    g2 = client.get("/view/guide.v2").get_data(as_text=True)
    assert "AAA 正文" in g1 and "WRONG" not in g1
    assert "BBB 正文" in g2 and "WRONG" not in g2


def test_incremental_build_after_recovery_reuses_corrected_html(data_dir):
    sources = {
        "guide.v1.md": "# g1\n\nAAA 正文。\n",
        "guide.v2.md": "# g2\n\nBBB 正文。\n",
    }
    make_legacy_build(
        data_dir, 1, None, sources,
        flat_html={"guide.html": "<p>WRONG</p>"},
    )
    os.symlink(data_dir / "builds" / "1", data_dir / "current")
    app = boot(data_dir)
    client = app.test_client()

    # 只改 v2，v1 源文不动：v1 必须复用“纠正后”的 HTML 而不是旧错页
    v2 = {
        "pages/guide.v1.md": sources["guide.v1.md"],
        "pages/guide.v2.md": "# g2\n\nBBB 正文（修订）。\n",
    }
    upload(client, v2)
    with storage.connect(data_dir / "app.db") as conn:
        row = storage.get_build(conn, 2)
        assert row["status"] == "PUBLISHED"
        assert json.loads(row["rebuilt_pages"]) == ["guide.v2"]
        assert row["reused_count"] == 1
    g1 = client.get("/view/guide.v1").get_data(as_text=True)
    assert "AAA 正文" in g1 and "WRONG" not in g1
    assert "BBB 正文（修订）" in client.get("/view/guide.v2").get_data(as_text=True)


def test_missing_source_marks_only_that_page_unavailable(data_dir):
    b = make_legacy_build(
        data_dir,
        1,
        None,
        {"ok.md": "# 正常页\n\n可以正常阅读。\n"},  # lost.md 的源文已不在快照里
        flat_html={"ok.html": "<p>old ok</p>", "lost.html": "<p>old lost</p>"},
        manifest_pages=[
            {"id": "ok", "title": "正常页", "source_hash": "a",
             "fragment_hash": "", "fragments": []},
            {"id": "lost", "title": "丢失页", "source_hash": "b",
             "fragment_hash": "", "fragments": []},
        ],
    )
    os.symlink(b, data_dir / "current")

    client = boot(data_dir).test_client()
    lost = client.get("/view/lost")
    assert lost.status_code == 404
    assert "源文已缺失" in lost.get_data(as_text=True)

    ok = client.get("/view/ok")
    assert ok.status_code == 200 and "可以正常阅读" in ok.get_data(as_text=True)

    home = client.get("/").get_data(as_text=True)
    assert "丢失页" in home and "/view/lost" not in home  # 清单保留、无死链接

    manifest = storage.load_manifest(b)
    entries = {p["id"]: p for p in manifest["pages"]}
    assert entries["lost"]["available"] is False
    assert entries["ok"]["available"] is True

    # 源文找回后再次启动，自动修补该页
    (b / "sources" / "pages" / "lost.md").write_text("# 丢失页\n\n正文已找回。\n", encoding="utf-8")
    client2 = boot(data_dir).test_client()
    fixed = client2.get("/view/lost")
    assert fixed.status_code == 200 and "正文已找回" in fixed.get_data(as_text=True)


def test_missing_fragment_only_blocks_referencing_page(data_dir):
    make_legacy_build(
        data_dir,
        1,
        None,
        {
            "with_frag.md": "# 引用页\n\n正文。\n<!-- fragment: gone.md -->\n",
            "plain.md": "# 普通页\n\n不受影响。\n",
        },
        fragment_sources={"footer.md": "还在的片段。\n"},  # gone.md 已丢失
        flat_html={"with_frag.html": "<p>old</p>", "plain.html": "<p>old</p>"},
    )
    os.symlink(data_dir / "builds" / "1", data_dir / "current")

    client = boot(data_dir).test_client()
    blocked = client.get("/view/with_frag")
    assert blocked.status_code == 404
    assert "公共片段" in blocked.get_data(as_text=True)
    plain = client.get("/view/plain")
    assert plain.status_code == 200 and "不受影响" in plain.get_data(as_text=True)


def test_recovery_is_idempotent_and_skips_healthy_new_layout(data_dir):
    sources = {"guide.v1.md": "# g1\n\nAAA。\n", "guide.v2.md": "# g2\n\nBBB。\n"}
    make_legacy_build(
        data_dir, 1, None, sources,
        flat_html={"guide.html": "<p>WRONG</p>"},
    )
    os.symlink(data_dir / "builds" / "1", data_dir / "current")
    app1 = boot(data_dir)
    manifest_after_first = storage.load_manifest(data_dir / "builds" / "1")
    html_after_first = (
        data_dir / "builds" / "1" / "output" / "pages" / "guide.v1" / "index.html"
    ).read_bytes()

    app2 = boot(data_dir)  # 再次启动：不应重写健康页面
    assert storage.load_manifest(data_dir / "builds" / "1") == manifest_after_first
    assert (
        data_dir / "builds" / "1" / "output" / "pages" / "guide.v1" / "index.html"
    ).read_bytes() == html_after_first

    client = app2.test_client()
    assert "AAA。" in client.get("/view/guide.v1").get_data(as_text=True)


def test_new_builds_after_recovery_continue_ids_from_history(data_dir):
    make_legacy_build(
        data_dir, 7, None, {"a.md": "# A\n\nA 正文。\n"},
        flat_html={"a.html": "<p>old</p>"},
    )
    os.symlink(data_dir / "builds" / "7", data_dir / "current")
    client = boot(data_dir).test_client()
    upload(client, {"pages/a.md": "# A\n\nA 正文（新版）。\n"})
    assert client.get("/healthz").get_json()["published_build"] == 8
    with storage.connect(data_dir / "app.db") as conn:
        assert storage.get_build(conn, 7) is not None
        assert storage.get_build(conn, 8)["baseline_id"] == 7
