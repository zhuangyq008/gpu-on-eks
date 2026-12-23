"""模型来源：配置校验、解析，以及 model-sync 阶段四种来源的行为。"""

from __future__ import annotations

import json

import pytest

from inferctl.advanced import DEFAULTS, ConfigError, deep_merge, load_advanced, validate
from inferctl.installer import InstallError, run_install
from inferctl.model_source import describe, problem, resolve, with_model
from inferctl.questions import ask_model_source
from inferctl.runner import CommandResult
from inferctl.versions import load_versions

from .conftest import make_console
from .sample_config import generate
from .test_installer import FakeRunner, _applied, _ctx

LOCKED = load_versions()["model"]
COMMIT = "a" * 40
BASE = DEFAULTS["model"]
BUCKET = "qwen-vl-serving-modelbucket-abc"


def _model(**values):
    return {**BASE, **values}


def test_default_is_the_locked_model_from_hugging_face():
    model = resolve(BASE, LOCKED)
    assert (model["id"], model["revision"]) == (LOCKED["id"], LOCKED["revision"])
    assert model["endpoint"] == "https://huggingface.co"
    # 旧版本保存的配置没有 advanced.model
    assert with_model(load_versions(), {})["model"] == model


def test_modelscope_uses_the_revision_locked_per_site():
    for endpoint, revision in LOCKED["modelscope"].items():
        assert resolve(_model(source="modelscope", endpoint=endpoint), LOCKED)["revision"] == revision
    assert resolve(_model(source="modelscope"), LOCKED)["endpoint"] == "https://modelscope.ai"
    with pytest.raises(ValueError, match="没有锁定"):
        resolve(_model(source="modelscope", endpoint="https://ms.corp.example"), LOCKED)


def test_mirror_keeps_the_locked_commit():
    model = resolve(_model(endpoint="https://hf.corp.example"), LOCKED)
    assert model["revision"] == LOCKED["revision"] and model["endpoint"] == "https://hf.corp.example"


def test_s3_name_and_version():
    model = resolve(_model(source="s3", s3_uri="s3://my-bucket/llm/my-model"), LOCKED)
    assert model["id"] == "my-model" and model["s3_uri"] == "s3://my-bucket/llm/my-model/"
    other = resolve(_model(source="s3", s3_uri="s3://other/llm/my-model"), LOCKED)
    assert len(model["revision"]) == 12 and other["revision"] != model["revision"]  # 不同路径不会混用
    named = resolve(_model(source="s3", s3_uri="s3://my-bkt/x/", id="acme/m", revision="v2"), LOCKED)
    assert (named["id"], named["revision"]) == ("acme/m", "v2")
    assert "s3://my-bkt/x/" in describe(named)


@pytest.mark.parametrize(
    "values, message",
    [
        ({"source": "ftp"}, "只能是"),
        ({"id": "a/b"}, "要一起填"),
        ({"id": "a/b", "revision": "main"}, "不能写分支名"),
        ({"id": "../b", "revision": COMMIT}, "格式应该是"),
        ({"endpoint": "http://plain.example"}, "https"),
        ({"s3_uri": "s3://my-bkt/x/"}, "只在 source 是 s3"),
        ({"source": "s3"}, "要填 s3_uri"),
        ({"source": "s3", "s3_uri": "s3://b"}, "不是合法的 S3 路径"),
        ({"source": "s3", "s3_uri": "s3://my-bkt/x/", "endpoint": "https://x"}, "不使用"),
        ({"source": "s3", "s3_uri": "s3://my-bkt/x/", "revision": "2026-12-24-v1"}, "最长 12"),
        ({"source": "s3", "s3_uri": "s3://my-bkt/(x)/"}, "推不出模型名"),
        ({"source": "upload"}, "要填 id"),
        ({"source": "upload", "id": "m", "revision": "v1", "s3_uri": "s3://my-bkt/x/"}, "不使用"),
        ({"source": "upload", "id": "a b", "revision": "v1"}, "模型名只能用"),
    ],
)
def test_invalid_combinations(values, message):
    assert message in (problem(_model(**values)) or "")


def test_extra_args_cannot_override_managed_ones():
    validate({"serving": {"extra_args": ["--trust-remote-code", "--reasoning-parser=qwen3"]}})
    for bad in (["--port=1"], ["--max-model-l=9"], ["--enable-log-req"], ["--config=x"], ["rm -rf"], [1]):
        with pytest.raises(ConfigError, match="extra_args"):
            validate({"serving": {"extra_args": bad}})


def test_question_covers_every_source_and_is_skipped_when_configured():
    advanced = load_advanced(None)
    assert ask_model_source(make_console([""])[0], advanced)["model"] == BASE
    assert ask_model_source(make_console(["2"])[0], advanced)["model"]["source"] == "modelscope"
    s3 = ask_model_source(make_console(["3", "bad", "s3://my-bkt/m/"])[0], advanced)["model"]
    assert (s3["source"], s3["s3_uri"]) == ("s3", "s3://my-bkt/m/")
    up = ask_model_source(make_console(["4", "my-model", ""])[0], advanced)["model"]
    assert (up["source"], up["id"], up["revision"]) == ("upload", "my-model", "v1")
    configured = {**advanced, "model": s3}
    assert ask_model_source(make_console([])[0], configured) == configured
    with pytest.raises(ConfigError, match="推不出模型名"):
        ask_model_source(make_console(["3", "s3://my-bkt/(x)/"])[0], advanced)


