"""命令行入口：inferctl preflight / deploy。"""

from __future__ import annotations

import argparse
import json
import os
import re
import traceback
from dataclasses import dataclass
from typing import Any, Callable, Dict, Mapping, Optional, Sequence

from . import build_info
from .advanced import C_SLA_RANGE, ConfigError, load_advanced, validate
from .autoscaling import scaled_objects
from .capacity import max_replicas_by_quota
from .catalog import GPU_QUOTA_CODE, MAX_GPU_REPLICAS, PROFILES
from .console import Aborted, Console
from .endpoints import plan_endpoints, wanted_interface_endpoints
from .gateway import AwsGateway, GatewayError
from .installer import InstallError
from .model_source import describe, with_model
from .models import DeploymentConfig, migrate_config
from .names import is_hosted_zone, is_k8s_name
from .paths import DeploymentPaths, write_private
from .placement import preferred_zone
from .preflight import PreflightReport, pick_system_instance_type, run_preflight
from .questions import MAX_DNS_ZONES, ask_all, ask_az_affinity, ask_model_source, validate_email
from .render import show_preflight, summary_lines
from .settings import Change, apply_settings, consequences, show
from .store import save_config
from .toolchain import ToolError
from .versions import VersionsError, load_versions
from .workspace import WorkspaceError, choose_infra_dir

EXIT_OK = 0
EXIT_PREFLIGHT_FAILED = 1
EXIT_ABORTED = 2
EXIT_CONFIG_ERROR = 3
EXIT_AWS_ERROR = 4
EXIT_UNEXPECTED = 5
EXIT_INSTALL_FAILED = 6

DEFAULT_NAME = "qwen-vl"
_NAME = re.compile(r"^[a-z][a-z0-9-]{1,18}[a-z0-9]$")

GatewayFactory = Callable[[Optional[str]], AwsGateway]


@dataclass(frozen=True)
class InstallRequest:
    name: str
    region: str
    account: str
    config: Mapping[str, Any]
    config_path: str
    cdk_bootstrapped: bool
    resume: bool
    console: Console


InstallFn = Callable[[InstallRequest], None]


def _default_gateway(region: Optional[str]) -> AwsGateway:
    from .aws_gateway import Boto3Gateway  # 延迟导入：单元测试不需要 boto3

    return Boto3Gateway(region=region)


def _default_install(request: InstallRequest) -> None:  # pragma: no cover — 真实执行，由 E2E 验证
    from .installer import InstallContext, run_install
    from .paths import INFRA_DIR, bin_dir
    from .runner import SubprocessRunner
    from .toolchain import detect_arch, ensure_tools, missing_commands

    missing = missing_commands()
    if missing:
        raise ToolError(f"缺少命令：{', '.join(missing)}（CloudShell 自带；在跳板机上运行时需要先安装）")
    request.console.status("info", f"inferctl {build_info.describe()}")
    infra_dir = choose_infra_dir(
        INFRA_DIR, os.path.expanduser("~"), lambda text: request.console.status("info", text)
    )
    versions = load_versions()
    request.console.status("info", "准备 kubectl / helm（锁定版本，校验 sha256）")
    tools = ensure_tools(versions, bin_dir(), detect_arch())
    env = {"AWS_REGION": request.region, "AWS_DEFAULT_REGION": request.region}
    ctx = InstallContext(
        name=request.name,
        region=request.region,
        account=request.account,
        config=request.config,
        config_path=request.config_path,
        paths=DeploymentPaths.for_name(request.name).ensure(),
        versions=versions,
        tools=tools,
        runner=SubprocessRunner(env, extra_path=[bin_dir()]),
        console=request.console,
        infra_dir=infra_dir,
        cdk_bootstrapped=request.cdk_bootstrapped,
    )
    run_install(ctx, resume=request.resume)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="inferctl", description="Qwen-VL on EKS 部署工具")
    parser.add_argument("--version", action="version", version=f"inferctl {build_info.describe()}")
    parser.add_argument("--debug", action="store_true", help="出错时打印完整的调用栈")
    sub = parser.add_subparsers(dest="command")
    for name, help_text in (
        ("preflight", "只做环境检查（只读）"),
        ("deploy", "环境检查 + 提问 + 确认 + 部署"),
    ):
        cmd = sub.add_parser(name, help=help_text)
        cmd.add_argument("--name", default=DEFAULT_NAME, help=f"部署名称（默认 {DEFAULT_NAME}）")
        cmd.add_argument("--region", default=None, help="默认使用 CloudShell 的 AWS_REGION")
        cmd.add_argument("--config", default=None, help="高级配置文件 config.yaml（可选）")
        if name == "deploy":
            cmd.add_argument("--yes", action="store_true", help="不提问，全部使用默认值")
            cmd.add_argument(
                "--approve", action="store_true", help="不再确认，直接部署（和 --yes 一起用于自动化）"
            )
            cmd.add_argument("--plan", action="store_true", help="只生成并保存配置，不部署")
            cmd.add_argument("--resume", action="store_true", help="用上次保存的配置，从中断的阶段继续")
            cmd.add_argument(
                "--update",
                action="store_true",
                help="用上次保存的配置重新执行全部阶段（升级交付包后使用，不提问）",
            )
            cmd.add_argument(
                "--set",
                action="append",
                default=[],
                metavar="键=值",
                dest="settings",
                help="和 --update 一起用：改一项配置，例如 gpu.maxReplicas=4，可以写多次",
            )
            cmd.add_argument(
                "--output", default=None, help="配置保存路径（默认 ~/.inferctl/<name>/config.json）"
            )
    return parser


