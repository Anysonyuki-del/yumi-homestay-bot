"""发布脚本守护：地址密钥不写死，失败必清理，范围不漏项，UTF-8 启动不阻断。"""

import ast
import os
import re
import subprocess
from pathlib import Path

import pytest

GATE = Path(__file__).resolve().parents[2] / "scripts" / "release" / "reply_gate.sh"


def _text() -> str:
    """读取门禁脚本。"""
    return GATE.read_text(encoding="utf-8")


def test_gate_script_is_strict_and_always_cleans_up() -> None:
    """严格模式运行；临时目录无论成败都经 trap 清理。"""
    text = _text()

    assert "set -euo pipefail" in text
    assert re.search(r"trap cleanup EXIT", text)
    assert "rm -rf" in text
    assert subprocess.run(["bash", "-n", str(GATE)], check=False).returncode == 0


def test_gate_script_embeds_no_server_address_or_key() -> None:
    """服务器地址和密钥只能由调用方传入：仓库是公开的。"""
    text = _text()

    assert not re.search(r"\b\d{1,3}(?:\.\d{1,3}){3}\b", text)
    assert not re.search(r"root@|\.ssh/|BEGIN [A-Z ]*PRIVATE KEY", text)
    assert '"${DEPLOY_HOST:?' in text and '"${DEPLOY_KEY:?' in text


# 门禁运行器会加载、但不影响回复正文的基础设施模块：改它们不必跑真实模型门禁。
_GATE_INFRASTRUCTURE = {
    "src/homestay_bot/__init__.py",
    "src/homestay_bot/config.py",
    "src/homestay_bot/db.py",
    # 后台状态/日期与批量拒绝格式仅随 operations 仓储导入，不生成客人回复。
    "src/homestay_bot/display.py",
    "src/homestay_bot/worker.py",
    "src/homestay_bot/domain/enums.py",
    "src/homestay_bot/domain/errors.py",
    "src/homestay_bot/domain/models.py",
    "src/homestay_bot/domain/runtime_config.py",
    "src/homestay_bot/domain/schemas.py",
    "src/homestay_bot/domain/task_lifecycle.py",
    "src/homestay_bot/integrations/wecom/api_client.py",
    "src/homestay_bot/integrations/wecom/schemas.py",
    "src/homestay_bot/repositories/operations.py",
    # 生命周期提醒仓储与调度仅随 operations 暂停冲突提醒时导入，不参与交互式客服回复门禁。
    "src/homestay_bot/repositories/lifecycle_reminders.py",
    "src/homestay_bot/repositories/runtime_config.py",
    # 员工转人工卡片与固定状态提示，不经过模型也不改写机器人回复（1.58.0）。
    "src/homestay_bot/services/handoff_card.py",
    "src/homestay_bot/services/lifecycle_reminders.py",
    "src/homestay_bot/services/runtime_config_cipher.py",
}


def _gate_import_closure() -> set[str]:
    """门禁运行器 reply_regression 的站内导入闭包（含函数内的延迟导入）。"""
    root = GATE.parents[2] / "src"

    def path_of(module: str) -> Path | None:
        for candidate in (
            root / f"{module.replace('.', '/')}.py",
            root / module.replace(".", "/") / "__init__.py",
        ):
            if candidate.exists():
                return candidate
        return None

    seen: set[str] = set()
    stack = ["homestay_bot.tools.reply_regression"]
    while stack:
        module = stack.pop()
        path = path_of(module)
        if module in seen or path is None:
            continue
        seen.add(module)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("homestay_bot"):
                stack.append(str(node.module))
                stack.extend(f"{node.module}.{alias.name}" for alias in node.names)
            elif isinstance(node, ast.Import):
                stack.extend(a.name for a in node.names if a.name.startswith("homestay_bot"))
    return {
        str(path.relative_to(GATE.parents[2]))
        for module in seen
        if (path := path_of(module)) is not None
    }


