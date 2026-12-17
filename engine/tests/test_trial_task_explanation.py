import json
from scripts.trial_task_explanation import load_task_explanation


def test_sealed_role_policy_and_software_are_projected_without_controller_secrets(
    tmp_path,
):
    path = tmp_path / "environment/lifeworld-engine/task.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "schema_id": "lifeworld.task-package",
                "projection": "engine",
                "task_id": "task",
                "persona": {"identity": {"name": "用户"}},
                "model_key": "private",
                "apps": [
                    {
                        "app_id": "mail",
                        "display_name": "邮箱",
                        "version": "1",
                        "domain": "mail.example",
                        "runtime": {"private": "hidden"},
                    }
                ],
                "app_interfaces": {"mail": ["gui"]},
                "actors": {
                    "principal": {"actor_id": "user"},
                    "members": [
                        {
                            "actor_id": "clerk",
                            "display_name": "前台",
                            "authority": {"capabilities": []},
                            "policy": {
                                "facts": {"hours": "09:00"},
                                "scenario": {
                                    "triggers": [{"kind": "incoming_message"}]
                                },
                                "persona": {"identity": {"name": "周宁"}},
                            },
                        }
                    ],
                },
                "opening": {
                    "starts_at": "2026-10-01",
                    "handoff_at": "2026-10-02",
                    "steps": [],
                },
            }
        )
    )
    result = load_task_explanation(tmp_path)
    assert result["actors"][1]["scenario"]["triggers"][0]["kind"] == "incoming_message"
    assert result["actors"][1]["persona"]["identity"]["name"] == "周宁"
    assert result["apps"][0]["interfaces"] == ["gui"]
    assert "private" not in json.dumps(result)


def test_missing_description_does_not_fabricate_a_persona(tmp_path):
    assert load_task_explanation(tmp_path)["available"] is False


def test_initial_files_follow_sealed_overlay_order_and_preview_only_owned_blobs(tmp_path):
    import hashlib
    bundle=tmp_path/'environment/lifeworld-engine'
    bundle.mkdir(parents=True)
    (bundle/'task.json').write_text(json.dumps({'schema_id':'lifeworld.task-package','projection':'engine','task_id':'files'}))
    fs=tmp_path/'environment/lifeworld-agent-files';(fs/'blobs').mkdir(parents=True)
    content='量房图：只改18平方米。'.encode();digest=hashlib.sha256(content).hexdigest()
    (fs/'blobs'/digest).write_bytes(content)
    def row(root,path,op='add',**extra):
        return {'op':op,'target':{'root':root,'path':path},**extra}
    (fs/'manifest.json').write_text(json.dumps({'schema_id':'lifeworld.agent-filesystem','base_pack':'desktop@1','entries':[
        row('documents','旧目录/旧文件.txt',origin='base'),
        row('documents','旧目录',op='remove'),
        row('home','Documents/生活/量房图.txt',origin='task',size=len(content),mime='text/plain',digest='sha256:'+digest,source='blobs/'+digest),
        row('documents','危险.txt',origin='task',mime='text/plain',source='../../private.txt'),
    ]}))
    (tmp_path/'private.txt').write_text('controller secret')
    result=load_task_explanation(tmp_path)['initial_filesystem']
    assert result['available']
    assert [r['path'] for r in result['files']]==['危险.txt','生活/量房图.txt']
    assert result['files'][1]['root']=='documents'
    assert result['files'][1]['preview']==content.decode()
    assert 'preview' not in result['files'][0]
    assert 'controller secret' not in json.dumps(result)
    assert result['removed']==[{'root':'documents','path':'旧目录'}]


def test_missing_initial_file_manifest_is_unknown_not_empty(tmp_path):
    path=tmp_path/'environment/lifeworld-engine/task.json';path.parent.mkdir(parents=True)
    path.write_text(json.dumps({'schema_id':'lifeworld.task-package','projection':'engine','task_id':'missing'}))
    result=load_task_explanation(tmp_path)['initial_filesystem']
    assert result['available'] is False
    assert 'files' not in result
