"""现场核线的核心领域逻辑。

业务规则（与需求逐条对应）
--------------------------
1. 值班员每次选一个现库端口登记：实测对端（wired，记录对端资产号+端口名）
   或报未接线（open）。同一端口重复提交即“更正”，历史登记被覆盖、修订号 +1。
2. 分组：把由**现库现有链路**或**实测对端指认**直接或间接连起来的端口，
   用并查集归为一组；只展示至少含一条待核登记的组。
3. 一组可以整组入库的充要条件：
   - 组内**每个端口**都已登记（没有缺报）；
   - 每根实测线的两端都**互相指认**（A 报 B 且 B 报 A）；未接线端口必须自洽
     （不能被他人指认）；实测对端必须能在现库匹配到端口记录。
4. 整组更新现库（单个 ``BEGIN IMMEDIATE`` 事务内）：
   - 组内实测一致的目标连线，现库已有相同两端链路的**沿用原记录**；
   - 其余现库链路（接线已变）删除；缺少的实测链路新建（source='field'）；
   - 成功后清除这一组的全部登记；未就绪的组原接线与登记原样保留。
5. 更正使一组拆开时，以写入瞬间的现库重新并查集分组：拆出的各组分别核对，
   报齐且对得上的组直接入库，其余继续挂起。
6. 待现场报齐期间现库网页 / API 照常写入；每次登记 / 更正都按**写入时**的
   现库重新核对。
7. 登记与其触发的改线在同一事务一起生效；任一步骤失败整体回滚，保留此前的
   登记与接线。
"""
from __future__ import annotations

import sqlite3
from typing import Any, Dict, List, Optional, Tuple

from .db import connect

Coord = Tuple[str, str]


# ---------------------------------------------------------------------------
# 数据装载
# ---------------------------------------------------------------------------
_PORT_SQL = """
SELECT p.id AS port_id, d.asset_no AS asset_no, p.port_name AS port_name,
       d.name AS device_name, p.port_type AS port_type, p.speed AS speed,
       p.status AS status, p.remark AS remark
FROM ports p JOIN devices d ON d.id = p.device_id
"""

_LINK_SQL = """
SELECT l.id AS link_id, l.link_no AS link_no, l.cable_type AS cable_type,
       l.remark AS remark, l.source AS source,
       l.a_port_id AS a_port_id, l.b_port_id AS b_port_id
FROM links l
"""

_REPORT_SQL = """
SELECT id, port_id, kind, peer_asset, peer_port, reporter, revision,
       created_at, updated_at
FROM field_reports
ORDER BY id
"""


def _load_snapshot(conn: sqlite3.Connection) -> Dict[str, Any]:
    ports = {r["port_id"]: dict(r) for r in conn.execute(_PORT_SQL)}
    links = [dict(r) for r in conn.execute(_LINK_SQL)]
    reports = {r["port_id"]: dict(r) for r in conn.execute(_REPORT_SQL)}
    return {"ports": ports, "links": links, "reports": reports}


class _DSU:
    """并查集：把现库链路与实测指认连通的端口归为同一组。"""

    def __init__(self) -> None:
        self.parent: Dict[int, int] = {}

    def add(self, x: int) -> None:
        if x not in self.parent:
            self.parent[x] = x

    def find(self, x: int) -> int:
        root = x
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[x] != root:
            self.parent[x], x = root, self.parent[x]
        return root

    def union(self, a: int, b: int) -> None:
        self.add(a)
        self.add(b)
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def _edge(a: int, b: int) -> Tuple[int, int]:
    return (a, b) if a <= b else (b, a)


def _coord_text(ports: Dict[int, Dict[str, Any]], pid: int) -> str:
    p = ports.get(pid)
    return f"{p['asset_no']}/{p['port_name']}" if p else f"端口#{pid}"


