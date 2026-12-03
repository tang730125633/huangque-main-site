"""Independent CLI dispatch. Unmigrated capabilities never enter site transport."""
from contextlib import closing
import sqlite3
import subprocess
import sys

from . import collect_content, cli, local_creation, local_projects, local_jobs, local_audio, local_compose, local_store, mcp_server, pixelle_catalog
from .catalog import CAPABILITIES


LOCAL = set("""channels tasks task assets voices image-upload video-upload audio-upload
text-video-templates text-video-styles video-compose-projects video-compose-project video-compose-create
video-compose-analyze video-compose-review video-compose-render video-compose-delete asset-favorite asset-tags asset-delete audio-generate digital-ip-projects digital-ip-project
digital-ip-create digital-ip-update digital-ip-delete leads-crm leads-crm-upsert leads-delete""".split())
LOCAL.update(local_creation.ACTIONS | local_projects.ACTIONS | local_jobs.QUOTED)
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
        description = "附带原版 Pixelle 描述和可实际渲染的本机字幕卡"
    if identifier == "video-compose-render":
        description = "按已审核的时间表，以原口播模板在本机渲染有声 MP4；独立包暂不含双语网感模板"
    if identifier in ("tasks", "task"):
        description = "读取本工作区的语音任务记录；本地成片进度通过 video-compose-project 查询"
    if identifier in ("voices", "channels"):
        description = "读取本机语音路线配置和公共音色目录"
    if identifier in local_projects.ACTIONS:
        description = "本机单人项目；工作区独立，无在线协作。报告、案例、短剧脚本可从自有授权资料导入"
    if identifier.startswith("inspiration-"):
        description = "查询或收藏独立工作区导入的案例，无实时主站目录和全站收藏统计"
    if identifier in ("text-video-plan","text-video-generate","text-video-voices","text-video-capability"):
        description = "独立字幕卡 local/narration-card + local_ink + macos:Tingting，支持现稿或本机模型写稿，无 Pixelle 云素材或口型生成"
    if identifier == "prompt-optimize" or identifier == "canvas-agent-plan":
        description = "Ollama 本机模型 qwen2.5:1.5b，画布目前仅规划新文本节点"
    if identifier == "text-video-avatar-import":
        description = "解码已通过 image-upload 导入的自有人物图，保存为独立口播静态图片"
    if identifier in ("tasks","task"):
        description = "本地语音、文案成片、画布规划、采集任务与产物"
    input_schema = old["input_schema"]
    if identifier in ("canvas-create","canvas-delete"):
        field = {"request_id": CAPABILITIES["short-drama-create"]["input_schema"]["properties"]["request_id"]} if identifier=="canvas-create" else {"base_version": CAPABILITIES["canvas-ops"]["input_schema"]["properties"]["base_version"]}
        input_schema = {**input_schema,"properties":{**input_schema["properties"],**field}}
    if identifier == "text-video-avatar-import":
        input_schema = {**input_schema, "properties": {"image_upload_id":{"type":"string","pattern":"^local-[0-9]{1,19}$"}}}
    if identifier in ("collect-video", "collect-transcript"):
        input_schema = {**input_schema, "properties": {"url":{"type":"string", "minLength":8, "maxLength":2048},
            "page_note":{"type":"object"},"media_type":{"type":"string","enum":["video","live-photo"]},"download_authorized":{"type":"boolean"},"source":{"type":"string","enum":["public","tikhub","tikhub-sample","page-export","browser"]}}}
        description = "按具体作品页下载平台许可的完整文件并解码；NASA、Commons，B站可用公开接口，TikHub 需独立授权及确认报价"
    if identifier == "collect-content":
        input_schema = {**input_schema, "properties": {"url": {"type": "string", "minLength": 8, "maxLength": 2048,
                        "description": "单个抖音或小红书作品链接（含官方短链、抖音搜索弹窗）"},
                        "reuse_comments": {"type": "integer", "minimum": 1, "description": "复用同帖已有评论的本地任务编号，仅补正文"},
                        "source": {"type": "string", "enum": ["public", "tikhub", "tikhub-web-v3"], "description": "tikhub-web-v3 仅查一次小红书正文，不取评论；public 从原帖取正文，评论仍用 TikHub"}}}
        description = "加 --body-only 免费从官方分享页仅读正文。hq collect-content 作品链接 可先看报价，加 --max-usd 金额确认。最多2页30条，输出正文评论 Markdown 和 JSON"
    if identifier=="collect-video":
        description+="。实况照片快捷入口：hq live-photo 作品链接 --confirm"
    output_schema = {**old["output_schema"], "properties": {
        **old["output_schema"]["properties"], "scope": {"type": "string", "enum": ["local"]},
    }}
    availability = "independent" if available else "not_migrated"
    if available and (identifier.startswith("inspiration-") or identifier=="text-video-voices"):
        availability = "local_alternative"
    return {**{k: old[k] for k in ("id", "name", "kind", "input_schema", "output_schema", "side_effect", "confirmation_required")},
            "input_schema": input_schema, "output_schema": output_schema, "availability": availability, "runnable": available,
            "requires_auth": False, "description": description, "scope": "local",
            "cost": {"kind": "independent_quote" if identifier in local_jobs.QUOTED | {"audio-generate"} else "none" if available else "unavailable"}}


