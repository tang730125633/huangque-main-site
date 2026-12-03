"""Single-user project records and revision-bound imports in the private workspace."""

import hashlib
import json
import time
import uuid

from . import cli, drama_preflight

ACTIONS = set(
    """canvas-create canvas-list canvas-get canvas-ops canvas-delete
short-drama-create short-drama-projects short-drama-project short-drama-conversation short-drama-preflight short-drama-delete
digital-presenter-create digital-presenter-project digital-presenter-update digital-presenter-delete digital-presenter-capability
digital-ip-report inspiration-catalog inspiration-like inspiration-likes""".split()
)


def packed(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def get(db, kind, ident):
    row = db.execute(
        "SELECT data FROM local_records WHERE kind=? AND id=?", (kind, ident)
    ).fetchone()
    if not row:
        raise ValueError("本工作区没有该记录")
    return json.loads(row[0])


def save(db, kind, record, parent=None):
    db.execute(
        """INSERT INTO local_records(id,kind,parent,data) VALUES(?,?,?,?)
        ON CONFLICT(id) DO UPDATE SET data=excluded.data WHERE kind=excluded.kind""",
        (record["id"], kind, parent, packed(record)),
    )
    return record


def replay(db, scope, key, p, action):
    binding = hashlib.sha256(packed(p).encode()).hexdigest()
    row = db.execute(
        "SELECT binding,response FROM local_requests WHERE scope=? AND key=?",
        (scope, key),
    ).fetchone()
    if row:
        if row[0] != binding:
            raise ValueError("同一请求编号的输入已改变")
        return json.loads(row[1])
    result = action()
    db.execute(
        "INSERT INTO local_requests VALUES(?,?,?,?)",
        (scope, key, binding, packed(result)),
    )
    return result


def check_version(record, version, field="revision"):
    if type(version) != int or record[field] != version:
        raise ValueError("版本已改变，请重新读取")


def validate_object(schema, value):
    if not isinstance(value, dict):
        raise ValueError("操作字段必须为对象")
    cli._validate({"input_schema": schema}, value)
    for key, val in value.items():
        spec = schema["properties"][key]
        if spec["type"] == "object":
            validate_object(spec, val)


def apply_ops(board, p):
    from .catalog import CANVAS_OPS

    check_version(board, p["base_version"], "version")
    nodes = {n["id"]: n for n in board["data"]["nodes"]}
    edges = board["data"]["edges"]
    variants = {
        s["properties"]["type"]["const"]: s for s in CANVAS_OPS["items"]["oneOf"]
    }
    for op in p["ops"]:
        if not isinstance(op, dict) or op.get("type") not in variants:
            raise ValueError("该操作不能写入画布")
        kind = op["type"]
        validate_object(variants[kind], op)
        if kind == "node.create":
            node = op["node"]
            if node["id"] in nodes:
                raise ValueError("节点编号已存在")
            nodes[node["id"]] = node
        elif kind == "node.patch":
            node = nodes.get(op["id"])
            if node is None:
                raise ValueError("找不到待修改的节点")
            for k, v in op["fields"].items():
                if k == "params":
                    node[k].update(v)
                    if node["type"] == "text" and "text" in v and "outputs" in node:
                        node["outputs"]["prompt"] = v["text"]
                else:
                    node[k] = v
        else:
            edge = op["edge"]
            a, b = edge["from"], edge["to"]
            source, target = nodes.get(a["node"]), nodes.get(b["node"])
            if (
                not source
                or not target
                or source is target
                or target["type"] not in ("gen", "video")
            ):
                raise ValueError("连线目标无效")
            port = {"text": "prompt", "gen": "image"}.get(source["type"])
            if not port or port != a["port"] or port != b["port"]:
                raise ValueError("节点端口不匹配")
            if edge not in edges:
                edges.append(edge)
    board["data"]["nodes"] = list(nodes.values())
    board["data"]["nid"] = max(board["data"]["nid"], len(nodes))
    board["version"] += 1
    board["updated_at"] = int(time.time())
    return board


def list_records(db, kind, limit, offset):
    rows = db.execute(
        "SELECT data FROM local_records WHERE kind=? ORDER BY rowid DESC LIMIT ? OFFSET ?",
        (kind, limit, offset),
    )
    return [json.loads(row[0]) for row in rows]


def run(db, name, p):
    if name == "canvas-list":
        boards = list_records(db, "board", p.get("limit", 20), p.get("offset", 0))
        return {"boards": [{k: v for k, v in b.items() if k != "data"} for b in boards]}
    if name == "canvas-create":
        nodes = []
        if p.get("prompt"):
            nodes.append(
                {
                    "id": "n1",
                    "type": "text",
                    "x": 80,
                    "y": 80,
                    "params": {"text": p["prompt"]},
                    "outputs": {"prompt": p["prompt"]},
                }
            )
        now = int(time.time())
        board = {
            "id": "cb_" + uuid.uuid4().hex,
            "name": p["name"],
            "version": 1,
            "role": "owner",
            "created_at": now,
            "updated_at": now,
            "scope": "local_single_user",
            "data": {
                "nid": len(nodes),
                "zoom": 1,
                "scroll": {"left": 0, "top": 0},
                "nodes": nodes,
                "edges": [],
            },
        }

        def create_board():
            return {"board": save(db, "board", board)}

        if p.get("request_id"):
            return replay(db, "create_board", p["request_id"], p, create_board)
        return create_board()
    if name == "digital-presenter-capability":
        # Check the actual project store and its transaction lock before reporting availability.
        count = db.execute(
            "SELECT count(*) FROM local_records WHERE kind='presenter'"
        ).fetchone()[0]
        return {
            "enabled": True,
            "project_management": True,
            "saved_projects": count,
            "online_collaboration": False,
            "render": False,
        }
    if name.startswith(("canvas-", "digital-presenter-")):
        board = get(db, "board", p["board_id"])
        if name == "canvas-get":
            return {"board": board}
        if name == "canvas-ops":
            return replay(
                db,
                board["id"],
                p["op_id"],
                p,
                lambda: {"board": save(db, "board", apply_ops(board, p))},
            )
        if name == "canvas-delete":
            if "base_version" in p:
                check_version(board, p["base_version"], "version")
            if db.execute(
                "SELECT 1 FROM local_records WHERE parent=? LIMIT 1", (board["id"],)
            ).fetchone():
                raise ValueError("画布内仍有口播项目，请单独核对并删除后再删画布")
            db.execute("DELETE FROM local_records WHERE id=?", (board["id"],))
            return {"deleted": board["id"]}
        fields = {
            k: v
            for k, v in p.items()
            if k not in ("board_id", "project_id", "revision", "request_id")
        }
        if name == "digital-presenter-create":

            def create():
                record = {
                    "title": "未命名数字人口播",
                    "script_text": "",
                    "target_duration": 30,
                    "ratio": "9:16",
                    "resolution": "1080p",
                    "voice_key": "",
                    "stage": "draft",
                    **fields,
                    "board_id": board["id"],
                    "id": "dp_" + uuid.uuid4().hex,
                    "revision": 1,
                }
                return save(db, "presenter", record, board["id"])

            return replay(db, board["id"] + "/presenter", p["request_id"], p, create)
        project = get(db, "presenter", p["project_id"])
        if project["board_id"] != board["id"]:
            raise ValueError("目标项目不属于该画布")
        if name == "digital-presenter-project":
            return project
        check_version(project, p["revision"])
        if name == "digital-presenter-delete":
            db.execute("DELETE FROM local_records WHERE id=?", (project["id"],))
            return {
                "deleted": True,
                "id": project["id"],
                "revision": project["revision"] + 1,
            }
        if not fields:
            raise ValueError("没有待更新的字段")
        return save(
            db,
            "presenter",
            {**project, **fields, "revision": project["revision"] + 1},
            board["id"],
        )
    if name == "short-drama-projects":
        limit = p.get("page_size", 20)
        return {
            "projects": list_records(db, "drama", limit, (p.get("page", 1) - 1) * limit)
        }
    if name == "short-drama-create":

        def create():
            record = {k: v for k, v in p.items() if k != "request_id"}
            record.update(id=str(uuid.uuid4()), revision=1, stage="draft")
            return {"project": save(db, "drama", record)}

        return replay(db, "drama", p["request_id"], p, create)
    if name.startswith("short-drama-"):
        project = get(db, "drama", p["project_id"])
        if name == "short-drama-project":
            return {"project": project}
        if name == "short-drama-delete":
            check_version(project, p["revision"])
            db.execute("DELETE FROM local_records WHERE id=?", (project["id"],))
            return {"deleted": project["id"]}
        return get(db, "saved", name + "/" + project["id"])["content"]
    if name == "digital-ip-report":
        row = db.execute(
            "SELECT projects.title,projects.revision,ip_reports.revision,ip_reports.content FROM projects JOIN ip_reports USING(project_id) WHERE project_id=?",
            (p["project_id"],),
        ).fetchone()
        if not row:
            raise ValueError("本项目尚无已保存的报告")
        return {
            "project": {"id": p["project_id"], "title": row[0], "revision": row[1]},
            "report": json.loads(row[3]),
            "stale": row[1] != row[2],
        }
    if name == "inspiration-catalog":
        return {
            "items": list_records(db, "case", -1, 0),
            "catalog_source": "owner_import",
            "live_site": False,
        }
    if name == "inspiration-like":
        get(db, "case", str(p["id"]))
        db.execute(
            "UPDATE local_records SET liked=? WHERE kind='case' AND id=?",
            (p["favorite"], str(p["id"])),
        )
        return {**p, "count": int(p["favorite"])}
    liked = [
        int(r[0])
        for r in db.execute(
            "SELECT id FROM local_records WHERE kind='case' AND liked=1 ORDER BY id"
        )
    ]
    return {
        "counts": {str(i): 1 for i in liked},
        "liked": liked,
        "scope": "local_single_user",
    }


def import_record(db, kind, p):
    if p.get("rights") != "owned_or_authorized":
        raise ValueError("导入文件必须明确记录 rights=owned_or_authorized")
    if kind == "case":
        case = p.get("case")
        if (
            not isinstance(case, dict)
            or type(case.get("id")) != int
            or not 0 < case["id"] < 2**63
        ):
            raise ValueError("案例需有正整数编号")
        if not all(
            isinstance(case.get(k), str) and case[k].strip()
            for k in ("title", "prompt")
        ):
            raise ValueError("案例需要标题与原提示词")
        row = db.execute(
            "SELECT data FROM local_records WHERE id=?", (str(case["id"]),)
        ).fetchone()
        if row and json.loads(row[0]) != case:
            raise ValueError("此编号已有不同案例")
        return save(db, "case", case)
    if kind == "ip-report":
        row = db.execute(
            "SELECT revision FROM projects WHERE project_id=?", (p.get("project_id"),)
        ).fetchone()
        report = p.get("report")
        if not row or type(p.get("revision")) != int or p["revision"] != row[0]:
            raise ValueError("目标 IP 项目不存在或版本已改变")
        if (
            not isinstance(report, dict)
            or not isinstance(report.get("content"), dict)
            or not report["content"].get("modules")
        ):
            raise ValueError("需要含有非空模块的已成稿报告")
        prior = db.execute(
            "SELECT content FROM ip_reports WHERE project_id=?", (p["project_id"],)
        ).fetchone()
        if prior and prior[0] != packed(report):
            raise ValueError("该项目已有不同报告，请保留原稿")
        db.execute(
            "INSERT OR IGNORE INTO ip_reports VALUES(?,?,?)",
            (p["project_id"], row[0], packed(report)),
        )
        return run(db, "digital-ip-report", p)
    project = get(db, "drama", p.get("project_id"))
    script = p.get("script")
    messages = p.get("messages")
    if (
        not isinstance(script, dict)
        or not isinstance(script.get("shots"), list)
        or len(script["shots"]) != project["shot_count"]
    ):
        raise ValueError("需要已完成的剧本，以及项目设定数量的镜头")
    if not all(isinstance(s, dict) and s.get("visual") for s in script["shots"]):
        raise ValueError("每个镜头都需有画面描述")
    if (
        not isinstance(messages, list)
        or not messages
        or not all(
            isinstance(m, dict)
            and m.get("role") in ("user", "assistant")
            and isinstance(m.get("content"), str)
            and m["content"].strip()
            for m in messages
        )
    ):
        raise ValueError("需要已保存的非空创作对话")

    def write():
        check_version(project, p.get("revision"))
        revision = project["revision"] + 1
        snapshot = {
            "id": "script_" + uuid.uuid4().hex,
            "version": revision,
            "input_hash": hashlib.sha256(packed(script).encode()).hexdigest(),
            "script": script,
        }
        try:
            plan = drama_preflight._build_plan(
                {**project, "point_budget": 0, "spent_points": 0},
                snapshot,
                "quick_draft",
            )
        except (TypeError, KeyError, OverflowError, AttributeError) as e:
            raise ValueError("镜头、对白或角色字段无效") from e
        for name, content in [
            (
                "conversation",
                {
                    "messages": messages,
                    "script": script,
                    "revision": revision,
                    "origin": "authorized_import",
                },
            ),
            (
                "preflight",
                {
                    "current_plan": plan,
                    "source_script": snapshot["id"],
                    "billing": "reference_estimate_only",
                },
            ),
        ]:
            save(
                db,
                "saved",
                {"id": "short-drama-" + name + "/" + project["id"], "content": content},
                project["id"],
            )
        return save(db, "drama", {**project, "revision": revision})

    return replay(db, project["id"] + "/script", str(p.get("revision")), p, write)