# ---------------------------------------------------------------------------
# 只读核对（也在写事务内、按写入瞬间的现库数据调用）
# ---------------------------------------------------------------------------
def evaluate_field(conn: sqlite3.Connection) -> Dict[str, Any]:
    snap = _load_snapshot(conn)
    ports, links, reports = snap["ports"], snap["links"], snap["reports"]

    coord_index: Dict[Coord, int] = {
        (p["asset_no"], p["port_name"]): pid for pid, p in ports.items()
    }

    dsu = _DSU()
    for pid in ports:
        dsu.add(pid)
    # 现库现有链路是分组依据之一（即使两端都还没登记）
    for lk in links:
        dsu.union(lk["a_port_id"], lk["b_port_id"])
    # 实测对端指认也是分组依据；对端在现库不存在时先把登记端口并入，
    # 其问题在组内以“对端无现库记录”指出。
    for pid, rep in reports.items():
        dsu.add(pid)
        if rep["kind"] == "wired":
            peer_pid = coord_index.get((rep["peer_asset"], rep["peer_port"]))
            if peer_pid is not None:
                dsu.union(pid, peer_pid)

    components: Dict[int, List[int]] = {}
    for pid in ports:
        components.setdefault(dsu.find(pid), []).append(pid)

    groups: List[Dict[str, Any]] = []
    for member_ids in components.values():
        member_ids.sort()
        if not any(pid in reports for pid in member_ids):
            continue  # 没有任何待核登记的组不展示、不动线
        groups.append(_build_group(member_ids, ports, links, reports, coord_index))

    groups.sort(key=lambda g: g["group_no"])
    stats = {
        "group_total": len(groups),
        "group_ready": sum(1 for g in groups if g["ready"]),
        "group_pending": sum(1 for g in groups if not g["ready"]),
        "report_total": len(reports),
        "reported_open": sum(1 for r in reports.values() if r["kind"] == "open"),
        "reported_wired": sum(1 for r in reports.values() if r["kind"] == "wired"),
    }
    return {"groups": groups, "stats": stats, "ports": ports}


def _build_group(
    member_ids: List[int],
    ports: Dict[int, Dict[str, Any]],
    links: List[Dict[str, Any]],
    reports: Dict[int, Dict[str, Any]],
    coord_index: Dict[Coord, int],
) -> Dict[str, Any]:
    member_set = set(member_ids)
    issues: List[Dict[str, Any]] = []
    check_ports: List[int] = []

    def mark(pid: int) -> None:
        if pid not in check_ports:
            check_ports.append(pid)

    # 1) 缺报：组内每个端口都必须登记
    for pid in member_ids:
        if pid not in reports:
            mark(pid)
            issues.append(
                {
                    "code": "MISSING_REPORT",
                    "port_id": pid,
                    "text": f"端口 {_coord_text(ports, pid)} 尚未登记现场核查结果，"
                    f"整组待其补报后才能入库。",
                }
            )

    measured: Dict[Tuple[int, int], Dict[str, Any]] = {}
    # 2) 实测对端解析 + 互相指认校验
    for pid in member_ids:
        rep = reports.get(pid)
        if rep is None or rep["kind"] != "wired":
            continue
        peer_pid = coord_index.get((rep["peer_asset"], rep["peer_port"]))
        if peer_pid is None:
            mark(pid)
            issues.append(
                {
                    "code": "PEER_NOT_FOUND",
                    "port_id": pid,
                    "text": f"端口 {_coord_text(ports, pid)} 登记的实测对端 "
                    f"{rep['peer_asset']}/{rep['peer_port']} 在现库中不存在"
                    "（设备或端口记录缺失/改名），无法核对。",
                }
            )
            continue
        if peer_pid == pid:
            mark(pid)
            issues.append(
                {
                    "code": "SELF_PEER",
                    "port_id": pid,
                    "text": f"端口 {_coord_text(ports, pid)} 的实测对端不能是它自己。",
                }
            )
            continue
        measured[_edge(pid, peer_pid)] = {"a": min(pid, peer_pid), "b": max(pid, peer_pid)}
        peer_rep = reports.get(peer_pid)
        if peer_rep is None:
            # 对端缺报（同时会被上面的缺报检查收录）
            mark(pid)
            mark(peer_pid)
            issues.append(
                {
                    "code": "NOT_MUTUAL",
                    "port_id": pid,
                    "text": f"端口 {_coord_text(ports, pid)} 指认对端 "
                    f"{_coord_text(ports, peer_pid)}，但对端尚未登记，"
                    "实测线两端未互相指认。",
                }
            )
        elif peer_rep["kind"] == "open":
            mark(pid)
            mark(peer_pid)
            issues.append(
                {
                    "code": "PEER_SAYS_OPEN",
                    "port_id": pid,
                    "text": f"说法不一致：{_coord_text(ports, pid)} 报接至 "
                    f"{_coord_text(ports, peer_pid)}，但对端报“未接线”。",
                }
            )
        else:
            back = coord_index.get((peer_rep["peer_asset"], peer_rep["peer_port"]))
            if back != pid:
                mark(pid)
                mark(peer_pid)
                target = (
                    f"{peer_rep['peer_asset']}/{peer_rep['peer_port']}"
                    if back is None
                    else _coord_text(ports, back)
                )
                issues.append(
                    {
                        "code": "MISMATCH",
                        "port_id": pid,
                        "text": f"说法不一致：{_coord_text(ports, pid)} 指认 "
                        f"{_coord_text(ports, peer_pid)}，而 "
                        f"{_coord_text(ports, peer_pid)} 指认 {target}，"
                        "实测线两端没有互相指认。",
                    }
                )

    # 3) 报“未接线”却被组内他人指认（PEER_SAYS_OPEN 已覆盖，这里兜底去重）
    ready = not issues

    internal_links = [lk for lk in links if lk["a_port_id"] in member_set and lk["b_port_id"] in member_set]

    plan: Dict[str, Any] = {"keep": [], "delete": [], "add": []}
    if ready:
        target_edges = set(measured.keys())
        for lk in internal_links:
            e = _edge(lk["a_port_id"], lk["b_port_id"])
            if e in target_edges:
                plan["keep"].append(lk)  # 接线没变，沿用原记录
            else:
                plan["delete"].append(lk)  # 现库有接线但实测不再相连
        existing_edges = {_edge(lk["a_port_id"], lk["b_port_id"]) for lk in internal_links}
        for e in sorted(target_edges - existing_edges):
            plan["add"].append({"a_port_id": e[0], "b_port_id": e[1]})
    # 未就绪：plan 留空，页面明确保留原接线

    port_rows = []
    for pid in member_ids:
        row = dict(ports[pid])
        rep = reports.get(pid)
        row["report"] = dict(rep) if rep else None
        if rep and rep["kind"] == "wired":
            row["peer_resolved"] = coord_index.get(
                (rep["peer_asset"], rep["peer_port"])
            )
        else:
            row["peer_resolved"] = None
        port_rows.append(row)

    measured_rows = [
        {
            "a_port_id": e["a"],
            "b_port_id": e["b"],
            "a_coord": _coord_text(ports, e["a"]),
            "b_coord": _coord_text(ports, e["b"]),
        }
        for e in sorted(measured.values(), key=lambda x: (x["a"], x["b"]))
    ]

    return {
        "group_no": member_ids[0],
        "member_ids": member_ids,
        "ports": port_rows,
        "measured_edges": measured_rows,
        "internal_links": internal_links,
        "issues": issues,
        "check_port_ids": check_ports,
        "ready": ready,
        "plan": plan,
    }