def test_gate_covers_every_module_that_shapes_replies() -> None:
    """门禁运行器加载的模块，除基础设施外都必须在触发清单里：新增回复模块不会被漏掉。"""
    block = re.search(r"REPLY_PATHS=\((.*?)\n\)", _text(), re.S)
    assert block is not None
    listed = {line.strip() for line in block.group(1).splitlines() if line.strip()}

    missing = _gate_import_closure() - _GATE_INFRASTRUCTURE - listed
    assert not missing, f"门禁触发清单漏了：{sorted(missing)}"
    for fixture in ("tests/fixtures/guest_reply_scenarios.json", "requirements.lock"):
        assert fixture in listed
    # 后台页面、仓储和应用装配不触发门禁。
    assert "src/homestay_bot/application.py" not in listed


def test_gate_tests_the_tagged_code_not_the_working_tree() -> None:
    """候选源码、资料和基线一律取自标签，保证测的就是要部署的内容。"""
    text = _text()

    assert 'git archive "$TAG" src/homestay_bot' in text
    assert 'git show "$TAG:tests/fixtures/guest_reply_scenarios.json"' in text
    assert 'git show "$TAG:tests/fixtures/guest_reply_regression_baseline.json"' in text


def _run_gate_in_temp_repo(
    tmp_path: Path, scope: str, changed: str | tuple[str, ...], *,
    tag_baseline: bool = True, change_dependency: bool = False,
    rename: tuple[str, str] | None = None, pyproject_extra: tuple[str, str] = ("", ""),
) -> tuple[subprocess.CompletedProcess[str], Path]:
    """在独立 Git 仓库里改动 changed（一个或多个路径）后运行门禁；ssh/scp 是替身并记录调用。

    返回运行结果和替身调用记录文件路径（文件不存在表示没走到 ssh/scp）。
    tag_baseline=False 时不打基线标签，模拟找不到上一个版本标签；
    change_dependency=True 时候选版本同时改 pyproject.toml 的依赖行（非 version 行）；
    rename=(旧路径, 新路径) 时基线放旧路径、候选原样重命名为新路径（内容不变）；
    pyproject_extra=(基线追加, 候选追加) 追加到两个版本的 pyproject.toml 末尾。
    """
    paths = (changed,) if isinstance(changed, str) else changed
    repo = tmp_path / "repo"
    repo.mkdir()
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    calls = tmp_path / "remote-calls.log"
    # 替身不执行远端命令，只记下被调用过；cat 结果必失败，使 all 走正式的失败出口。
    (fake_bin / "ssh").write_text(
        f'#!/bin/sh\necho ssh >> "{calls}"\n'
        'case "$*" in *"cat"*"result.json"*) exit 17;; *) exit 0;; esac\n',
    )
    (fake_bin / "scp").write_text(f'#!/bin/sh\necho scp >> "{calls}"\nexit 0\n')
    for command in ("ssh", "scp"):
        (fake_bin / command).chmod(0o755)
    env = dict(
        os.environ,
        PATH=f'{fake_bin}:{os.environ["PATH"]}', LC_ALL="en_US.UTF-8",
        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
        GIT_AUTHOR_NAME="Fixture", GIT_AUTHOR_EMAIL="fixture@example.invalid",
        GIT_COMMITTER_NAME="Fixture", GIT_COMMITTER_EMAIL="fixture@example.invalid",
        DEPLOY_HOST="fixture.invalid", DEPLOY_KEY=str(tmp_path / "fixture-key"),
        REPLY_GATE_SCOPE=scope, REPLY_GATE_SCOPE_REASON="本地隔离验证",
    )

    def git(*args: str) -> None:
        """仅操作临时仓库，不读取用户配置或运行钩子。"""
        subprocess.run(["git", *args], cwd=repo, env=env, check=True, capture_output=True)

    git("init", "-q")
    for path in paths + ((rename[0],) if rename else ()):
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text("candidate = 1\n")
    deps = 'dependencies = ["httpx==0.27.0"]\n'
    (repo / "pyproject.toml").write_text(
        f'[project]\nversion = "0.1.0"\n{deps}{pyproject_extra[0]}',
    )
    fixtures = repo / "tests/fixtures"
    fixtures.mkdir(parents=True, exist_ok=True)
    # 场景资料给空列表，tourism 范围才能解析出（空的）场景集合继续往下走。
    (fixtures / "guest_reply_scenarios.json").write_text('{"scenarios": []}\n')
    (fixtures / "guest_reply_regression_baseline.json").write_text("{}\n")
    git("add", ".")
    git("commit", "-qm", "baseline")
    if tag_baseline:
        git("tag", "v0.1.0")
    for path in paths:
        (repo / path).write_text("candidate = 2\n")
    if rename:
        (repo / rename[1]).parent.mkdir(parents=True, exist_ok=True)
        git("mv", rename[0], rename[1])
    if change_dependency:
        deps = 'dependencies = ["httpx==0.28.0"]\n'
    (repo / "pyproject.toml").write_text(
        f'[project]\nversion = "0.1.1"\n{deps}{pyproject_extra[1]}',
    )
    git("add", ".")
    git("commit", "-qm", "candidate")
    git("tag", "v0.1.1")
    result = subprocess.run(
        ["/bin/bash", str(GATE), "v0.1.1"], cwd=repo, env=env,
        capture_output=True, text=True, errors="replace", timeout=30,
    )
    return result, calls


