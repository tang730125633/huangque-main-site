"""Independent CLI dispatch. Unmigrated capabilities never enter site transport."""
from contextlib import closing
import sqlite3
import subprocess
import sys

from . import cli, local_audio, local_compose, local_store, mcp_server, pixelle_catalog
from .catalog import CAPABILITIES


LOCAL = set("""channels tasks task assets voices image-upload video-upload audio-upload
text-video-templates text-video-styles video-compose-projects video-compose-project video-compose-create
video-compose-analyze video-compose-review video-compose-render video-compose-delete asset-favorite asset-tags asset-delete audio-generate digital-ip-projects digital-ip-project
digital-ip-create digital-ip-update digital-ip-delete leads-crm leads-crm-upsert leads-delete""".split())
RETIRED = {name for name in ("ip12-projects", "ip12-project", "ip12-create", "ip12-delete", "ip12-report", "ip12-message")
           if name not in CAPABILITIES}


def reason(identifier):
    if identifier in RETIRED:
        return "新版已移除旧 IP12 接口；历史项目需要有权限的导出和字段映射"
    cap = CAPABILITIES[identifier]
    if cap["kind"] == "navigation":
        return "旧网页导航；需要决定独立页面或替代入口"
    if identifier in ("pricing", "account"):
        return "原账号、套餐或点数归属需独立授权及迁移决定"
    if identifier.startswith(("voice-clone", "audio-slots", "digital-ip-audio", "text-video-avatar")):
        return "需要本人声音或形象的归属、授权与供应商资源映射"
    if identifier.startswith(("canvas-", "short-drama-", "video-compose-", "digital-presenter-")):
        return "原项目的协作状态、权限和工作流需要迁移方案"
    if identifier.startswith(("collect-", "leads-generate")):
        return "采集供应商或平台的独立访问授权与计费待核实"
    if identifier == "text-video-voices":
        return "原文案成片音色目录来自独立 Pixelle 服务和账号音色，不能用本机语音目录代替"
    if identifier == "text-video-capability":
        return "原可用状态需检查 Pixelle 渲染与媒体工作流；本机只有静态模板和样式目录"
    if identifier in ("digital-ip-report", "video-avatars"):
        return "需要授权导出并映射账号已有报告或人物素材和归属"
    if identifier.startswith("inspiration-"):
        return "需要获得授权的原案例目录及收藏映射"
    if cap["side_effect"] in ("paid", "external_ai"):
        return "需要独立供应商授权、计费及交付路径"
    return "需要原业务数据、运行配置或服务契约的独立来源"


def describe(identifier):
    if identifier in RETIRED:
        return {"id": identifier, "availability": "retired", "runnable": False, "description": reason(identifier)}
    old = CAPABILITIES[identifier]
    available = identifier in LOCAL
    description = ("本地工作区操作，仅针对独立 CLI 创建或导入的记录" if available else reason(identifier))
    if identifier == "audio-generate":
        description = "独立百炼公共音色或显式 macos:Tingting；先报价，用相同输入和 quote_token 确认"
    if identifier.startswith("video-compose-"):
        description = ("本地一键成片项目；分析使用已安装的 Whisper small 模型，审核使用原项目的剪辑算法"
                       if available else reason(identifier))
    if identifier in ("text-video-templates", "text-video-styles"):
        description = "随独立 CLI 安装的原版 Pixelle 模板或样式描述，不包含预览图与渲染服务"
    if identifier == "video-compose-render":
        description = "按已审核的时间表，以原口播模板在本机渲染有声 MP4；独立包暂不含双语网感模板"
    if identifier in ("tasks", "task"):
        description = "读取本工作区的语音任务记录；本地成片进度通过 video-compose-project 查询"
    if identifier in ("voices", "channels"):
        description = "读取本机语音路线配置和公共音色目录"
    output_schema = {**old["output_schema"], "properties": {
        **old["output_schema"]["properties"], "scope": {"type": "string", "enum": ["local"]},
    }}
    return {**{k: old[k] for k in ("id", "name", "kind", "input_schema", "output_schema", "side_effect", "confirmation_required")},
            "output_schema": output_schema, "availability": "independent" if available else "not_migrated", "runnable": available,
            "requires_auth": False, "description": description, "scope": "local",
            "cost": {"kind": "independent_quote" if identifier == "audio-generate" else "none" if available else "unavailable"}}


