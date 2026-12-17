"""为课程项目盘点 Git 差异和单测，按需在临时副本执行离线验收。"""
import argparse
import ast
import io
import json
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[4]
SRC = "course/src"


def git(*args):
    return subprocess.run(["git", *args], cwd=ROOT, stdout=subprocess.PIPE, check=True).stdout


def revision(ref):
    return git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()


def paths(*args):
    return {p for p in git(*args).decode("utf-8").split("\0") if p}


def changed(base, head):
    parent = git("merge-base", base, head or "HEAD").decode().strip()
    args = [parent, head] if head else [parent]
    files = paths("diff", "--no-ext-diff", "--no-renames", "--name-only", "-z", *args, "--")
    if not head:
        files.update(paths("ls-files", "-z", "--others", "--exclude-standard"))
    return parent, files


def tests_in(source):
    """静态盘点不导入被审代码，包含跳过的测试。实际执行情况看 unittest 输出。"""
    for file in sorted(source.rglob("test_*.py")):
        name = file.relative_to(source).as_posix()
        try:
            tree = ast.parse(file.read_bytes(), filename=name)
        except (SyntaxError, ValueError) as exc:
            yield name, {"parseError": str(exc)}
            continue
        yield name, [f"{cls.name}.{fn.name}" for cls in tree.body if isinstance(cls, ast.ClassDef)
                     for fn in cls.body if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
                     and fn.name.startswith("test_")]


def plan(base, head, source):
    parent, files = changed(base, head)
    packages = {PurePosixPath(f).parent.relative_to(SRC).as_posix()
                for f in files if f.startswith(SRC + "/") and f.endswith(".py")}
    inventory = dict(tests_in(source))
    nearby = {p: names for p, names in inventory.items()
              if PurePosixPath(p).parent.as_posix() in packages}
    return {"base": base, "mergeBase": parent, "head": head or "WORKTREE",
            "changed": sorted(files), "testFiles": sorted(inventory),
            "samePackageCases": nearby,
            "packagesWithoutLocalTests": sorted(packages - {
                PurePosixPath(p).parent.as_posix() for p in nearby})}


def included(path):
    parts = PurePosixPath(path).parts
    return (path.startswith(("course/src/", "course/deploy/", "course/skills/"))
            and not set(parts).intersection({".local", ".evidence", "private", "__pycache__"})
            and "kubeconfig" not in parts[-1].lower())


def snapshot(dest, head):
    if head:
        raw = git("archive", "--format=tar", head, "course")
        with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
            # 仅导出普通文件，不跟随仓库内符号链接。
            archive.extractall(dest, members=(m for m in archive if m.isfile() and included(m.name)),
                               filter="data")
    else:
        for name in paths("ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", "course"):
            if not included(name):
                continue
            path = ROOT / name
            if not path.is_file() or path.is_symlink() or not path.resolve().is_relative_to(ROOT):
                continue
            target = dest / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
    source = dest / SRC
    if not source.is_dir():
        raise ValueError(f"找不到 {SRC}，请核对目标版本")
    return source


# 在独立进程里发现用例，工作目录与项目的 unittest discover 入口一致。
# 独立复现文件放在另一个目录，避免被仓库测试重复发现。
RUNNER = """
import sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path.cwd()))
suite = unittest.defaultTestLoader.discover(sys.argv[1], pattern='test_*.py')
result = unittest.TextTestRunner(verbosity=2 if sys.argv[2]=='verbose' else 1).run(suite)
if not result.wasSuccessful():
    sys.exit(1)
if result.testsRun == len(result.skipped):
    sys.exit('没有实际执行的测试，请检查发现路径和跳过原因')
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    inspect = modes.add_parser("plan", help="只读盘点差异和测试，不执行目标代码")
    inspect.add_argument("--base", default="origin/master", help="比较的目标分支或提交")
    run = modes.add_parser("run", help="仅对已检查的可信代码运行离线测试，临时目录不提供安全隔离")
    run.add_argument("--probe", type=Path, help="只执行指定的独立 unittest 文件")
    run.add_argument("--timeout", type=int, default=180, help="测试进程超时秒数")
    for child in (inspect, run):
        refs = child.add_mutually_exclusive_group()
        refs.add_argument("--head", default="HEAD", help="本地已有的待验提交，默认 HEAD")
        refs.add_argument("--worktree", action="store_true", help="改用当前工作区，包含未提交和未忽略的新文件")
    args = parser.parse_args()
    try:
        head = None if args.worktree else revision(args.head)
        with tempfile.TemporaryDirectory(prefix="course-review-") as folder:
            dest = Path(folder)
            source = snapshot(dest, head)
            if args.mode == "plan":
                print(json.dumps(plan(revision(args.base), head, source), ensure_ascii=False, indent=2))
                return 0
            start = "."
            if args.probe:
                start = dest / "cases"
                start.mkdir()
                shutil.copyfile(args.probe, start / "test_review.py")
            print(f"{head or 'WORKTREE'}  {args.probe.name if args.probe else 'course/src'}", flush=True)
            command = [sys.executable, "-I", "-B", "-X", "utf8", "-c", RUNNER,
                       str(start), "verbose" if args.probe else "normal"]
            return subprocess.run(command, cwd=source, timeout=args.timeout, check=False).returncode
    except (OSError, ValueError, tarfile.TarError, subprocess.SubprocessError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    sys.exit(main())
