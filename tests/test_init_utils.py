"""
Tests for init_project_templates in pipeline/utils/init_utils.py.
"""

import shutil
from pathlib import Path
import pytest


class TestInitProjectTemplates:

    def test_copies_global_config_files(self, tmp_path):
        from neuromaestro.pipeline.utils.init_utils import init_project_templates
        config_dir = tmp_path / "config"
        copied, _ = init_project_templates(config_dir)

        assert "config.yaml" in copied
        assert "hpc_config.yaml" in copied
        assert (config_dir / "config.yaml").exists()
        assert (config_dir / "hpc_config.yaml").exists()

    def test_copies_project_config_subdir(self, tmp_path):
        from neuromaestro.pipeline.utils.init_utils import init_project_templates
        config_dir = tmp_path / "config"
        copied, _ = init_project_templates(config_dir)

        assert "project_config/" in copied
        assert (config_dir / "project_config").is_dir()
        assert any((config_dir / "project_config").iterdir())

    def test_copies_results_check_subdir(self, tmp_path):
        from neuromaestro.pipeline.utils.init_utils import init_project_templates
        config_dir = tmp_path / "config"
        copied, _ = init_project_templates(config_dir)

        assert "results_check/" in copied
        assert (config_dir / "results_check").is_dir()
        assert any((config_dir / "results_check").iterdir())

    def test_creates_config_dir_if_missing(self, tmp_path):
        from neuromaestro.pipeline.utils.init_utils import init_project_templates
        config_dir = tmp_path / "deep" / "nested" / "config"
        assert not config_dir.exists()
        init_project_templates(config_dir)
        assert config_dir.is_dir()

    def test_scripts_placed_next_to_config(self, tmp_path):
        from neuromaestro.pipeline.utils.init_utils import init_project_templates
        config_dir = tmp_path / "study" / "config"
        copied, _ = init_project_templates(config_dir)

        assert "scripts/" in copied
        scripts_dir = tmp_path / "study" / "scripts"
        assert scripts_dir.is_dir()
        assert any(scripts_dir.glob("*.sh"))
        # the regression: scripts must sit beside config_dir, not inside it
        assert not (config_dir / "scripts").exists()

    def test_ds027_config_finds_its_copied_scripts(self, tmp_path):
        from unittest.mock import patch
        import yaml
        import neuromaestro
        from neuromaestro.pipeline.utils.config_utils import resolve_scripts_dir
        from neuromaestro.pipeline.utils.init_utils import init_project_templates
        config_dir = tmp_path / "study" / "config"
        copied, _ = init_project_templates(config_dir)

        assert "scripts/ds027/" in copied
        ds027 = yaml.safe_load((config_dir / "project_config" / "ds027_config.yaml").read_text(encoding="utf-8"))
        with patch("neuromaestro.pipeline.utils.config_utils._config_dir", config_dir):
            scripts_dir = resolve_scripts_dir(ds027)
        bundled = Path(neuromaestro.__file__).parent / "scripts" / "ds027"
        names = {p.name for p in bundled.iterdir() if p.name != "__pycache__"}
        assert names and names <= {p.name for p in scripts_dir.iterdir()}
        # ds027 keeps its own folder instead of mixing into the template scripts
        assert not (tmp_path / "study" / "scripts" / "emomatching_preprocess.sh").exists()

    def test_idempotent_on_repeat_call(self, tmp_path):
        from neuromaestro.pipeline.utils.init_utils import init_project_templates
        config_dir = tmp_path / "config"
        init_project_templates(config_dir)
        copied2, differing = init_project_templates(config_dir)
        assert "config.yaml" in copied2
        assert differing == []


class TestRerunKeepsEditedFiles:

    @staticmethod
    def _edited_study(tmp_path):
        from neuromaestro.pipeline.utils.init_utils import init_project_templates
        config_dir = tmp_path / "study" / "config"
        init_project_templates(config_dir)
        hpc = config_dir / "hpc_config.yaml"
        script = sorted((tmp_path / "study" / "scripts" / "ds027").glob("*.sh"))[0]
        removed = config_dir / "config.yaml"
        own = config_dir / "project_config" / "my_study_config.yaml"
        hpc.write_text("# my partition\n", encoding="utf-8")
        script.write_text("# my script\n", encoding="utf-8")
        removed.unlink()
        own.write_text("# my project\n", encoding="utf-8")
        return config_dir, hpc, script, removed, own

    def test_edited_files_are_kept_and_named(self, tmp_path):
        from neuromaestro.pipeline.utils.init_utils import init_project_templates
        config_dir, hpc, script, removed, own = self._edited_study(tmp_path)
        _, differing = init_project_templates(config_dir)
        assert differing == ["config/hpc_config.yaml", f"scripts/ds027/{script.name}"]
        assert hpc.read_text(encoding="utf-8") == "# my partition\n"
        assert script.read_text(encoding="utf-8") == "# my script\n"
        assert removed.is_file()
        assert own.read_text(encoding="utf-8") == "# my project\n"

    def test_force_replaces_edited_files_and_names_them(self, tmp_path):
        import neuromaestro
        from neuromaestro.pipeline.utils.init_utils import init_project_templates
        config_dir, hpc, script, _, own = self._edited_study(tmp_path)
        _, differing = init_project_templates(config_dir, force=True)
        assert differing == ["config/hpc_config.yaml", f"scripts/ds027/{script.name}"]
        package = Path(neuromaestro.__file__).parent
        assert hpc.read_bytes() == (package / "config" / "hpc_config.yaml").read_bytes()
        assert script.read_bytes() == (package / "scripts" / "ds027" / script.name).read_bytes()
        # a file of the user's own name is never the bundle's to replace
        assert own.read_text(encoding="utf-8") == "# my project\n"
