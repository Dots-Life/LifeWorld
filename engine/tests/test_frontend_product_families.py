"""Renamed products keep their intended, structurally distinct GUI family."""

import importlib.util
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_generated_client_title_preserves_package_owned_script_and_style(tmp_path):
    path = ROOT / "tools/frontend/client_identity.py"
    spec = importlib.util.spec_from_file_location("client_identity", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    apply = module.apply

    client = tmp_path / "client"
    client.mkdir()
    (client / "index.html").write_text(
        "<html><head><title>生活服务</title></head></html>"
    )
    (client / "assets").mkdir()
    (client / "assets/app.js").write_text("console.log('same');")
    (client / "assets/app.css").write_text("body{margin:0}")
    (client / "assets/worker.mjs").write_text("self.postMessage('ready');\n")
    apply(client, app_id="office", display_name="澄川办公")
    assert "<title>澄川办公</title>" in (client / "index.html").read_text()
    bundle = (client / "assets/app.js").read_text()
    assert bundle == "console.log('same');"
    assert (client / "assets/worker.mjs").read_text() == "self.postMessage('ready');\n"
    css = (client / "assets/app.css").read_text()
    assert css == "body{margin:0}"


def test_new_product_ids_do_not_fall_back_to_generic_service_layout():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is unavailable")
    script = """
import assert from 'node:assert/strict';
import {products, canonicalApp} from './tools/frontend/synthetic/src/products.js';
assert.equal(products.shenlian.family, 'messenger');
assert.equal(products.daymark.family, 'calendar');
assert.equal(products.chengchuan.family, 'work');
assert.equal(products.shenheng.family, 'bank');
assert.equal(products.yuanjing.family, 'visa');
assert.equal(products.parcel.family, 'commerce');
assert.equal(canonicalApp('chengchuan'), 'qinghe');
"""
    subprocess.run(
        [node, "--input-type=module", "-e", script],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )


def test_core_products_have_distinct_shell_structures_not_only_colours():
    css = (ROOT / "tools/frontend/synthetic/src/style.css").read_text()
    for selector in (
        ".family-bank .product-layout{display:block}",
        ".family-work .product-header{background:#17353d",
        ".family-messenger .product-nav{width:112px",
        ".family-visa .product-main{max-width:1120px",
    ):
        assert selector in css


def test_renamed_visa_client_creates_and_recovers_applications():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is unavailable")
    script = """
import assert from 'node:assert/strict';
import {session} from './tools/frontend/synthetic/src/api.js';
import {payload} from './tools/frontend/synthetic/src/forms.js';
import {availableActions} from './tools/frontend/synthetic/src/products.js';
session.config = {app_id:'yuanjing'};
const op = {name:'save', input_schema:{properties:{application_id:{type:'string'},expected_revision:{type:'integer'}}}};
assert.deepEqual(payload(op, {application_id:''}), {application_id:'',expected_revision:0});
assert.deepEqual(payload(op, {application_id:'existing'}, {revision:3}), {application_id:'existing',expected_revision:3});
assert.throws(() => payload(op, {application_id:'existing'}), /请先打开/);
assert(availableActions({application_id:'archived',status:'archived'}, 'yuanjing').includes('reopen'));
assert(availableActions({application_id:'draft',status:'draft'}, 'yuanjing').includes('request_declaration'));
assert.deepEqual(availableActions({application_id:'busy',status:'generating'}, 'yuanjing'), []);
"""
    subprocess.run(
        [node, "--input-type=module", "-e", script],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )


def test_page_clock_tracks_native_date_and_the_public_timezone_without_queries():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is unavailable")
    script = """
import assert from 'node:assert/strict';
import {pageClock} from './tools/frontend/synthetic/src/page_clock.js';
const instant=Date.parse('2026-10-08T15:59:59Z');
assert.deepEqual(pageClock('2026-10-01T09:00:00+08:00',instant),{iso:'2026-10-08T23:59:59+08:00',nextDayMs:1000});
assert.deepEqual(pageClock('2026-10-01T09:00:00+08:00',instant+1000),{iso:'2026-10-09T00:00:00+08:00',nextDayMs:86400000});
assert.equal(pageClock('2026-10-01T09:00:00-05:00',instant).iso,'2026-10-08T10:59:59-05:00');
assert.equal(pageClock('2026-10-01T09:00:00Z',instant).iso,'2026-10-08T15:59:59Z');
"""
    subprocess.run(
        [node, "--input-type=module", "-e", script],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )


def test_page_subscriptions_deduplicate_paginated_queries_in_stable_order():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is unavailable")
    script = """
import assert from 'node:assert/strict';
import {session,beginPageRead,pageViews,read} from './tools/frontend/synthetic/src/api.js';
session.config={app_id:'example',operations:['home','contacts'].map(name=>({name,kind:'query',input_schema:{properties:{offset:{type:'integer'}},required:['offset']}}))};
globalThis.fetch=async(_url,options)=>{const args=JSON.parse(options.body).inputs;return {ok:true,status:200,json:async()=>({records:[{id:args.offset}],now:'2026-10-08T09:00:00Z',next_offset:args.offset<2?args.offset+1:-1})};};
beginPageRead();await read('home');await read('contacts');const first=pageViews();
assert.equal(first.length,6);assert(first.every(v=>!v.fields.includes('now')));
beginPageRead();await read('contacts');await read('home');await read('home');
assert.deepEqual(pageViews(),first);
"""
    subprocess.run(
        [node, "--input-type=module", "-e", script],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )
