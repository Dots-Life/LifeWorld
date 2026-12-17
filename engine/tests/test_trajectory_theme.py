"""Themes change presentation only, including when browser storage is blocked."""

import json
import shutil
import subprocess

import pytest

from tests.test_visualize_lifeworld_runs import VISUALIZER


def run_js(code):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required to exercise browser theme behavior")
    result = subprocess.run([node, "-e", code], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("stored,expected", [(None, "light"), ("", "light"), ("light", "light"), ("dark", "dark"), ("obsolete", "light")])
def test_standalone_theme_migrates_old_preferences_and_syncs_other_tabs(stored, expected):
    run_js(r"""
const assert=require('node:assert/strict');
const attrs={},events={},listeners={};
const button={setAttribute:(key,value)=>attrs[key]=value};
const root={style:{},setAttribute:(key,value)=>attrs[key]=value,getAttribute:key=>attrs[key]};
global.document={documentElement:root,querySelectorAll:()=>[button],addEventListener:(name,cb)=>events[name]=cb};
global.window={addEventListener:(name,cb)=>listeners[name]=cb};
let stored=INITIAL;
global.localStorage={getItem:()=>stored,setItem:(key,value)=>{assert.equal(key,'lw-theme');stored=value}};
""".replace("INITIAL", json.dumps(stored)) + VISUALIZER._THEME_JS + r"""
assert.equal(attrs['data-theme'],EXPECTED);
assert.equal(root.style.colorScheme,EXPECTED);
toggleTheme();
assert.equal(attrs['data-theme'],EXPECTED==='dark'?'light':'dark');
assert.equal(stored,attrs['data-theme']);
listeners.storage({key:'lw-theme',newValue:'dark'});
assert.equal(attrs['data-theme'],'dark');
assert.equal(attrs['aria-pressed'],'true');
assert.equal(button.textContent,'浅色');
listeners.storage({key:'lw-theme',newValue:''});
assert.equal(attrs['data-theme'],'light');
listeners.storage({key:null,newValue:null});
assert.equal(attrs['data-theme'],'light');
events.DOMContentLoaded();
assert.equal(button.textContent,'深色');
""".replace("EXPECTED", json.dumps(expected)))


def test_blocked_storage_does_not_break_theme_or_live_controls():
    run_js(r"""
const assert=require('node:assert/strict');
const attrs={};
global.document={documentElement:{style:{},setAttribute:(k,v)=>attrs[k]=v,getAttribute:k=>attrs[k]},querySelectorAll:()=>[],addEventListener:()=>{}};
global.window={addEventListener:()=>{}};
Object.defineProperty(global,'localStorage',{get(){throw new Error('SecurityError')}});
""" + VISUALIZER._THEME_JS + VISUALIZER._LIVE_JS + r"""
assert.equal(attrs['data-theme'],'light');
toggleTheme();assert.equal(attrs['data-theme'],'dark');
toggleTheme();assert.equal(attrs['data-theme'],'light');
assert.equal(autoOn(),true);
setAuto(false);assert.equal(autoOn(),false);
setAuto(true);assert.equal(autoOn(),true);
""")


@pytest.mark.parametrize("page", ["index", "detail"])
def test_platform_omits_standalone_controls_but_standalone_initializes_before_styles(page):
    def generate(config):
        if page == "index":
            return VISUALIZER.generate_browser({}, "runs", config)
        return VISUALIZER.generate_detail({"name": "theme", "rel": "theme", "episodes": []}, config)
    standalone = generate({})
    assert standalone.count('data-lifeviz-theme onclick=') == 1
    assert standalone.index('function applyTheme') < standalone.index('<style>')
    integrated = generate({"platform_theme": True})
    assert 'data-lifeviz-theme' not in integrated
    assert 'function toggleTheme' not in integrated
    assert '__THEME_' not in standalone + integrated
    # Both ordinary observations and live terminal panels share these variables.
    assert '--term-bg:#f4f7fb;--term-fg:#293c55' in integrated
    assert '--term-bg:#0b0e16;--term-fg:#c8d0dc' in integrated
    if page == "detail":
        assert '.term{background:var(--term-bg);color:var(--term-fg)' in integrated
        assert '.recording-live-terminal pre{' in integrated
