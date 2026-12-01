import shutil
from pathlib import Path


def init_project_templates(config_dir: Path) -> list[str]:
    """Copy the bundled configs into config_dir and the template and ds027 scripts into scripts/ beside it."""
    pkg_root = Path(__file__).parent.parent.parent
    src_config = pkg_root / "config"

    config_dir.mkdir(parents=True, exist_ok=True)
    copied: list[str] = []

    for fname in ("config.yaml", "hpc_config.yaml"):
        src = src_config / fname
        if src.exists():
            shutil.copy2(src, config_dir / fname)
            copied.append(fname)

    for subdir in ("project_config", "results_check"):
        src = src_config / subdir
        if src.exists():
            shutil.copytree(src, config_dir / subdir, dirs_exist_ok=True)
            copied.append(f"{subdir}/")

    # the template's config uses scripts/, ds027's uses scripts/ds027
    scripts_out = config_dir.parent / "scripts"
    for bundle, dest, label in (("template", scripts_out, "scripts/"),
                                ("ds027", scripts_out / "ds027", "scripts/ds027/")):
        src = pkg_root / "scripts" / bundle
        if src.exists():
            shutil.copytree(src, dest, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))
            copied.append(label)

    return copied
