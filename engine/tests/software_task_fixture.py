"""Author explicit Task inputs for software integration tests."""
import json
import shutil
import tempfile
from pathlib import Path

from lifeworld.plugins.manifest import load_manifest
from lifeworld.plugins.packaging import directory_digest
from lifeworld.plugins.task_submission import compile_task_submission
from lifeworld.plugins.scaffold import compile_app_contract


def compile_software_task(source, output, *, task):
    source, output = Path(source), Path(output)
    with tempfile.TemporaryDirectory(prefix='software-task-fixture-') as temporary:
        root=Path(temporary)
        project=root/'software';shutil.copytree(source,project)
        manifest=load_manifest(project)
        if manifest.value.get('app_contract'):
            compile_app_contract(project,manifest.value)
        author=root/'task';shutil.copytree(task,author)
        path=author/'task.json';value=json.loads(path.read_text())
        for kind,field,entries in [('app',manifest.app,'apps'),('organization',manifest.organization,'organizations')]:
            if not field:continue
            body=json.loads((project/field).read_text());identifier=body['app_id' if kind=='app' else 'package_id'];ref=f'{kind}://{identifier}@{manifest.version}'
            match=next((x for x in value.get(entries,[]) if x['ref'].split('@')[0]==ref.split('@')[0]),None)
            if match:match['ref']=ref
            else:
                row={'ref':ref}
                if kind=='app':
                    binding=manifest.value.get('binding',{})
                    row.update(interfaces=body['supported_interfaces'],grants=body['requested_permissions'],binding={'operator_ref':binding.get('operator_ref',''),'institution_refs':[],'provider_scope':{},'configuration':{}})
                value.setdefault(entries,[]).append(row)
        value['software']=[{'package_id':manifest.package_id,'release_id':manifest.release_id,'kind':manifest.kind,'version':manifest.version,'source_digest':directory_digest(source)}]
        path.write_text(json.dumps(value,ensure_ascii=False,indent=2)+'\n')
        return compile_task_submission(author,output,software_sources=(source,))
