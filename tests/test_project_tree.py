"""Projects the user makes, nests, renames and archives (#397, AS-04)."""
import db
import gsync
import projects
import server
from support import FakeTasks, Sandbox
from test_sync_incremental import connected


def _id(name):
    return next(p["id"] for p in db.list_projects(include_archived=True) if p["name"] == name)


def _expect_error(fn, words):
    try:
        fn()
    except db.ProjectError as e:
        assert words in str(e), str(e)
    else:
        raise AssertionError(f"no error ({words})")


def test_create_nest_and_list_as_a_tree():
    with Sandbox(copy_real=False):
        projects.create("転職")
        es = projects.create("ES", parent="転職", description="エントリーシート")
        assert es["parent"] == "転職" and es["path"] == "転職 / ES" and es["depth"] == 1
        projects.create("面接", parent=str(_id("転職")))  # the screen sends the parent's id
        projects.create("Warframe")
        names = [p["name"] for p in db.list_projects()]
        assert names.index("転職") + 1 == names.index("ES") and names.index("ES") + 1 == names.index("面接"), names
        # The same name (case, spaces and width ignored) or a name meaning 未分類 is refused.
        _expect_error(lambda: projects.create("ｅｓ"), "もうあります")
        _expect_error(lambda: projects.create("未分類"), "未分類")
        _expect_error(lambda: projects.create("  "), "空")
        _expect_error(lambda: projects.create("X", parent="ない"), "見つかりません")
        # The model sees the parent, in the router's list and the project context.
        assert "ES (in 転職)" in server.brain._router_prompt(__import__("datetime").date(2026, 12, 26))
        assert "- ES（転職 の中）: エントリーシート" in projects.context_lines()


def test_a_parent_cannot_make_a_loop():
    with Sandbox(copy_real=False):
        projects.create("A")
        projects.create("B", parent="A")
        projects.create("C", parent="B")
        _expect_error(lambda: projects.update(_id("A"), parent="C", cfg={}), "子孫")
        _expect_error(lambda: projects.update(_id("A"), parent="A", cfg={}), "自分自身")
        assert projects.update(_id("C"), parent="", cfg={})["parent"] is None
        assert projects.update(_id("C"), parent="A", cfg={})["path"] == "A / C"


def test_tasks_of_a_parent_include_its_children():
    with Sandbox(copy_real=False) as sb:
        projects.create("転職")
        projects.create("ES", parent="転職")
        db.add_task("A社のES提出", project="ES")
        db.add_task("自己分析", project="転職")
        db.add_task("牛乳を買う")
        assert [t["title"] for t in db.list_tasks(project="転職")] == ["自己分析"]
        assert {t["title"] for t in db.list_tasks(project="転職", children=True)} == {"A社のES提出", "自己分析"}
        out = sb.skill("/tasks 転職")["reply"]
        assert "【転職】" in out and "【転職 / ES】" in out and "牛乳" not in out, out


def test_rename_follows_into_the_hub_and_the_google_list():
    with Sandbox(copy_real=False), connected():
        fake = FakeTasks().install()
        projects.create("ポートフォリオ")
        db.add_task("トップページ", project="ポートフォリオ")
        gsync.sync_once()
        lid = db.get_project(_id("ポートフォリオ"))["glist_id"]
        assert fake.lists[lid]["title"] == "ポートフォリオ"
        with db.connect() as con:
            con.execute("INSERT INTO agent_notices(project, from_agent, message, created_at, expires_at) "
                        "VALUES('ポートフォリオ', 'claude', 'x', '2026-01-01', '2999-01-01')")
        projects.update(_id("ポートフォリオ"), name="Portfolio", cfg={})
        with db.connect() as con:
            assert con.execute("SELECT project FROM agent_notices").fetchone()[0] == "Portfolio"
        gsync.sync_once()
        assert fake.lists[lid]["title"] == "Portfolio"
        names = [p["name"] for p in db.list_projects()]
        assert "Portfolio" in names and "ポートフォリオ" not in names, "the Google list is not imported again"
        # A list renamed in Google ToDo is not renamed back.
        fake.lists[lid]["title"] = "Google 側の名前"
        gsync.sync_once()
        assert fake.lists[lid]["title"] == "Google 側の名前"


def test_names_from_config_and_unity_stay():
    with Sandbox(copy_real=False):
        db.sync_projects({"extra_projects": [{"name": "就活"}]})
        _expect_error(lambda: projects.update(_id("就活"), name="就職", cfg={"extra_projects": [{"name": "就活"}]}),
                      "extra_projects")
        projects.create("一時")
        projects.create("二時")
        _expect_error(lambda: projects.update(_id("一時"), name="二時", cfg={}), "もうあります")


def test_archive_needs_no_open_tasks_and_a_new_task_brings_it_back():
    with Sandbox(copy_real=False):
        projects.create("旧イベント")
        projects.create("子", parent="旧イベント")
        t = db.add_task("景品を送る", project="旧イベント")
        _expect_error(lambda: projects.update(_id("旧イベント"), archived=True, cfg={}), "1 件")
        db.update_task(t["id"], status="done")
        projects.update(_id("旧イベント"), archived=True, cfg={})
        assert "旧イベント" not in [p["name"] for p in db.list_projects()]
        assert db.get_project(_id("子"))["parent"] is None, "its child moves up instead of hiding"
        db.add_task("お礼のメール", project="旧イベント")
        assert "旧イベント" in [p["name"] for p in db.list_projects()]


def test_project_command():
    with Sandbox(copy_real=False) as sb:
        say = lambda text: sb.skill(text)["reply"]
        assert "作ったよ" in say("/project new 転職")
        assert "「転職 / ポートフォリオ」を作ったよ" in say("/project new ポートフォリオ #転職")
        assert "もうあります" in say("/project new 転職")
        out = say("/project")
        assert "転職" in out and "  └ ポートフォリオ" in out, out
        assert "親を外した" in say("/project parent ポートフォリオ #なし")
        assert "下に入れた" in say("/project parent ポートフォリオ #転職")
        assert "「ポートフォリオ」を「作品集」に変えた" in say("/project rename ポートフォリオ => 作品集")
        assert "アーカイブした" in say("/project archive 作品集")
        assert "作品集" not in say("/project") and "作品集（アーカイブ）" in say("/project all")
        assert "戻した" in say("/project restore 作品集")
        assert "見つからない" in say("/project parent ない #転職")


def test_screen_routes():
    with Sandbox(copy_real=False):
        post = server.POST[0]
        assert post["/api/admin/project/create"].syncs
        p = post["/api/admin/project/create"].handler({"name": "転職", "parent": ""})
        c = post["/api/admin/project/create"].handler({"name": "ES", "parent": str(p["id"])})
        assert c["path"] == "転職 / ES"
        r = post["/api/admin/project"].handler({"id": c["id"], "name": "ES提出", "parent": ""})
        assert r["name"] == "ES提出" and r["parent"] is None
        r = post["/api/admin/project"].handler({"id": c["id"], "description": "メモ"})
        assert r["name"] == "ES提出" and r["description"] == "メモ", "keys left out stay as they are"
        assert server.failure(db.ProjectError("だめ"))[0] == 400
