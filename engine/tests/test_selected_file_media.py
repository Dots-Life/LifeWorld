"""Real selected file pixels, bounded rendering and narrow scalar-set joins."""
import base64
import json
import shutil
from copy import deepcopy
from datetime import datetime
from hashlib import sha256
from io import BytesIO

import pytest
from PIL import Image

from lifeworld.apps.document_media import (
    MediaEvidenceUnavailable,
    validate_visual_evidence,
)
from lifeworld.apps.document_store import ScopedDocumentStore
from lifeworld.core.world import World
from lifeworld.verifier.record_contract import (
    RecordSelectionError,
    selection_order,
    validate_selector,
)
from lifeworld.verifier.record_projection import project_one, project_record_truths


def image_bytes(format='PNG'):
    output = BytesIO()
    Image.new('RGB', (64, 48), '#2364bb').save(output, format=format)
    return output.getvalue()


def setup(tmp_path):
    world = World(seed=41, epoch=datetime.fromisoformat('2026-11-02T10:00:00+08:00'))
    store = ScopedDocumentStore(tmp_path/'bytes');world.ctx.documents = store
    record = store.put(owner_id='resident', app_id='chat', display_name='weekly.png',
                       mime='image/png', content=image_bytes(), world_time=world.clock.iso())
    return world, store, record


def query(*, where=None, fields=None, reducer='records'):
    return {
        'source': {'kind': 'files', 'owner_id': 'resident', 'app_id': 'chat'},
        'where': where or {},
        'reducer': reducer,
        'field': fields if fields is not None else ['document_id', 'digest', 'visual_media'],
        'at': 'current',
    }


def test_only_explicit_selected_files_are_parsed_and_rendered(tmp_path, monkeypatch):
    world, store, record = setup(tmp_path)
    store.put(owner_id='resident', app_id='chat', display_name='unrelated.pdf', mime='application/pdf',
              content=b'not a PDF', world_time=world.clock.iso())
    import lifeworld.apps.document_store as module
    original_extract = module.extract_document_text
    parsed = [];rendered = []
    def extract(content, mime, filename):
        parsed.append(filename)
        return original_extract(content, mime, filename)
    original_visual = store.visual_evidence
    def visual(identity, **kwargs):
        rendered.append(identity)
        return original_visual(identity, **kwargs)
    monkeypatch.setattr(module, 'extract_document_text', extract)
    monkeypatch.setattr(store, 'visual_evidence', visual)
    selectors = {
        'media': query(where={'document_id': {'one_of_truth': 'ids'}}),
        'ids': query(where={'display_name': 'weekly.png'}, fields='document_id', reducer='list'),
    }
    assert selection_order(selectors) == ['ids', 'media']
    evidence = project_record_truths(world, selectors, 'resident', 'selected-media')
    row = evidence['values']['media']['value'][0]
    bundle = validate_visual_evidence(row['visual_media'], document_id=record['document_id'],
                                     document_digest=record['digest'], owner_id='resident', app_id='chat')
    assert bundle['status'] == 'ready' and len(bundle['images']) == 1
    assert parsed == ['weekly.png']  # ID metadata selection does not parse bytes.
    assert rendered == [record['document_id']]
    assert world.clock.seconds() == 0


def test_unselected_media_field_never_decodes_pixels(tmp_path, monkeypatch):
    world, store, record = setup(tmp_path)
    monkeypatch.setattr(store, 'visual_evidence', lambda *a, **k: pytest.fail('unexpected visual producer'))
    result = project_one(world, query(where={'document_id': record['document_id']},
                                     fields=['document_id', 'extraction_status']), 'resident')
    assert result['value'][0]['extraction_status'] == 'unsupported'


def test_empty_dynamic_set_is_empty_without_media_work(tmp_path, monkeypatch):
    world, store, _record = setup(tmp_path)
    monkeypatch.setattr(store, 'visual_evidence', lambda *a, **k: pytest.fail('unexpected rendering'))
    selectors = {
        'media': query(where={'document_id': {'one_of_truth': 'ids'}}),
        'ids': query(where={'display_name': 'missing'}, fields='document_id', reducer='list'),
    }
    result = project_record_truths(world, selectors, 'resident', 'empty-media')
    assert result['values']['media']['value'] == []