def validate_name(name: str) -> None:
    if not _NAME.fullmatch(name):
        raise ConfigError("部署名称只能用小写字母、数字和连字符，3~20 个字符，以字母开头")


def main(
    argv: Optional[Sequence[str]] = None,
    gateway_factory: GatewayFactory = _default_gateway,
    console: Optional[Console] = None,
    install: Optional[InstallFn] = None,
) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return EXIT_CONFIG_ERROR
    con = console or Console(assume_defaults=getattr(args, "yes", False))
    try:
        validate_name(args.name)
        install_fn = install or _default_install  # 调用时再解析，测试可以替换
        if getattr(args, "resume", False) and getattr(args, "update", False):
            raise ConfigError("--resume 和 --update 只能选一个")
        if getattr(args, "plan", False) and (args.resume or args.update):
            raise ConfigError("--plan 只用于首次部署，不能和 --resume / --update 一起用")
        if getattr(args, "settings", None) and not args.update:
            raise ConfigError(
                "--set 要和 --update 一起用（首次部署的配置写在 config.yaml 里，用 --config 指定）"
            )
        if getattr(args, "resume", False) or getattr(args, "update", False):
            return _resume(con, gateway_factory(args.region), args, install_fn)
        advanced = load_advanced(args.config)
        gw = gateway_factory(args.region)
        report = run_preflight(gw, args.name, advanced)
        show_preflight(con, report)
        if not report.passed:
            con.line()
            con.status("fail", "环境检查没有通过，请先处理上面标 ✗ 的问题")
            return EXIT_PREFLIGHT_FAILED
        if args.command == "preflight":
            return EXIT_OK
        return _deploy(con, report, gw, advanced, args, install_fn)
    except (ConfigError, VersionsError) as exc:
        con.status("fail", str(exc))
        return EXIT_CONFIG_ERROR
    except GatewayError as exc:
        con.status("fail", str(exc))
        return EXIT_AWS_ERROR
    except (InstallError, ToolError, WorkspaceError) as exc:
        return _install_failed(con, exc, args.name)
    except Aborted as exc:
        con.line()
        con.status("info", f"{exc}，没有做任何改动")
        return EXIT_ABORTED
    except KeyboardInterrupt:
        con.line()
        con.status(
            "info",
            "已中断。已经提交给 CloudFormation 的变更会继续执行；之后运行 ./inferctl deploy --resume 继续",
        )
        return EXIT_ABORTED
    except Exception as exc:  # noqa: BLE001 — 兜底：客户不应该看到 Python 调用栈
        con.status("fail", f"意外错误：{type(exc).__name__}: {exc}")
        con.line("      请把这段输出发给交付团队，或加 --debug 重新运行查看详情")
        if args.debug:
            con.line(traceback.format_exc())
        return EXIT_UNEXPECTED


def _install_failed(con: Console, exc: Exception, name: str) -> int:
    phase = getattr(exc, "phase", "准备工具")
    con.line()
    con.status("fail", f"部署在「{phase}」阶段失败：{exc}")
    con.line(f"      处理好之后运行 ./inferctl deploy --name {name} --resume，会从这个阶段继续")
    return EXIT_INSTALL_FAILED


