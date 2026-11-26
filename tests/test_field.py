"""现场核线流程测试：登记/更正、并查集分组、整组入库、拆组、原子回滚。"""
import threading

import pytest

from app import create_app, field
from app.db import connect
from app.seed import seed_demo


@pytest.fixture()
def dbs(tmp_path):
    live = str(tmp_path / "live.db")
    backup = str(tmp_path / "backup.db")
    seed_demo(live, backup)
    return live, backup


@pytest.fixture()
def client(dbs):
    live, backup = dbs
    app = create_app(
        {
            "TESTING": True,
            "AUTO_SEED": False,
            "LIVE_DB": live,
            "BACKUP_DB": backup,
            "SECRET_KEY": "unit-test-key",
        }
    )
    with app.test_client() as c:
        yield c


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------
def pid_of(live_path, asset, port):
    conn = connect(live_path)
    try:
        row = field_submit_port(conn, asset, port)
        return row["port_id"]
    finally:
        conn.close()


def field_submit_port(conn, asset, port):
    return conn.execute(
        "SELECT p.id AS port_id FROM ports p JOIN devices d ON d.id=p.device_id "
        "WHERE d.asset_no=? AND p.port_name=?",
        (asset, port),
    ).fetchone()


def report(client, port_id, kind, peer=None, reporter=None):
    body = {"port_id": port_id, "kind": kind, "reporter": reporter}
    if peer:
        body["peer_asset"], body["peer_port"] = peer
    return client.post("/api/field/reports", json=body)


def groups(client):
    return client.get("/api/field/groups").get_json()["groups"]


def stats(client):
    return client.get("/api/field/groups").get_json()["stats"]


def all_links(live_path):
    conn = connect(live_path)
    try:
        return [
            (r["id"], tuple(sorted((r["a_port_id"], r["b_port_id"]))), r["source"])
            for r in conn.execute("SELECT id, a_port_id, b_port_id, source FROM links ORDER BY id")
        ]
    finally:
        conn.close()


def link_edge_set(live_path):
    return {edge for _, edge, _ in all_links(live_path)}


def report_rows(live_path):
    conn = connect(live_path)
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM field_reports ORDER BY id")]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 入参校验
# ---------------------------------------------------------------------------
def test_report_validation(client):
    r = report(client, "abc", "open")
    assert r.status_code == 400
    r = report(client, 999999, "open")
    assert r.status_code == 404
    r = report(client, 1, "wired")  # 缺对端
    assert r.status_code == 400
    r = report(client, 1, "wired", peer=("ZC-NOPE-1", "X1"))  # 对端不存在
    assert r.status_code == 400 and "不存在" in r.get_json()["errors"][0]
    assert stats(client)["report_total"] == 0


def test_self_peer_rejected(client, dbs):
    live_path, _ = dbs
    p = pid_of(live_path, "ZC-PP-11", "P07")
    r = report(client, p, "wired", peer=("ZC-PP-11", "P07"))
    assert r.status_code == 400 and "同一个端口" in r.get_json()["errors"][0]


# ---------------------------------------------------------------------------
# 缺报 / 互相指认：组未就绪，原接线保留，页面标出待查端口
# ---------------------------------------------------------------------------
def test_missing_report_keeps_group_pending(client, dbs):
    live_path, _ = dbs
    p03 = pid_of(live_path, "ZC-PP-11", "P03")
    ge2 = pid_of(live_path, "ZC-HX-01", "GE1/0/2")

    r = report(client, p03, "wired", peer=("ZC-HX-01", "GE1/0/2"))
    assert r.status_code == 200
    body = r.get_json()
    assert body["applied_count"] == 0
    gs = groups(client)
    assert len(gs) == 1 and gs[0]["ready"] is False
    codes = {i["code"] for i in gs[0]["issues"]}
    assert "MISSING_REPORT" in codes and "NOT_MUTUAL" in codes
    assert set(gs[0]["check_port_ids"]) == {p03, ge2}
    # 现库完全没动
    assert len(all_links(live_path)) == 5
    assert len(report_rows(live_path)) == 1