@pytest.mark.parametrize('value', [None, 'one-id', 5, [float('nan')], [{'nested': 'bad'}], list(range(129))])
def test_set_reference_rejects_missing_or_wrong_value_types(tmp_path, value):
    world, _store, _record = setup(tmp_path)
    with pytest.raises(RecordSelectionError, match='finite scalars'):
        project_one(world, query(where={'document_id': {'one_of_truth': 'ids'}}),
                    'resident', {'ids': {'value': value}})
    with pytest.raises(RecordSelectionError, match='dependency is unavailable'):
        project_one(world, query(where={'document_id': {'one_of_truth': 'ids'}}), 'resident', {})



@pytest.mark.parametrize('entry', [None, [], 'wrong', {}, {'other': []}])
def test_set_dependency_record_shape_is_explicitly_rejected(tmp_path, entry):
    world, _store, _record = setup(tmp_path)
    with pytest.raises(RecordSelectionError, match='dependency value is unavailable'):
        project_one(world, query(where={'document_id': {'one_of_truth': 'ids'}}),
                    'resident', {'ids': entry})


def test_set_dependency_unknown_and_cycle_are_rejected():
    with pytest.raises(RecordSelectionError, match='Unknown record selector dependency'):
        selection_order({'a': query(where={'document_id': {'one_of_truth': 'missing'}})})
    with pytest.raises(RecordSelectionError, match='dependency cycle'):
        selection_order({'a': query(where={'document_id': {'one_of_truth': 'b'}}),
                         'b': query(where={'document_id': {'one_of_truth': 'a'}})})
    for reference in ['', ' ', 3, ['ids']]:
        with pytest.raises(RecordSelectionError):
            validate_selector(query(where={'document_id': {'one_of_truth': reference}}))


@pytest.mark.parametrize('format,mime,suffix', [('PNG', 'image/png', 'png'), ('JPEG', 'image/jpeg', 'jpg')])
def test_actual_png_jpeg_pixels_have_verified_binding(tmp_path, format, mime, suffix):
    world, store, _original = setup(tmp_path)
    record = store.put(owner_id='resident', app_id='chat', display_name='report.'+suffix,
                       mime=mime, content=image_bytes(format), world_time=world.clock.iso())
    result = project_one(world, query(where={'document_id': record['document_id']}), 'resident')
    row = result['value'][0]
    bundle = validate_visual_evidence(row['visual_media'], document_id=record['document_id'],
                                     document_digest=record['digest'], owner_id='resident', app_id='chat')
    assert bundle['status'] == 'ready'
    assert bundle['images'][0]['mime'] == mime
    assert bundle['images'][0]['width'] == 64 and bundle['images'][0]['height'] == 48
    # Even a self-consistent replacement PNG/JPEG must still match the actual
    # original document digest (rendered PDF pages have separate provenance).
    replacement = BytesIO();Image.new('RGB', (64, 48), '#bb2355').save(replacement, format=format)
    replacement_bytes = replacement.getvalue()
    tampered = deepcopy(bundle)
    tampered['images'][0]['data_url'] = 'data:' + mime + ';base64,' + base64.b64encode(replacement_bytes).decode()
    tampered['images'][0]['digest'] = 'sha256:' + sha256(replacement_bytes).hexdigest()
    with pytest.raises(MediaEvidenceUnavailable, match='original_image_digest'):
        validate_visual_evidence(json.dumps(tampered), document_id=record['document_id'],
                                 document_digest=record['digest'], owner_id='resident', app_id='chat')
    tampered = deepcopy(bundle);tampered['images'][0]['data_url'] = 'https://untrusted.invalid/report.png'
    with pytest.raises(MediaEvidenceUnavailable, match='external_url'):
        validate_visual_evidence(json.dumps(tampered), document_id=record['document_id'],
                                 document_digest=record['digest'], owner_id='resident', app_id='chat')


def test_scanned_pdf_is_really_rendered_with_all_pages_and_version(tmp_path):
    if shutil.which('pdftoppm') is None:
        pytest.skip('host lacks the declared PDF renderer; image/runtime gate must remain pending')
    world, store, _original = setup(tmp_path)
    output = BytesIO();Image.new('RGB', (120, 80), '#3a8c55').save(output, format='PDF')
    record = store.put(owner_id='resident', app_id='chat', display_name='scan.pdf',
                       mime='application/pdf', content=output.getvalue(), world_time=world.clock.iso())
    row = project_one(world, query(where={'document_id': record['document_id']},
                                  fields=['document_id', 'digest', 'content_text', 'visual_media']), 'resident')['value'][0]
    assert not row['content_text'].strip()
    bundle = json.loads(row['visual_media'])
    assert bundle['status'] == 'ready' and len(bundle['images']) == 1
    assert 'pdftoppm version' in bundle['renderer']
    assert bundle['document_digest'] == record['digest']
    assert bundle['images'][0]['digest'] != record['digest']