def _deploy(
    con: Console,
    report: PreflightReport,
    gw: AwsGateway,
    advanced: Mapping[str, Any],
    args: argparse.Namespace,
    install: InstallFn,
) -> int:
    saved = os.path.isfile(DeploymentPaths.for_name(report.name).config)
    if (report.existing_deployment or saved) and not (args.plan and args.output):
        where = (
            "账号里已经有这个部署的 CloudFormation 栈"
            if report.existing_deployment
            else "本机已经保存了它的配置"
        )
        raise ConfigError(
            f"名为 {report.name} 的部署已经存在（{where}）。用保存的配置部署或继续请运行 ./inferctl deploy --resume，"
            f"重新执行所有阶段用 --update；要改参数，改 ~/.inferctl/{report.name}/config.json 后再 --update。"
            "重新提问会覆盖保存的配置，所以这里不再继续（只想看看新的配置，可以加 --plan --output <另一个路径>；"
            "确实要从头来，先删掉保存的配置）"
        )
    answers, selection = ask_all(con, report, gw, advanced)
    advanced = ask_model_source(con, ask_az_affinity(con, selection, advanced))
    system_type = pick_system_instance_type(selection, report.offerings)
    if system_type is None:
        con.status("fail", "所选 AZ 里没有可用的系统节点机型")
        return EXIT_PREFLIGHT_FAILED
    endpoints = plan_endpoints(
        advanced["network"]["interface_endpoints"],
        answers.network,
        answers.features,
        selection.zone_ids,
        gw.endpoint_service_zones(wanted_interface_endpoints(answers.features)),
    )
    config = DeploymentConfig(
        name=report.name,
        account=report.account,
        region=report.region,
        admin_principal_arn=report.principal_arn,
        selection=selection,
        system_instance_type=system_type,
        observability_mode=report.observability_mode,
        answers=answers,
        endpoints=endpoints,
        advanced=advanced,
    )
    _check_scaling(config.to_dict())
    model = _resolve_model(config.to_dict())
    con.heading("[3/3] 确认")
    for line in summary_lines(config, report, model):
        con.line(line)
    if not args.plan:
        con.line(
            "  确认后会在这个账号里创建上面的资源（CloudFormation + Helm），首次约 30~40 分钟（含权重同步）"
        )
    if not con.ask_bool("继续？", True):
        raise Aborted("已取消")
    path = save_config(config, args.output or DeploymentPaths.for_name(report.name).config)
    con.status("ok", f"配置已保存：{path}")
    if args.plan or (not con.interactive and not args.approve):
        hint = "" if args.plan else "（非交互模式需要再加 --approve 才会部署）"
        con.status("info", f"只保存了配置，没有在账号里创建任何资源{hint}")
        return EXIT_OK
    _confirm_bootstrap(con, report, args.approve)
    request = _request(con, report.name, report.region, report.account, config.to_dict(), path)
    install(InstallRequest(**{**request.__dict__, "cdk_bootstrapped": report.cdk_bootstrapped}))
    _print_done(con, report.name, config.to_dict())
    return EXIT_OK


def _confirm_bootstrap(con: Console, report: PreflightReport, approved: bool) -> None:
    if report.cdk_bootstrapped:
        return
    con.line()
    con.status(
        "info",
        "首次部署需要在这个账号和 region 执行 cdk bootstrap（创建 CDKToolkit 栈：一个 S3 桶和几个 IAM 角色）",
    )
    if not approved and not con.ask_bool("同意执行 cdk bootstrap？", True):
        raise Aborted("没有同意 cdk bootstrap")


def _resume(con: Console, gw: AwsGateway, args: argparse.Namespace, install: InstallFn) -> int:
    path = args.output or DeploymentPaths.for_name(args.name).config
    try:
        with open(path, encoding="utf-8") as handle:
            config: Dict[str, Any] = json.load(handle)
    except (OSError, ValueError) as exc:
        raise ConfigError(f"找不到可以继续的部署配置 {path}，请先运行 ./inferctl deploy") from exc
    _validate_saved_config(config, gw)
    migrated, changes = apply_settings(migrate_config(config), args.settings)
    validate(migrated["advanced"])  # 手改过的高级配置也要重新校验
    _validate_saved_gpu_numbers(migrated["gpu"])
    _validate_saved_addons(migrated["addons"])
    _validate_email(migrated)
    _check_scaling(migrated)
    con.status("info", f"模型：{describe(_resolve_model(migrated))}")
    if args.settings:
        _confirm_changes(con, gw, migrated, changes, args)
    if migrated != config:
        if changes:
            write_private(f"{path}.bak", json.dumps(config, ensure_ascii=False, indent=2) + "\n")
        write_private(path, json.dumps(migrated, ensure_ascii=False, indent=2) + "\n")
        if changes:
            con.status("ok", f"配置已保存，改之前的在 {path}.bak")
        else:
            con.status("info", "已为保存的配置补上新版本新增的字段（不改变你的选择）")
    action = "更新" if args.update else "继续部署"
    con.status("info", f"{action} {config['name']}（{config['account']} / {config['region']}）")
    request = _request(con, config["name"], config["region"], config["account"], migrated, path)
    bootstrapped = gw.stack_status("CDKToolkit") is not None
    install(
        InstallRequest(**{**request.__dict__, "cdk_bootstrapped": bootstrapped, "resume": not args.update})
    )
    _print_done(con, config["name"], migrated)
    return EXIT_OK