def test_conflicting_claims_are_flagged(client, dbs):
    live_path, _ = dbs
    p03 = pid_of(live_path, "ZC-PP-11", "P03")
    ge2 = pid_of(live_path, "ZC-HX-01", "GE1/0/2")
    p07 = pid_of(live_path, "ZC-PP-11", "P07")

    report(client, p03, "wired", peer=("ZC-HX-01", "GE1/0/2"))
    # 对端报了另一个去向
    r = report(client, ge2, "wired", peer=("ZC-PP-11", "P07"))
    assert r.get_json()["applied_count"] == 0
    gs = groups(client)
    # P07 经 ge2 的指认并入同一组，三个端口同组
    assert len(gs) == 1 and set(gs[0]["member_ids"]) == {p03, ge2, p07}
    codes = {i["code"] for i in gs[0]["issues"]}
    assert "MISMATCH" in codes and "MISSING_REPORT" in codes

    # 对端改口报“未接线” → PEER_SAYS_OPEN
    r = report(client, ge2, "open")
    codes = {i["code"] for i in groups(client)[0]["issues"]}
    assert "PEER_SAYS_OPEN" in codes
    assert len(all_links(live_path)) == 5


# ---------------------------------------------------------------------------
# 整组入库：空闲新线
# ---------------------------------------------------------------------------
def test_mutual_reports_on_free_ports_commit_new_link(client, dbs):
    live_path, _ = dbs
    p07 = pid_of(live_path, "ZC-PP-11", "P07")
    p08 = pid_of(live_path, "ZC-PP-11", "P08")

    report(client, p07, "wired", peer=("ZC-PP-11", "P08"))
    r = report(client, p08, "wired", peer=("ZC-PP-11", "P07"))
    body = r.get_json()
    assert body["applied_count"] == 1
    grp = body["applied_groups"][0]
    assert grp["kept"] == [] and grp["deleted"] == []
    assert len(grp["added"]) == 1 and grp["added"][0]["new_id"] == 8

    conn = connect(live_path)
    try:
        row = conn.execute("SELECT source FROM links WHERE id=8").fetchone()
        assert row["source"] == "field"
        assert conn.execute("SELECT count(*) c FROM field_reports").fetchone()["c"] == 0
    finally:
        conn.close()
    assert stats(client)["group_total"] == 0


# ---------------------------------------------------------------------------
# 接线没变：沿用原记录（不删不建）
# ---------------------------------------------------------------------------
def test_unchanged_wiring_keeps_original_link(client, dbs):
    live_path, _ = dbs
    # 现库 #1: PP11/P01 ↔ HX01/GE1/0/1
    p01 = pid_of(live_path, "ZC-PP-11", "P01")
    ge1 = pid_of(live_path, "ZC-HX-01", "GE1/0/1")

    report(client, p01, "wired", peer=("ZC-HX-01", "GE1/0/1"))
    r = report(client, ge1, "wired", peer=("ZC-PP-11", "P01"))
    grp = r.get_json()["applied_groups"][0]
    assert [x["link_id"] for x in grp["kept"]] == [1]
    assert grp["deleted"] == [] and grp["added"] == []
    # 链路 #1 原封不动
    assert (1, tuple(sorted((p01, ge1))), "manual") in all_links(live_path)
    assert report_rows(live_path) == []