def main(argv=None):
    try:
        args = cli.build_parser(independent=True).parse_args(argv)
        command = "version" if args.version_flag else args.command
        if command is None or command == "help" or args.show_help or getattr(args, "show_command_help", False):
            result = {"commands": ["status", "doctor", "channels", "capabilities", "describe ID", "run ID", "mcp", "version"],
                      "next_actions": ["hq run voices", "hq describe audio-generate"]}
            command = "help"
        elif command == "version":
            result = {"product": "黄雀独立 CLI", "runtime": "independent"}
        elif command == "mcp":
            return mcp_server.serve()
        elif command == "skill" and args.skill_command == "install" and args.target == "mcp":
            result = {"result": {"target": "mcp", "status": "available", "server": {"command": "hq", "args": ["mcp"]}}}
            command = "skill.install"
        elif command in ("login", "logout", "skill"):
            raise cli.CliError(6, "not_migrated", "独立模式无需旧站登录；旧授权和旧站 Agent Skill 单独保留")
        elif command == "doctor":
            result = {"runtime": "independent", "workspace": str(local_store.root()), "channels": local_audio.channels()}
        elif command == "status":
            result = {"runtime": "independent", "site_account": "not_connected", "authorized": False, "channels": local_audio.channels()}
        elif command == "channels":
            result = {"result": {"channels": local_audio.channels()}}
        elif command == "capabilities":
            result = {"capabilities": [describe(i) for i in [*CAPABILITIES, *sorted(RETIRED)]]}
        elif command in ("describe", "run"):
            identifier = args.id
            if identifier not in CAPABILITIES and identifier not in RETIRED:
                raise cli.CliError(3, "unknown_capability", "未知能力 ID")
            cap = describe(identifier)
            if command == "describe":
                result = {"capability": cap}
            else:
                if not cap["runnable"]:
                    raise cli.CliError(6, cap["availability"], cap["description"], {"capability": identifier})
                if args.output or args.run_id or args.open_browser or args.expected_cost is not None:
                    raise ValueError("该本地操作不接受输出、run-id、浏览器或 expected-cost 参数")
                if identifier == "audio-generate" and args.confirm and not args.quote_token:
                    raise cli.CliError(11, "quote_required", "请先用相同输入取得报价，再以 --confirm --quote-token 确认")
                if identifier != "audio-generate" and args.quote_token:
                    raise ValueError("此操作不接受报价令牌")
                if cap["confirmation_required"] and identifier != "audio-generate" and not args.confirm:
                    raise cli.CliError(11, "confirmation_required", "写入本地工作区需要 --confirm")
                if bool(args.file) != (cap["kind"] == "upload") or (args.file and args.input):
                    raise ValueError("导入需要 --file；其他操作使用 --input")
                p = cli._load_json(args.input) if args.input else {}
                if cap["kind"] != "upload":
                    cli._validate(cap, p)
                if identifier == "text-video-templates":
                    value = {"templates": pixelle_catalog.TEMPLATES, "scope": "bundled_catalog"}
                elif identifier == "text-video-styles":
                    value = {"styles": pixelle_catalog.STYLES, "default_style": pixelle_catalog.DEFAULT_STYLE}
                elif identifier == "voices":
                    value = {"voices": local_audio.voices()}
                elif identifier == "channels":
                    value = {"channels": local_audio.channels()}
                else:
                    with closing(local_store.connect()) as db, db:
                        db.execute("BEGIN IMMEDIATE")
                        if identifier == "audio-generate":
                            value = local_audio.generate(db, p, args.confirm, args.quote_token)
                        elif identifier.startswith("video-compose-"):
                            value = local_compose.run(db, identifier, p)
                        elif cap["kind"] == "upload":
                            value = local_store.import_file(db, identifier.split("-")[0], args.file)
                        else:
                            value = local_store.manage(db, identifier, p)
                list_field = {"voices": "voices", "channels": "channels", "tasks": "tasks", "assets": "assets",
                              "digital-ip-projects": "projects", "leads-crm": "leads"}.get(identifier)
                if list_field:
                    value["items"] = value[list_field]
                result = {"capability": identifier, "scope": "local", "result": value}
        else:
            raise ValueError("未知命令")
        cli._write(sys.stdout, cli._envelope("hq." + command + "/v1", **{"next_actions": [], **result}))
        return 0
    except cli.CliError as exc:
        return cli._error(exc)
    except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        return cli._error(cli.CliError(4, "independent_error", str(exc)))