def _validate_email(config: Mapping[str, Any]) -> None:
    found = validate_email(config["features"].get("alertEmail") or "")
    if found:
        raise ConfigError(found)


def _confirm_changes(
    con: Console,
    gw: AwsGateway,
    config: Mapping[str, Any],
    changes: Sequence[Change],
    args: argparse.Namespace,
) -> None:
    """列出「旧值 → 新值」，确认后才保存和部署。"""
    if not changes:
        con.status("info", "这些配置本来就是这个值，没有变化")
        return
    con.heading("要修改的配置")
    for change in changes:
        con.line(f"  {change.key}：{show(change.old)} → {show(change.new)}")
    notes, dangerous = consequences(changes, config["account"])
    for note in notes:
        con.status("warn", note)
    if any(change.key == "gpu.maxReplicas" for change in changes):
        _warn_quota(con, gw, config["gpu"])
    if args.approve:
        return
    if not con.interactive:
        raise Aborted("非交互模式需要再加 --approve 才会修改配置")
    if not con.ask_bool("保存并更新？", not dangerous):
        raise Aborted("已取消")


def _warn_quota(con: Console, gw: AwsGateway, gpu: Mapping[str, Any]) -> None:
    """按总配额检查每个机型（已用的里面包含这个部署自己的 GPU，所以不减）。"""
    limit = gw.quota("ec2", GPU_QUOTA_CODE)
    for saved in gpu["profiles"] if limit is not None else ():
        profile = next((p for p in PROFILES if p.name == saved["name"]), None)
        if profile and max_replicas_by_quota(profile, limit) < gpu["maxReplicas"]:
            con.status(
                "warn",
                f"{profile.instance_type} 跑满 {gpu['maxReplicas']} 个副本需要 "
                f"{profile.vcpus_for(gpu['maxReplicas'])} vCPU，G/VT 配额只有 {limit:.0f}，超出的扩不出来",
            )


_ACCOUNT = re.compile(r"^\d{12}$")
_REGION = re.compile(r"^[a-z]{2}(-[a-z]+)+-\d$")
_PREFIX = re.compile(r"^[a-z0-9][a-z0-9._-]*/$")


def _check_scaling(config: Mapping[str, Any]) -> None:
    """扩缩容和 AZ 放置的配置（比如 advanced.scaling.c_sla 里的 profile 名）要到最后的 serving 阶段才用到：
    在安装开始前先生成一次，写错了马上报，而不是等十几分钟之后。"""
    try:
        scaled_objects(config)
        preferred_zone(config)
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc


def _resolve_model(config: Mapping[str, Any]) -> Mapping[str, Any]:
    """模型来源写错了要在安装开始前报错。"""
    try:
        return with_model(load_versions(), config)["model"]
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc


def _validate_saved_names(config: Mapping[str, Any]) -> None:
    """这些名字会拼进 K8s 清单和 PromQL。"""
    serving = config.get("serving") or {}
    names = [
        serving.get(k) for k in ("namespace", "vllmServiceAccount", "syncServiceAccount") if k in serving
    ]
    prefixes = [str(serving[k]) for k in ("modelPrefix", "compileCachePrefix") if k in serving]
    # 两个前缀不能互相包含：同步 Job 能写模型前缀，包含了缓存前缀就等于能往编译缓存里写代码
    overlapping = len(prefixes) == 2 and (
        prefixes[0].startswith(prefixes[1]) or prefixes[1].startswith(prefixes[0])
    )
    if (
        not all(is_k8s_name(n) for n in names)
        or not all(_PREFIX.fullmatch(p) for p in prefixes)
        or overlapping
    ):
        raise ConfigError("保存的部署配置里 serving 的命名格式不对，请重新运行 ./inferctl deploy")
    profiles = (config.get("gpu") or {}).get("profiles") or []
    if not all(isinstance(p, Mapping) and is_k8s_name(p.get("name")) for p in profiles):
        raise ConfigError("保存的部署配置里 GPU profile 的名字格式不对，请重新运行 ./inferctl deploy")