class S3Runner(FakeRunner):
    """在 FakeRunner 上加源目录的文件列表和分片索引。"""

    def __init__(self, names=(), shards=(), index=None, **kwargs):
        super().__init__(**kwargs)
        self.names, self.index = names, index or json.dumps({"weight_map": {s: s for s in shards}})

    def run(self, args, **kwargs):
        result = super().run(args, **kwargs)
        if "head-bucket" in args:
            return CommandResult(0, "us-west-2\n")
        if "list-objects-v2" in args:
            prefix = args[args.index("--prefix") + 1]
            return CommandResult(0, "\n".join(prefix + n for n in self.names) or "None")
        if args[:3] == ["aws", "s3", "cp"]:
            return CommandResult(0, self.index)
        return result


FULL = ("config.json", "model.safetensors.index.json", "a.safetensors", "b.safetensors")


def _install(tmp_path, runner, resume=False, **model):
    config = json.loads(generate("new"))
    config = {**config, "advanced": deep_merge(config["advanced"], {"model": model})}
    ctx, out = _ctx(tmp_path, runner, config=config)
    return run_install(ctx, resume=resume), out.getvalue()


def test_s3_source_is_copied_server_side_then_marked(tmp_path):
    runner = S3Runner(FULL, ("a.safetensors", "b.safetensors"))
    _install(tmp_path, runner, source="s3", s3_uri="s3://mine/llm/my-model/", revision="v1")
    commands = runner.commands()
    sync = next(i for i, c in enumerate(commands) if c.startswith("aws s3 sync"))
    assert f"s3://mine/llm/my-model/ s3://{BUCKET}/models/my-model/v1/" in commands[sync]
    assert "--source-region us-west-2" in commands[sync]
    mark = next(i for i, c in enumerate(commands) if "put-object" in c and c.count("_COMPLETE"))
    assert sync < mark
    assert _applied(runner, "Job") == []
    args = _applied(runner, "Deployment")[0]["spec"]["template"]["spec"]["containers"][0]["args"]
    assert args[0] == f"s3://{BUCKET}/models/my-model/v1/"


@pytest.mark.parametrize(
    "names, shards, index, message",
    [
        ((), (), None, "没有找到 config.json"),
        (("config.json",), (), None, "没有找到 config.json 和 .safetensors"),
        (FULL[:3], ("a.safetensors", "b.safetensors"), None, "还缺 1 个权重分片（例如 b.safetensors）"),
        (FULL, (), "{", "读不出来"),
    ],
)
def test_incomplete_weights_never_go_live(tmp_path, names, shards, index, message):
    for model in (
        {"source": "s3", "s3_uri": "s3://mine/m/"},
        {"source": "upload", "id": "m", "revision": "v1"},
    ):
        runner = S3Runner(names, shards, index)
        with pytest.raises(InstallError) as info:
            _install(tmp_path, runner, **model)
        assert info.value.phase == "model-sync" and message in str(info.value)
        assert not any("_COMPLETE" in c and "put-object" in c for c in runner.commands())
        assert _applied(runner, "Deployment") == []


def test_upload_stops_with_the_exact_command_then_resumes(tmp_path):
    model = {"source": "upload", "id": "my-model", "revision": "v1"}
    with pytest.raises(InstallError) as info:
        _install(tmp_path, S3Runner(), **model)
    assert f"aws s3 sync <本地权重目录> s3://{BUCKET}/models/my-model/v1/ --region" in str(info.value)
    runner = S3Runner(FULL, ("a.safetensors", "b.safetensors"))
    state, out = _install(tmp_path, runner, resume=True, **model)
    assert state["completed"][-1] == "serving" and "权重已就绪" in out
    assert not any(c.startswith("aws s3 sync") for c in runner.commands())  # 已经在模型桶里，不再复制


def test_resume_after_switching_model_redoes_the_sync(tmp_path):
    _install(tmp_path, FakeRunner())
    runner = S3Runner(FULL, ("a.safetensors",))
    _, out = _install(tmp_path, runner, resume=True, source="upload", id="m", revision="v1")
    assert "模型和上次部署的不一样" in out
    assert _applied(runner, "Deployment") and not any("cdk" in c for c in runner.commands())
    again = FakeRunner()
    _install(tmp_path, again, resume=True, source="upload", id="m", revision="v1")
    assert _applied(again, "Deployment") == []  # 没有变化：全部跳过


def test_finished_job_is_deleted_so_a_rerun_really_retries(tmp_path):
    runner = FakeRunner()  # 默认：同名 Job 已经结束
    _install(tmp_path, runner)
    commands = runner.commands()
    deleted = next(i for i, c in enumerate(commands) if "delete job model-sync-" in c)
    applied = next(i for i, c in enumerate(runner.calls) if '"Job"' in (c["input"] or ""))
    assert deleted < applied