_TOURISM = "src/homestay_bot/integrations/tourism.py"


@pytest.mark.parametrize("scope,expected_returncode", [("skip", 0), ("all", 2)])
def test_gate_handles_utf8_startup_and_missing_result(
    tmp_path: Path, scope: str, expected_returncode: int,
) -> None:
    """用独立 Git 和命令替身验证 UTF-8 启动，缺结果仍拒绝发布。

    改的是旅游模块，skip 才不会被全量规则拒绝。
    """
    result, _ = _run_gate_in_temp_repo(tmp_path, scope, _TOURISM)
    assert result.returncode == expected_returncode, result.stdout + result.stderr
    if scope == "skip":
        assert "REPLY_GATE_SKIPPED_BY_JUDGMENT：本地隔离验证" in result.stdout
    else:
        assert "取不到回归结果" in result.stdout
        assert "REPLY_GATE_PASSED" not in result.stdout


def _listed(name: str) -> set[str]:
    """读取门禁脚本里某个 bash 数组的条目。"""
    block = re.search(rf"\n{name}=\((.*?)\n\)", _text(), re.S)
    assert block is not None, name
    return {line.strip() for line in block.group(1).splitlines() if line.strip()}


def test_scoped_ok_paths_are_a_subset_of_reply_paths() -> None:
    """可按范围跑的名单只能放宽回复链路里的文件，不能引入清单外路径。"""
    scoped = _listed("SCOPED_OK_PATHS")
    assert scoped
    assert scoped <= _listed("REPLY_PATHS")


@pytest.mark.parametrize("scope", ["tourism", "skip", "C01,C02"])
def test_gate_refuses_narrow_scope_when_shared_reply_code_changed(
    tmp_path: Path, scope: str,
) -> None:
    """改到公共回复代码时，任何非 all 范围都在 ssh/scp 之前被拒绝。"""
    result, calls = _run_gate_in_temp_repo(
        tmp_path, scope, "src/homestay_bot/services/answer_policy.py",
    )
    assert result.returncode != 0, result.stdout + result.stderr
    assert "要求全量运行" in result.stdout
    assert "answer_policy.py" in result.stdout
    assert not calls.exists(), "被拒绝的范围不应走到 ssh/scp"


def test_gate_refuses_narrow_scope_without_previous_tag(tmp_path: Path) -> None:
    """找不到上一个版本标签时无法确认改动范围，非 all 范围同样被拒绝。"""
    result, calls = _run_gate_in_temp_repo(tmp_path, "skip", _TOURISM, tag_baseline=False)
    assert result.returncode != 0, result.stdout + result.stderr
    assert "找不到上一个版本标签" in result.stdout
    assert not calls.exists()


def test_gate_allows_tourism_scope_for_tourism_only_change(tmp_path: Path) -> None:
    """只改旅游模块时 tourism 范围不被全量规则拒绝（之后因替身缺结果而失败）。"""
    result, calls = _run_gate_in_temp_repo(tmp_path, "tourism", _TOURISM)
    assert "要求全量运行" not in result.stdout, result.stdout + result.stderr
    assert "门禁范围：tourism" in result.stdout
    assert calls.exists()


