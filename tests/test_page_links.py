"""回归测试：页面链接与正文一一对应，删除即 404。

旧实现用 ``Path.with_suffix('.html')`` 扁平命名产物：
  * guide.v1.md / guide.v2.md 都渲染到 guide.html —— 两个链接同一份正文；
  * setup.html/notes.md 与 setup.md 发生文件/目录冲突，整版发布失败。
新版改为每页独占目录 output/pages/<id>/index.html。
"""
import io
import zipfile

import pytest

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


COLLIDING_PAGES = {
    "pages/guide.v1.md": "# 指南 v1\n\n这是 guide.v1 独有的正文。\n",
    "pages/guide.v2.md": "# 指南 v2\n\n这是 guide.v2 独有的正文。\n",
    "pages/setup.md": "# 安装\n\nsetup 页面正文。\n",
    "pages/setup.html/notes.md": "# 安装备注\n\nnotes 页面正文。\n",
    "fragments/footer.md": "公共页脚。\n",
}


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("SYNC_BUILDS", "1")
    app = create_app(data_dir=tmp_path / "data")
    app.config["SYNC_BUILDS"] = True
    return app.test_client()


def test_dot_suffix_pages_render_to_distinct_files(client):
    resp = upload(client, COLLIDING_PAGES)
    assert resp.status_code == 200

    v1 = client.get("/view/guide.v1").get_data(as_text=True)
    v2 = client.get("/view/guide.v2").get_data(as_text=True)
    assert "guide.v1 独有的正文" in v1
    assert "guide.v2 独有的正文" in v2
    # 两个链接绝不能再打开同一份正文
    assert "guide.v2 独有的正文" not in v1
    assert "guide.v1 独有的正文" not in v2


def test_setup_md_and_setup_html_notes_publish_together(client):
    upload(client, COLLIDING_PAGES)
    setup = client.get("/view/setup")
    notes = client.get("/view/setup.html/notes")
    assert setup.status_code == 200
    assert notes.status_code == 200
    assert "setup 页面正文" in setup.get_data(as_text=True)
    assert "notes 页面正文" in notes.get_data(as_text=True)


def test_output_layout_is_one_directory_per_page(client, tmp_path):
    upload(client, COLLIDING_PAGES)
    pages_root = tmp_path / "data" / "current" / "output" / "pages"
    assert (pages_root / "guide.v1" / "index.html").is_file()
    assert (pages_root / "guide.v2" / "index.html").is_file()
    assert (pages_root / "setup" / "index.html").is_file()
    assert (pages_root / "setup.html" / "notes" / "index.html").is_file()
    # 旧的扁平碰撞文件不再产生
    assert not (pages_root / "guide.html").exists()


def test_deleted_page_returns_404_and_its_old_link_is_dead(client):
    upload(client, COLLIDING_PAGES)
    assert client.get("/view/guide.v2").status_code == 200

    v2 = dict(COLLIDING_PAGES)
    del v2["pages/guide.v2.md"]
    upload(client, v2)

    gone = client.get("/view/guide.v2")
    assert gone.status_code == 404
    assert "已从手册中删除" in gone.get_data(as_text=True)
    # 同版号下幸存的页面不受影响，且正文仍然正确
    v1 = client.get("/view/guide.v1")
    assert v1.status_code == 200
    assert "guide.v1 独有的正文" in v1.get_data(as_text=True)


def test_republish_same_content_keeps_every_link_distinct(client):
    upload(client, COLLIDING_PAGES)
    upload(client, dict(COLLIDING_PAGES))  # 零改动全复用
    v1 = client.get("/view/guide.v1").get_data(as_text=True)
    v2 = client.get("/view/guide.v2").get_data(as_text=True)
    assert "guide.v1 独有的正文" in v1 and "guide.v2 独有的正文" not in v1
    assert "guide.v2 独有的正文" in v2 and "guide.v1 独有的正文" not in v2


def test_index_lists_all_pages_with_working_links(client):
    upload(client, COLLIDING_PAGES)
    home = client.get("/").get_data(as_text=True)
    for pid in ("guide.v1", "guide.v2", "setup", "setup.html/notes"):
        assert f"/view/{pid}" in home