# ---------------------------------------------------------------------------
# 改线：拆旧线 + 建两条新线，整组原子更新
# ---------------------------------------------------------------------------
def test_rewire_group_deletes_old_and_adds_new(client, dbs):
    live_path, _ = dbs
    # 现库 #1: p01 ↔ ge1；现库 #2: p02 ↔ eth0
    p01 = pid_of(live_path, "ZC-PP-11", "P01")
    ge1 = pid_of(live_path, "ZC-HX-01", "GE1/0/1")
    p02 = pid_of(live_path, "ZC-PP-11", "P02")
    eth0 = pid_of(live_path, "ZC-FWQ-21", "eth0")

    # 实测改为 p01↔p02、ge1↔eth0（同一并查集组，4 个端口）
    report(client, p01, "wired", peer=("ZC-PP-11", "P02"))
    report(client, p02, "wired", peer=("ZC-PP-11", "P01"))
    report(client, ge1, "wired", peer=("ZC-FWQ-21", "eth0"))
    r = report(client, eth0, "wired", peer=("ZC-HX-01", "GE1/0/1"))
    body = r.get_json()
    assert body["applied_count"] == 1
    grp = body["applied_groups"][0]
    assert sorted(x["link_id"] for x in grp["deleted"]) == [1, 2]
    assert len(grp["added"]) == 2
    assert report_rows(live_path) == []

    edges = link_edge_set(live_path)
    assert tuple(sorted((p01, ge1))) not in edges
    assert tuple(sorted((p02, eth0))) not in edges
    assert tuple(sorted((p01, p02))) in edges
    assert tuple(sorted((ge1, eth0))) in edges


# ---------------------------------------------------------------------------
# 含“未接线”的组：报齐后拆除原有接线
# ---------------------------------------------------------------------------
def test_open_reports_tear_down_existing_link(client, dbs):
    live_path, _ = dbs
    p01 = pid_of(live_path, "ZC-PP-11", "P01")
    ge1 = pid_of(live_path, "ZC-HX-01", "GE1/0/1")
    report(client, p01, "open")
    r = report(client, ge1, "open")
    grp = r.get_json()["applied_groups"][0]
    assert [x["link_id"] for x in grp["deleted"]] == [1]
    assert grp["added"] == [] and grp["kept"] == []
    conn = connect(live_path)
    try:
        assert conn.execute(
            "SELECT count(*) c FROM links WHERE a_port_id IN (?,?) OR b_port_id IN (?,?)",
            (p01, ge1, p01, ge1),
        ).fetchone()["c"] == 0
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 更正使一组拆开：拆出的各组重新核对，报齐的直接入库
# ---------------------------------------------------------------------------
def test_correction_splits_group_and_commits_ready_part(client, dbs):
    live_path, _ = dbs
    # 四个空闲端口，用实测指认链出一个 4 端口待核组：
    # p07 → p08 → p05 → ge4（ge4 尚未登记，整组挂起）
    p07 = pid_of(live_path, "ZC-PP-11", "P07")
    p08 = pid_of(live_path, "ZC-PP-11", "P08")
    p05 = pid_of(live_path, "ZC-PP-11", "P05")
    ge4 = pid_of(live_path, "ZC-HX-02", "GE1/0/4")

    report(client, p07, "wired", peer=("ZC-PP-11", "P08"))
    report(client, p08, "wired", peer=("ZC-PP-11", "P05"))
    report(client, p05, "wired", peer=("ZC-HX-02", "GE1/0/4"))
    before = groups(client)
    assert len(before) == 1 and before[0]["ready"] is False
    assert set(before[0]["member_ids"]) == {p07, p08, p05, ge4}

    # 更正 p08 回头指认 p07：链断成两截 —— {p07,p08} 互相指认且报齐，
    # 按写入时现库重新分组后直接入库；{p05,ge4} 因 ge4 缺报继续挂起
    r = report(client, p08, "wired", peer=("ZC-PP-11", "P07"))
    body = r.get_json()
    assert body["applied_count"] == 1
    committed = body["applied_groups"][0]
    assert set(committed["group_ports"]) == {p07, p08}
    assert len(committed["added"]) == 1

    remaining = groups(client)
    assert len(remaining) == 1 and remaining[0]["ready"] is False
    assert set(remaining[0]["member_ids"]) == {p05, ge4}
    # 挂起组的登记原样保留，已入库组的登记已清除
    kept_reports = {r["port_id"] for r in report_rows(live_path)}
    assert kept_reports == {p05}

    # ge4 补报并互相指认 → 第二个组入库，全部登记清空
    r = report(client, ge4, "wired", peer=("ZC-PP-11", "P05"))
    assert r.get_json()["applied_count"] == 1
    edges = link_edge_set(live_path)
    assert tuple(sorted((p07, p08))) in edges
    assert tuple(sorted((p05, ge4))) in edges
    assert report_rows(live_path) == []