def main(argv=None):
    try:
        args = cli.build_parser(independent=True).parse_args(argv)
        command = "version" if args.version_flag else args.command
        if command is None or command == "help" or args.show_help or getattr(args, "show_command_help", False):
            result = {"commands": ["status", "doctor", "channels", "capabilities", "describe ID", "run ID", "mcp", "version", "import-record KIND --input @file --confirm","live-photo 作品链接 --confirm","collect-content 作品链接 [--body-only | --max-usd 美元上限]"],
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
        elif command == "collect-content":
            if not args.url:
                raise ValueError("用法：hq collect-content '作品链接' [--max-usd 美元上限]")
            if args.body_only:
                if args.reuse_comments is not None or args.max_usd is not None:
                    raise ValueError("--body-only 独立使用，免费且不采集评论")
                value = collect_content.body_only(args.url)
                if value["delivery"] == "unavailable":
                    raise cli.CliError(4, "body_unavailable", value["body_error"], value)
                result = {"scope": "local", "result": value}
            else:
                with closing(local_store.connect()) as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    result = {"scope": "local", "result": local_jobs.capped_content(db, args.url, args.max_usd, args.reuse_comments)}
        elif command == "live-photo":
            if not args.url:
                raise ValueError("用法：hq live-photo '作品链接' --confirm")
            if not args.confirm:
                raise cli.CliError(11,"confirmation_required","确认该作品允许保存后，加 --confirm 下载实况静图和同项动轨；此命令仅使用免费公开浏览器路线")
            with closing(local_store.connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                result={"scope":"local","result":local_jobs.live_photo(db,args.url)}
        elif command == "import-record":
            if not args.confirm:
                raise cli.CliError(11,"confirmation_required","导入需要 --confirm")
            with closing(local_store.connect()) as db, db:
                db.execute("BEGIN IMMEDIATE")
                value = local_projects.import_record(db,args.kind,cli._load_json(args.input))
            result = {"scope":"local","result":value}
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
                quoted = identifier in local_jobs.QUOTED | {"audio-generate"}
                if quoted and args.confirm and not args.quote_token:
                    raise cli.CliError(11, "quote_required", "请先用相同输入取得报价，再以 --confirm --quote-token 确认")
                if not quoted and args.quote_token:
                    raise ValueError("此操作不接受报价令牌")
                if cap["confirmation_required"] and not quoted and not args.confirm:
                    raise cli.CliError(11, "confirmation_required", "写入本地工作区需要 --confirm")
                if bool(args.file) != (cap["kind"] == "upload") or (args.file and args.input):
                    raise ValueError("导入需要 --file；其他操作使用 --input")
                p = cli._load_json(args.input) if args.input else {}
                if args.url:
                    if args.input or identifier not in ("collect-content","collect-video","collect-transcript"):
                        raise ValueError("--url 仅用于单独提交作品分享链接")
                    p = {"url":args.url}
                    if args.media_type:
                        p["media_type"]=args.media_type
                    if args.source:
                        p["source"]=args.source
                    if args.download_authorized:
                        p["download_authorized"]=True
                elif args.media_type or args.source or args.download_authorized:
                    raise ValueError("这些选项需搭配 --url，或在 --input 内统一指定")
                if cap["kind"] != "upload":
                    cli._validate(cap, p)
                if identifier == "text-video-templates":
                    value = {"templates": [*pixelle_catalog.TEMPLATES, local_creation.TEMPLATE], "scope": "bundled_catalog"}
                elif identifier == "text-video-styles":
                    value = {"styles": [*pixelle_catalog.STYLES, local_creation.STYLE], "default_style": pixelle_catalog.DEFAULT_STYLE}
                elif identifier == "voices":
                    value = {"voices": local_audio.voices()}
                elif identifier == "channels":
                    value = {"channels": local_audio.channels()}
                else:
                    with closing(local_store.connect()) as db, db:
                        db.execute("BEGIN IMMEDIATE")
                        if identifier == "audio-generate":
                            value = local_audio.generate(db, p, args.confirm, args.quote_token)
                        elif identifier in local_projects.ACTIONS:
                            value = local_projects.run(db,identifier,p)
                        elif identifier in local_creation.ACTIONS:
                            value = local_creation.run(db,identifier,p)
                        elif identifier in local_jobs.QUOTED:
                            value = local_jobs.generate(db, identifier, p, args.confirm, args.quote_token)
                        elif identifier.startswith("video-compose-"):
                            value = local_compose.run(db, identifier, p)
                        elif cap["kind"] == "upload":
                            value = local_store.import_file(db, identifier.split("-")[0], args.file)
                        else:
                            value = local_store.manage(db, identifier, p)
                if identifier == "collect-content" and value.get("result", {}).get("delivery") == "unavailable":
                    raise cli.CliError(4, "body_unavailable", value["result"]["body_error"], value)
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