# ---------------------------------------------------------------------------
# 登记 / 更正（与触发的改线同一事务，按写入时现库重新核对）
# ---------------------------------------------------------------------------
def submit_field_report(
    live_path: str,
    *,
    port_id: int,
    kind: str,
    peer_asset: Optional[str] = None,
    peer_port: Optional[str] = None,
    reporter: Optional[str] = None,
) -> Dict[str, Any]:
    kind = (kind or "").strip().lower()
    peer_asset = (peer_asset or "").strip() or None
    peer_port = (peer_port or "").strip() or None
    reporter = (reporter or "").strip() or None

    try:
        port_id = int(port_id)
    except (TypeError, ValueError):
        return {"ok": False, "status": 400, "errors": ["port_id 必须是现库端口记录号（整数）。"]}
    if port_id <= 0:
        return {"ok": False, "status": 400, "errors": ["port_id 必须是正整数。"]}

    live = connect(live_path)
    try:
        # 立即拿写锁：核对、登记、改线都在同一个写事务内，对并发写入串行化
        live.execute("BEGIN IMMEDIATE")

        port = live.execute(
            "SELECT p.id FROM ports p WHERE p.id=?", (port_id,)
        ).fetchone()
        if port is None:
            live.execute("ROLLBACK")
            return {"ok": False, "status": 404, "errors": [f"现库不存在端口记录 #{port_id}。"]}
        if kind not in ("wired", "open"):
            live.execute("ROLLBACK")
            return {"ok": False, "status": 400, "errors": ["登记类型必须是 wired（实测对端）或 open（未接线）。"]}

        peer_pid: Optional[int] = None
        if kind == "wired":
            if not peer_asset or not peer_port:
                live.execute("ROLLBACK")
                return {"ok": False, "status": 400, "errors": ["登记实测对端时必须给出对端设备资产号与端口名。"]}
            peer = live.execute(
                "SELECT p.id FROM ports p JOIN devices d ON d.id=p.device_id "
                "WHERE d.asset_no=? AND p.port_name=?",
                (peer_asset, peer_port),
            ).fetchone()
            if peer is None:
                live.execute("ROLLBACK")
                return {
                    "ok": False,
                    "status": 400,
                    "errors": [f"实测对端 {peer_asset}/{peer_port} 在现库中不存在，请先核对坐标或补建端口记录。"],
                }
            peer_pid = peer["id"]
            if peer_pid == port_id:
                live.execute("ROLLBACK")
                return {"ok": False, "status": 400, "errors": ["实测对端不能与登记端口是同一个端口。"]}

        existing = live.execute(
            "SELECT id, revision FROM field_reports WHERE port_id=?", (port_id,)
        ).fetchone()
        if existing is None:
            live.execute(
                "INSERT INTO field_reports (port_id, kind, peer_asset, peer_port, reporter, revision) "
                "VALUES (?, ?, ?, ?, ?, 1)",
                (port_id, kind, peer_asset if kind == "wired" else None,
                 peer_port if kind == "wired" else None, reporter),
            )
            action = "created"
            revision = 1
        else:
            live.execute(
                "UPDATE field_reports SET kind=?, peer_asset=?, peer_port=?, reporter=?, "
                "revision=revision+1, updated_at=datetime('now','localtime') WHERE id=?",
                (kind, peer_asset if kind == "wired" else None,
                 peer_port if kind == "wired" else None, reporter, existing["id"]),
            )
            action = "updated"
            revision = existing["revision"] + 1

        # 按写入瞬间的现库（含本次登记）重新核对全部待核组
        evaluation = evaluate_field(live)
        applied: List[Dict[str, Any]] = []
        for group in evaluation["groups"]:
            if group["ready"]:
                applied.append(_apply_ready_group(live, group))

        live.execute("COMMIT")
        # 提交后再读一次，返回给页面 / API 的是入库后的最新核对结果
        fresh = evaluate_field(live)
        return {
            "ok": True,
            "action": action,
            "revision": revision,
            "applied_groups": applied,
            "applied_count": len(applied),
            "evaluation": fresh,
        }
    except sqlite3.IntegrityError as exc:
        try:
            live.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        return {
            "ok": False,
            "status": 409,
            "errors": [f"写入被数据库约束拒绝，整组回滚，登记与原接线均保持不变：{exc}"],
        }
    except sqlite3.Error as exc:
        try:
            live.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        return {
            "ok": False,
            "status": 500,
            "errors": [f"写入失败，事务已回滚，此前的登记和接线保持不变：{exc}"],
        }
    finally:
        live.close()