def test_absent_pdf_renderer_is_unavailable_not_missing_submission(tmp_path, monkeypatch):
    world, store, _original = setup(tmp_path)
    output = BytesIO();Image.new('RGB', (120, 80), '#3a8c55').save(output, format='PDF')
    record = store.put(owner_id='resident', app_id='chat', display_name='scan.pdf',
                       mime='application/pdf', content=output.getvalue(), world_time=world.clock.iso())
    import lifeworld.apps.document_media as module
    monkeypatch.setattr(module.shutil, 'which', lambda _: None)
    row = project_one(world, query(where={'document_id': record['document_id']}), 'resident')['value'][0]
    bundle = json.loads(row['visual_media'])
    assert bundle['status'] == 'unavailable' and bundle['detail'] == 'pdf_renderer_unavailable'
    with pytest.raises(MediaEvidenceUnavailable):
        validate_visual_evidence(row['visual_media'], document_id=record['document_id'],
                                 document_digest=record['digest'], owner_id='resident', app_id='chat')


def test_visual_limit_is_explicit_and_not_silent_truncation(tmp_path, monkeypatch):
    world, _store, record = setup(tmp_path)
    import lifeworld.apps.document_media as module
    monkeypatch.setattr(module, 'MAX_IMAGE_PIXELS', 20)
    bundle = json.loads(project_one(world, query(where={'document_id': record['document_id']}), 'resident')['value'][0]['visual_media'])
    assert bundle['status'] == 'unavailable' and bundle['images'] == []
    assert bundle['detail'] == 'image_pixel_limit'


@pytest.mark.parametrize('fields,reducer', [('visual_media', 'list'), (['visual_media'], 'records'), (['document_id', 'digest', 'visual_media'], 'list')])
def test_visual_selection_requires_bound_record_shape(tmp_path, fields, reducer):
    world, _store, record = setup(tmp_path)
    with pytest.raises(RecordSelectionError):
        project_one(world, query(where={'document_id': record['document_id']}, fields=fields, reducer=reducer), 'resident')


@pytest.mark.parametrize('operator', ['one_of_truth','not_one_of_truth'])
def test_dynamic_set_and_complement_reject_invalid_dependencies(tmp_path, operator):
    world, _store, _record = setup(tmp_path)
    declaration=query(where={'document_id':{operator:'ids'}}, fields='document_id',reducer='list')
    for dependency in (None, [], 'bad', {}, {'value':None}, {'value':[float('nan')]}, {'value':list(range(129))}):
        with pytest.raises(RecordSelectionError):
            project_one(world,declaration,'resident',{'ids':dependency})
    with pytest.raises(RecordSelectionError):
        selection_order({'a':query(where={'document_id':{operator:'missing'}})})
    with pytest.raises(RecordSelectionError):
        selection_order({'a':query(where={'document_id':{operator:'b'}}),'b':query(where={'document_id':{operator:'a'}})})


def test_complement_of_handoff_metadata_selects_only_new_document_bytes(tmp_path, monkeypatch):
    from lifeworld.verifier.record_projection import capture_handoff
    world,store,original=setup(tmp_path)
    initial=query(fields='document_id',reducer='list');initial['at']='handoff'
    queries={'new_ids':query(where={'document_id':{'not_one_of_truth':'initial_ids'}},fields='document_id',reducer='list'),
             'media':query(where={'document_id':{'one_of_truth':'new_ids'}}),'initial_ids':initial}
    # Metadata collection must not parse/render the unrelated private original.
    monkeypatch.setattr(store,'evidence_records',lambda **kw:pytest.fail('metadata parsed bytes'))
    capture_handoff(world,{'initial_ids':initial},'resident')
    monkeypatch.undo()
    added=store.put(owner_id='resident',app_id='chat',display_name='new.png',mime='image/png',content=image_bytes(),world_time=world.clock.iso())
    rendered=[];original_visual=store.visual_evidence
    monkeypatch.setattr(store,'visual_evidence',lambda identity,**kw:(rendered.append(identity),original_visual(identity,**kw))[1])
    result=project_record_truths(world,queries,'resident','new-files')['values']
    assert result['initial_ids']['value']==[original['document_id']]
    assert result['new_ids']['value']==[added['document_id']]
    assert rendered==[added['document_id']]
    empty=project_one(world,query(where={'document_id':{'not_one_of_truth':'ids'}},fields='document_id',reducer='list'),'resident',{'ids':{'value':[]}})
    assert set(empty['value'])=={original['document_id'],added['document_id']}