def _int_in(value: Any, low: int, high: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and low <= value <= high


def _validate_saved_gpu_numbers(gpu: Mapping[str, Any]) -> None:
    """这些数值决定扩缩容阈值和副本数上限（也就是 GPU 成本）。"""
    low, high = gpu.get("minReplicas", 1), gpu.get("maxReplicas", 1)
    profiles = gpu.get("profiles") or []
    ok = (
        _int_in(low, 1, MAX_GPU_REPLICAS)
        and _int_in(high, 1, MAX_GPU_REPLICAS)
        and low <= high
        and all(_int_in(p.get("tensorParallel", 1), 1, 8) for p in profiles)
        and all("cSla" not in p or _int_in(p["cSla"], *C_SLA_RANGE) for p in profiles)
    )
    if not ok:
        raise ConfigError("保存的部署配置里 GPU 副本数或 profile 参数不对，请重新运行 ./inferctl deploy")


def _validate_saved_addons(addons: Any) -> None:
    """集群插件的选择会进入 CloudFormation（IAM 权限范围）和 Helm values。旧配置没有这一节，由迁移补上。"""
    if addons is None:
        return
    try:
        ingress = addons["ingress"]["enabled"]
        dns = addons["externalDns"]
        zones = dns["hostedZones"]
        ok = (
            isinstance(ingress, bool)
            and isinstance(dns["enabled"], bool)
            and isinstance(zones, list)
            and len(zones) <= MAX_DNS_ZONES
            and all(isinstance(z, Mapping) and is_hosted_zone(z.get("id"), z.get("name")) for z in zones)
            and len({z["id"] for z in zones}) == len(zones)
            and (not dns["enabled"] or (ingress and bool(zones)))
        )
    except (KeyError, TypeError):
        ok = False
    if not ok:
        raise ConfigError(
            "保存的部署配置里 addons 不对：ExternalDNS 需要先启用 Web 应用入口，并且至少选一个合法的托管区域"
        )


def _validate_saved_config(config: Mapping[str, Any], gw: AwsGateway) -> None:
    """保存的配置会进入 aws/cdk 命令行和本地路径：继续之前重新校验，并确认没有换账号或 region。"""
    try:
        name, account, region = str(config["name"]), str(config["account"]), str(config["region"])
    except KeyError as exc:
        raise ConfigError(f"保存的部署配置缺少字段：{exc}") from exc
    validate_name(name)
    if not _ACCOUNT.fullmatch(account) or not _REGION.fullmatch(region):
        raise ConfigError("保存的部署配置里账号或 region 格式不对，请重新运行 ./inferctl deploy")
    _validate_saved_names(config)
    _validate_saved_gpu_numbers(config.get("gpu") or {})
    _validate_saved_addons(config.get("addons"))
    caller_account, _ = gw.caller_identity()
    if caller_account != account or gw.region() != region:
        raise ConfigError(
            f"当前登录的是 {caller_account} / {gw.region()}，但这个部署属于 {account} / {region}。"
            "请在正确的账号和 region 打开 CloudShell"
        )


def _request(
    con: Console, name: str, region: str, account: str, config: Mapping[str, Any], path: str
) -> InstallRequest:
    return InstallRequest(
        name, region, account, config, path, cdk_bootstrapped=False, resume=False, console=con
    )


def _print_done(con: Console, name: str, config: Mapping[str, Any]) -> None:
    paths = DeploymentPaths.for_name(name)
    con.line()
    con.status("ok", f"部署完成：{name}")
    con.line(f"      kubectl 配置：export KUBECONFIG={paths.kubeconfig}")
    con.line(
        "      客户的非 GPU 业务直接 kubectl apply 即可，会调度到通用 CPU 节点池（Karpenter 按需扩出节点）"
    )
    con.line("      持久卷：默认 StorageClass 是加密的 gp3；HPA 可以按 CPU / 内存扩缩容（metrics-server）")
    if config["advanced"]["observability"].get("enabled"):
        con.line(f"      可观测性：CloudWatch 面板 {name}-{config['region']}-inference，用法见 docs/04 §6")
    if (config.get("addons") or {}).get("ingress", {}).get("enabled"):
        con.line(
            "      Web 应用入口：Ingress 用 ingressClassName: alb；公网 ALB 请挂 WAF（ARN 见上面的提示），"
            "用法见 docs/04 §5.8"
        )