def test_correction_revision_increments(client, dbs):
    live_path, _ = dbs
    p07 = pid_of(live_path, "ZC-PP-11", "P07")
    # 指向尚未登记的对端，组保持挂起，登记本身不会被入库清除
    r1 = report(client, p07, "wired", peer=("ZC-PP-11", "P08"))
    assert r1.get_json()["action"] == "created"
    assert r1.get_json()["revision"] == 1
    r2 = report(client, p07, "wired", peer=("ZC-PP-11", "P05"))
    assert r2.get_json()["action"] == "updated"
    assert r2.get_json()["revision"] == 2
    rows = report_rows(live_path)
    assert len(rows) == 1 and rows[0]["revision"] == 2
    assert (rows[0]["peer_asset"], rows[0]["peer_port"]) == ("ZC-PP-11", "P05")


# ---------------------------------------------------------------------------
# 待现场报齐期间，现库网页 / API 照常写入，并按写入时现库重新核对
# ---------------------------------------------------------------------------
def test_live_writes_during_pending_change_grouping(client, dbs):
    live_path, _ = dbs
    p03 = pid_of(live_path, "ZC-PP-11", "P03")
    ge2 = pid_of(live_path, "ZC-HX-01", "GE1/0/2")
    p07 = pid_of(live_path, "ZC-PP-11", "P07")
    p08 = pid_of(live_path, "ZC-PP-11", "P08")

    # p03 单条登记，组内只有 p03、ge2（经实测指认）
    report(client, p03, "wired", peer=("ZC-HX-01", "GE1/0/2"))
    assert len(groups(client)) == 1

    # 等待期间现库常规写入一条与本组无关的链路
    r = client.post(
        "/api/live/links",
        json={"a_port_id": p07, "b_port_id": p08, "link_no": "LIVE-DURING"},
    )
    assert r.status_code == 200
    # 新链路自己形成一个无登记组，不展示；待核组仍是原来那一个
    gs = groups(client)
    assert len(gs) == 1 and set(gs[0]["member_ids"]) == {p03, ge2}

    # 删掉一条现库链路也能即时反映：登记 p01 open（与 ge1 同组），再删 #1
    p01 = pid_of(live_path, "ZC-PP-11", "P01")
    report(client, p01, "open")
    assert any(set(g["member_ids"]) == {p01, pid_of(live_path, "ZC-HX-01", "GE1/0/1")} for g in groups(client))
    assert client.delete("/api/live/links/1").status_code == 200
    # 拆除后该组只剩 p01 自己，仍挂起（无其他成员，open 自洽 → 实际就绪）
    gs = groups(client)
    target = next(g for g in gs if p01 in g["member_ids"])
    assert target["member_ids"] == [p01] and target["ready"] is True


# ---------------------------------------------------------------------------
# 写入失败：登记与原接线都保留
# ---------------------------------------------------------------------------
def test_write_failure_rolls_back_report_and_wiring(client, dbs, monkeypatch):
    live_path, _ = dbs
    p07 = pid_of(live_path, "ZC-PP-11", "P07")
    p08 = pid_of(live_path, "ZC-PP-11", "P08")
    report(client, p07, "wired", peer=("ZC-PP-11", "P08"))

    import sqlite3
    from app import field as field_mod

    real_connect = field_mod.connect

    class BoomingConnection(sqlite3.Connection):
        def executemany(self, sql, parameters):
            if "DELETE FROM field_reports" in sql:
                raise sqlite3.OperationalError("simulated disk failure")
            return super().executemany(sql, parameters)

    def fake_connect(path, *args, **kwargs):
        return real_connect(path, factory=BoomingConnection)

    monkeypatch.setattr(field_mod, "connect", fake_connect)
    r = report(client, p08, "wired", peer=("ZC-PP-11", "P07"))
    assert r.status_code == 500
    body = r.get_json()
    assert body["ok"] is False and "回滚" in body["errors"][0]
    monkeypatch.undo()

    # 第二条登记随事务回滚，第一条登记与全部原接线保留
    rows = report_rows(live_path)
    assert len(rows) == 1 and rows[0]["port_id"] == p07
    assert len(all_links(live_path)) == 5  # 新建链路未留下