def _apply_ready_group(conn: sqlite3.Connection, group: Dict[str, Any]) -> Dict[str, Any]:
    """在当前事务内把一个就绪组落到现库，并清除该组登记。"""
    member_ids = group["member_ids"]
    plan = group["plan"]
    deleted, kept, added = [], [], []

    for lk in plan["delete"]:
        conn.execute("DELETE FROM links WHERE id=?", (lk["link_id"],))
        deleted.append({"link_id": lk["link_id"], "link_no": lk["link_no"]})
    for lk in plan["keep"]:
        kept.append({"link_id": lk["link_id"], "link_no": lk["link_no"]})
    for item in plan["add"]:
        cur = conn.execute(
            "INSERT INTO links (link_no, a_port_id, b_port_id, source, remark) "
            "VALUES (NULL, ?, ?, 'field', '现场核线整组入库')",
            (item["a_port_id"], item["b_port_id"]),
        )
        added.append(
            {
                "new_id": cur.lastrowid,
                "a_coord": _member_coord(group, item["a_port_id"]),
                "b_coord": _member_coord(group, item["b_port_id"]),
            }
        )
    conn.executemany(
        "DELETE FROM field_reports WHERE port_id=?",
        [(pid,) for pid in member_ids],
    )
    return {
        "group_ports": list(member_ids),
        "kept": kept,
        "deleted": deleted,
        "added": added,
    }


def _member_coord(group: Dict[str, Any], pid: int) -> str:
    for p in group["ports"]:
        if p["port_id"] == pid:
            return f"{p['asset_no']}/{p['port_name']}"
    return f"端口#{pid}"


# ---------------------------------------------------------------------------
# 页面下拉用：全部现库端口 + 当前登记摘要
# ---------------------------------------------------------------------------
def coord_of_port(ports: Dict[int, Dict[str, Any]], pid: int) -> str:
    """按端口 id 渲染「资产号/端口名」，找不到时降级显示记录号。"""
    return _coord_text(ports, pid)


def list_port_options(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT p.id AS id, d.asset_no AS asset_no, p.port_name AS port_name,
               d.name AS device_name, p.status AS status,
               EXISTS(SELECT 1 FROM links l
                      WHERE l.a_port_id=p.id OR l.b_port_id=p.id) AS occupied,
               (SELECT l2.id FROM links l2
                  WHERE l2.a_port_id=p.id OR l2.b_port_id=p.id LIMIT 1) AS occupied_link_id,
               fr.kind AS report_kind, fr.peer_asset AS peer_asset,
               fr.peer_port AS peer_port, fr.revision AS revision
        FROM ports p
        JOIN devices d ON d.id=p.device_id
        LEFT JOIN field_reports fr ON fr.port_id=p.id
        ORDER BY d.asset_no, p.port_name
        """
    ).fetchall()
    return [dict(r) for r in rows]