def test_gate_refuses_tourism_scope_when_tourism_and_shared_code_changed(
    tmp_path: Path,
) -> None:
    """旅游模块和公共回复代码一起改时，tourism 范围仍被拒绝：放行要求全部改动都在名单里。"""
    result, calls = _run_gate_in_temp_repo(
        tmp_path, "tourism", (_TOURISM, "src/homestay_bot/services/complaint_service.py"),
    )
    assert result.returncode != 0, result.stdout + result.stderr
    assert "要求全量运行" in result.stdout
    assert "complaint_service.py" in result.stdout
    assert not calls.exists(), "被拒绝的范围不应走到 ssh/scp"


def test_gate_refuses_tourism_scope_when_only_dependencies_changed(tmp_path: Path) -> None:
    """只改 pyproject.toml 依赖行（非 version 行）也影响全部场景，tourism 范围被拒绝。"""
    result, calls = _run_gate_in_temp_repo(tmp_path, "tourism", (), change_dependency=True)
    assert result.returncode != 0, result.stdout + result.stderr
    assert "要求全量运行" in result.stdout
    assert "pyproject.toml" in result.stdout
    assert not calls.exists()


def test_gate_skips_when_only_project_version_changed(tmp_path: Path) -> None:
    """只改 [project] 的版本号不算回复链路改动，门禁直接跳过且不连服务器。"""
    result, calls = _run_gate_in_temp_repo(tmp_path, "all", ())
    assert result.returncode == 0, result.stdout + result.stderr
    assert "REPLY_GATE_SKIPPED：" in result.stdout
    assert not calls.exists()


def test_gate_counts_rename_source_path(tmp_path: Path) -> None:
    """把公共回复模块重命名成旅游模块时，源路径也算改动，skip 不能借重命名放行。

    git diff 默认识别重命名，只列新路径（旅游模块在放行名单里），曾因此返回 0。
    """
    result, calls = _run_gate_in_temp_repo(
        tmp_path, "skip", (), rename=("src/homestay_bot/services/answer_policy.py", _TOURISM),
    )
    assert result.returncode == 3, result.stdout + result.stderr
    assert "要求全量运行" in result.stdout
    assert "answer_policy.py" in result.stdout
    assert not calls.exists()


def test_gate_counts_large_dependency_diff(tmp_path: Path) -> None:
    """依赖差分超过管道缓冲区时仍算改了依赖，skip 被拒绝。

    旧写法 grep -q 命中即关管道，上游收到 SIGPIPE，pipefail 让整个判断为假，
    较大的依赖改动被当成没改。差分约 200KB，远超 64KB 管道缓冲。
    """
    lines = "".join(f'    "fixture-package-{i:05d}=={{v}}",\n' for i in range(4000))
    before = "[project.optional-dependencies]\nbulk = [\n" + lines.format(v="1.0") + "]\n"
    after = "[project.optional-dependencies]\nbulk = [\n" + lines.format(v="2.0") + "]\n"
    result, calls = _run_gate_in_temp_repo(
        tmp_path, "skip", _TOURISM, pyproject_extra=(before, after),
    )
    assert result.returncode == 3, result.stdout + result.stderr
    assert "pyproject.toml" in result.stdout
    assert not calls.exists()


def test_gate_counts_optional_dependency_group_named_version(tmp_path: Path) -> None:
    """可选依赖组恰好叫 version 时，它的改动仍算依赖改动；只忽略 [project] 的 version 键。"""
    result, calls = _run_gate_in_temp_repo(
        tmp_path, "tourism", (),
        pyproject_extra=(
            '[project.optional-dependencies]\nversion = ["packaging==23.0"]\n',
            '[project.optional-dependencies]\nversion = ["packaging==24.0"]\n',
        ),
    )
    assert result.returncode == 3, result.stdout + result.stderr
    assert "要求全量运行" in result.stdout
    assert "pyproject.toml" in result.stdout
    assert not calls.exists()
