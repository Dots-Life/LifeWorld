import json
from pathlib import Path

import pytest

from lifeworld.task_package.agent_filesystem import _target
from lifeworld.apps.package_schema import AppPackageError
from lifeworld.task_package.content_packages import content_package_root
from scripts.maintained_task_sources import source_catalog


def test_distinct_batch_roots_do_not_mix_cached_software(tmp_path, monkeypatch):
    for name in ['first','second']:
        directory=tmp_path/name/'app/product/1.0.0';directory.mkdir(parents=True)
        (directory/'worldengine.json').write_text(json.dumps({'package_id':'product','kind':'app','version':'1.0.0'}))
    monkeypatch.setenv('LIFEWORLD_CONTENT_PACKAGE_ROOT',str(tmp_path/'first'))
    first=source_catalog()[('product','app','1.0.0')]
    monkeypatch.setenv('LIFEWORLD_CONTENT_PACKAGE_ROOT',str(tmp_path/'second'))
    second=source_catalog()[('product','app','1.0.0')]
    assert first!=second
    assert second.is_relative_to(content_package_root())


@pytest.mark.parametrize('path',['History','Bookmarks'])
def test_browser_data_targets_are_exact(path):
    assert _target({'root':'browser','path':path})=={'root':'browser','path':path}


@pytest.mark.parametrize('path',['Preferences','Login Data','Extensions/addon.js','../History','.config/History','/tmp/History'])
def test_browser_overlay_cannot_write_configuration_or_credentials(path):
    with pytest.raises(AppPackageError):_target({'root':'browser','path':path})