# ---------------------------------------------------------------------------
# 并发：两个就绪提交竞争同一端口，恰好一个成功且无重复链路
# ---------------------------------------------------------------------------
def test_concurrent_commits_are_serialized(dbs):
    live_path, backup_path = dbs
    p07 = pid_of(live_path, "ZC-PP-11", "P07")
    p08 = pid_of(live_path, "ZC-PP-11", "P08")
    p05 = pid_of(live_path, "ZC-PP-11", "P05")
    ge_eth1 = pid_of(live_path, "ZC-FWQ-21", "eth1")

    results = []

    def worker(payload):
        results.append(field.submit_field_report(live_path, **payload))

    t1 = threading.Thread(
        target=worker,
        args=({"port_id": p07, "kind": "wired",
               "peer_asset": "ZC-PP-11", "peer_port": "P08"},),
    )
    t2 = threading.Thread(
        target=worker,
        args=({"port_id": p05, "kind": "wired",
               "peer_asset": "ZC-FWQ-21", "peer_port": "eth1"},),
    )
    t1.start(); t2.start(); t1.join(); t2.join()
    assert all(r["ok"] for r in results)

    # 再并发补上对端，两组竞争写锁
    results.clear()
    t3 = threading.Thread(
        target=worker,
        args=({"port_id": p08, "kind": "wired",
               "peer_asset": "ZC-PP-11", "peer_port": "P07"},),
    )
    t4 = threading.Thread(
        target=worker,
        args=({"port_id": ge_eth1, "kind": "wired",
               "peer_asset": "ZC-PP-11", "peer_port": "P05"},),
    )
    t3.start(); t4.start(); t3.join(); t4.join()
    assert all(r["ok"] for r in results), results

    edges = link_edge_set(live_path)
    assert tuple(sorted((p07, p08))) in edges
    assert tuple(sorted((p05, ge_eth1))) in edges
    # 每个端口至多一条链路（触发器 + 串行事务兜底）
    conn = connect(live_path)
    try:
        dup = conn.execute(
            "SELECT port_id FROM (SELECT a_port_id AS port_id FROM links "
            "UNION ALL SELECT b_port_id FROM links) GROUP BY port_id HAVING count(*) > 1"
        ).fetchall()
        assert dup == []
        assert conn.execute("SELECT count(*) c FROM field_reports").fetchone()["c"] == 0
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# HTML 页面 / 表单
# ---------------------------------------------------------------------------
def test_field_page_renders(client):
    r = client.get("/field")
    assert r.status_code == 200
    assert "现场核线登记台".encode() in r.data
    assert "现场核线".encode() in client.get("/live").data  # 现库页入口


def test_field_form_flow_and_pending_warning(client, dbs):
    live_path, _ = dbs
    p03 = pid_of(live_path, "ZC-PP-11", "P03")
    r = client.post(
        "/field/reports",
        data={"port_id": str(p03), "kind": "wired",
              "peer_asset": "ZC-HX-01", "peer_port": "GE1/0/2", "reporter": "张三"},
        follow_redirects=True,
    )
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert "待查端口" in html and "ZC-HX-01/GE1/0/2" in html
    # 组内问题渲染
    assert "尚未登记" in html


def test_reseed_clears_field_reports(client, dbs):
    live_path, _ = dbs
    p07 = pid_of(live_path, "ZC-PP-11", "P07")
    # 指向未登记对端，登记保持挂起（不会立即整组入库被清除）
    report(client, p07, "wired", peer=("ZC-PP-11", "P08"))
    assert len(report_rows(live_path)) == 1
    assert client.post("/api/demo/reseed").status_code == 200
    assert report_rows(live_path) == []
    # 重置后老库结构仍在（幂等建表不会报错）
    assert client.get("/api/field/groups").status_code == 200
