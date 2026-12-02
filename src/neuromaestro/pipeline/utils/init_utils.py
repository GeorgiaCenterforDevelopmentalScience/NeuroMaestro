import filecmp
import shutil
from pathlib import Path


def init_project_templates(config_dir: Path, force: bool = False) -> tuple[list[str], list[str]]:
    """Copy the bundled configs into config_dir and scripts beside it, returning the sets and existing files that differ."""
    pkg_root = Path(__file__).parent.parent.parent
    src_config = pkg_root / "config"
    study_dir = config_dir.parent

    config_dir.mkdir(parents=True, exist_ok=True)
    copied: list[str] = []
    differing: list[Path] = []

    for fname in ("config.yaml", "hpc_config.yaml"):
        src = src_config / fname
        if src.exists():
            _copy_file(src, config_dir / fname, force, differing)
            copied.append(fname)

    for subdir in ("project_config", "results_check"):
        src = src_config / subdir
        if src.exists():
            _copy_tree(src, config_dir / subdir, force, differing)
            copied.append(f"{subdir}/")

    # the template's config uses scripts/, ds027's uses scripts/ds027
    scripts_out = study_dir / "scripts"
    for bundle, dest, label in (("template", scripts_out, "scripts/"),
                                ("ds027", scripts_out / "ds027", "scripts/ds027/")):
        src = pkg_root / "scripts" / bundle
        if src.exists():
            _copy_tree(src, dest, force, differing)
            copied.append(label)

    return copied, [path.relative_to(study_dir).as_posix() for path in differing]


def _copy_tree(src: Path, dest: Path, force: bool, differing: list[Path]) -> None:
    for path in sorted(src.rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts:
            _copy_file(path, dest / path.relative_to(src), force, differing)


def _copy_file(src: Path, dest: Path, force: bool, differing: list[Path]) -> None:
    if dest.exists():
        if filecmp.cmp(src, dest, shallow=False):
            return
        differing.append(dest)
        if not force:
            return
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dest)
