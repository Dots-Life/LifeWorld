/* Account security SDK: sign-in, human verification and request signing. */
(function () {
  'use strict';
  // Only fixed SDK copy enters ui(); user and application data stays untouched.
  var chinese = /^zh(?:-|_|$)/i.test(document.documentElement.lang);
  var zhText = /*__ZH_TEXT_START__*/{
    "Verification passed. Enter the text-message code sent to your registered phone number.": "验证成功。为保障账户安全，请输入发送至您预留手机号的短信验证码。",
    "Drag right to align the puzzle piece": "向右拖动滑块，使拼图与缺口对齐",
    "Drag the slider to complete verification": "拖动滑块完成验证",
    "Code sent. Please check your text messages.": "验证码已发送，请注意查收短信。",
    "Network error. Please try again shortly.": "网络异常，请稍后重试",
    "Please complete the security check": "请完成安全验证",
    "Verification failed. Please try again": "验证失败，请重试",
    "Security verification image": "安全验证图片",
    "6-digit text-message code": "6位短信验证码",
    "Text-message verification code": "短信验证码",
    "Send code": "获取验证码",
    " seconds until resend": "秒后重新获取",
    "Resend code": "重新获取",
    "Incorrect verification code": "验证码错误",
    "Could not send the code": "发送失败",
    "New message": "新信息",
    "Sign in": "登录"
  }/*__ZH_TEXT_END__*/;
  var uiKeys = Object.keys(zhText).sort(function (a, b) { return b.length - a.length; });
  function ui(value) {
    if (!chinese) return value;
    uiKeys.forEach(function (key) { value = value.split(key).join(zhText[key]); });
    return value;
  }

  if (window.__passport) return;
  window.__passport = true;
  if (!window.isSecureContext) {
    location.replace('https://' + location.host + location.pathname + location.search + location.hash);
    return;
  }
  var K = [0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
    0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
    0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
    0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
    0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
    0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
    0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
    0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2];
  function sha256(input) {
    var size = Math.ceil((input.length + 9) / 64) * 64, bytes = new Uint8Array(size);
    bytes.set(input); bytes[input.length] = 128;
    var view = new DataView(bytes.buffer);
    view.setUint32(size - 8, Math.floor(input.length / 0x20000000), false);
    view.setUint32(size - 4, (input.length * 8) >>> 0, false);
    var h = [0x6a09e667,0xbb67ae85,0x3c6ef372,0xa54ff53a,0x510e527f,0x9b05688c,0x1f83d9ab,0x5be0cd19];
    var w = new Uint32Array(64), r = function (x, n) { return (x >>> n) | (x << (32 - n)); };
    for (var o = 0; o < size; o += 64) {
      for (var i = 0; i < 16; i++) w[i] = view.getUint32(o + i * 4, false);
      for (i = 16; i < 64; i++) {
        var x = w[i - 15], y = w[i - 2];
        w[i] = (w[i - 16] + (r(x, 7) ^ r(x, 18) ^ (x >>> 3)) + w[i - 7] + (r(y, 17) ^ r(y, 19) ^ (y >>> 10))) >>> 0;
      }
      var a = h[0], b = h[1], c = h[2], d = h[3], e = h[4], f = h[5], g = h[6], k = h[7];
      for (i = 0; i < 64; i++) {
        var t1 = (k + (r(e, 6) ^ r(e, 11) ^ r(e, 25)) + ((e & f) ^ (~e & g)) + K[i] + w[i]) >>> 0;
        var t2 = ((r(a, 2) ^ r(a, 13) ^ r(a, 22)) + ((a & b) ^ (a & c) ^ (b & c))) >>> 0;
        k = g; g = f; f = e; e = (d + t1) >>> 0; d = c; c = b; b = a; a = (t1 + t2) >>> 0;
      }
      h = [h[0] + a, h[1] + b, h[2] + c, h[3] + d, h[4] + e, h[5] + f, h[6] + g, h[7] + k].map(function (v) { return v >>> 0; });
    }
    var out = new Uint8Array(32);
    for (i = 0; i < 8; i++) new DataView(out.buffer).setUint32(i * 4, h[i], false);
    return out;
  }
  var enc = new TextEncoder();
  function hex(bytes) { return Array.from(bytes, function (v) { return v.toString(16).padStart(2, '0'); }).join(''); }
  function concat(a, b) { var out = new Uint8Array(a.length + b.length); out.set(a); out.set(b, a.length); return out; }
  function hmac(key, message) {
    var k = enc.encode(key);
    if (k.length > 64) k = sha256(k);
    var block = new Uint8Array(64); block.set(k);
    var inner = block.map(function (v) { return v ^ 0x36; }), outer = block.map(function (v) { return v ^ 0x5c; });
    return hex(sha256(concat(outer, sha256(concat(inner, enc.encode(message))))));
  }
  function nonce() {
    return hex(crypto.getRandomValues(new Uint8Array(16)));
  }
  function meta(name) {
    var node = document.querySelector('meta[name="' + name + '"]');
    return node ? node.getAttribute('content') : '';
  }
  var nativeFetch = window.fetch.bind(window);
  var pageToken = null;
  var signedPage = Boolean(meta('request-token'));

  function token(refresh) {
    if (!refresh && pageToken === null) pageToken = meta('request-token');
    if (!refresh && pageToken) return Promise.resolve(pageToken);
    return nativeFetch('/passport/token', { credentials: 'same-origin', cache: 'no-store' })
      .then(function (response) { return response.ok ? response.json() : {}; })
      .then(function (value) { pageToken = value.token || ''; return pageToken; });
  }
  function bodyBytes(body) {
    if (body === undefined || body === null) return Promise.resolve(new Uint8Array(0));
    if (typeof body === 'string') return Promise.resolve(enc.encode(body));
    if (body instanceof ArrayBuffer) return Promise.resolve(new Uint8Array(body));
    if (ArrayBuffer.isView(body)) return Promise.resolve(new Uint8Array(body.buffer, body.byteOffset, body.byteLength));
    if (body instanceof Blob) return body.arrayBuffer().then(function (v) { return new Uint8Array(v); });
    if (body instanceof URLSearchParams) return Promise.resolve(enc.encode(body.toString()));
    return Promise.resolve(null);
  }
  function signedFetch(url, init, refresh) {
    // Basic sites need the browser session, but do not expose signing keys.
    if (!signedPage) {
      return nativeFetch(url.href, Object.assign({}, init, { credentials: 'same-origin' }));
    }
    return Promise.all([token(refresh), bodyBytes(init.body)]).then(function (parts) {
      var key = parts[0], bytes = parts[1], headers = new Headers(init.headers || {});
      if (key && bytes) {
        var dot = key.indexOf('.'), stamp = String(Date.now()), n = nonce();
        var method = (init.method || 'GET').toUpperCase();
        var message = [method, url.pathname + url.search, stamp, n, hex(sha256(bytes))].join('\n');
        headers.set('X-K', key.slice(0, dot)); headers.set('X-T', stamp);
        headers.set('X-N', n); headers.set('X-S', hmac(key.slice(dot + 1), message));
      }
      return nativeFetch(url.href, Object.assign({}, init, { headers: headers, credentials: 'same-origin' }));
    });
  }
  function code(response) {
    return response.clone().json().then(function (v) { return v && v.code; }, function () { return null; });
  }
  function toLogin() {
    location.assign('/passport/login?redirect=' + encodeURIComponent(location.pathname + location.search + location.hash));
  }
  function apiFetch(url, init) {
    return signedFetch(url, init, false).then(function (response) {
      if (response.status === 401 || response.status === 403) {
        return code(response).then(function (c) { if (c === -101 || c === -403) toLogin(); return response; });
      }
      if (response.status === 412) return signedFetch(url, init, true);
      if (response.status === 429) {
        return code(response).then(function (c) {
          if (c !== -352) return response;
          return riskVerification().then(function () { return signedFetch(url, init, false); });
        });
      }
      return response;
    });
  }
  window.fetch = function (input, init) {
    try {
      var request = input instanceof Request ? input : null;
      var url = new URL(request ? request.url : String(input), location.href);
      if (url.origin === location.origin && url.pathname.indexOf('/app-api/') === 0) {
        if (request && !init) {
          return request.arrayBuffer().then(function (body) {
            return apiFetch(url, { method: request.method, headers: request.headers, body: request.method === 'GET' || request.method === 'HEAD' ? undefined : body, signal: request.signal });
          });
        }
        return apiFetch(url, Object.assign({}, init || {}));
      }
    } catch (error) { /* fall through to the ordinary request */ }
    return nativeFetch(input, init);
  };

  /* ---- slider puzzle ---- */
  var WIDTH = 260, PIECE = 44, TOP = 53;
  var STYLE = '.pp-box{user-select:none;width:' + (WIDTH + PIECE) + 'px}' +
    '.pp-img{position:relative;width:' + (WIDTH + PIECE) + 'px;height:150px;border-radius:6px;overflow:hidden;background:#e5e7eb}' +
    '.pp-img img{display:block;width:100%;height:100%}' +
    '.pp-piece{position:absolute;top:' + TOP + 'px;left:0;width:' + PIECE + 'px;height:' + PIECE + 'px;box-sizing:border-box;border:2px solid #fff;background:rgba(255,255,255,.55);box-shadow:0 0 6px rgba(0,0,0,.45)}' +
    '.pp-track{position:relative;margin-top:12px;height:40px;border-radius:20px;background:#eef1f5;border:1px solid #dde1e6;color:#8a9099;font-size:14px;line-height:40px;text-align:center}' +
    '.pp-fill{position:absolute;left:0;top:0;bottom:0;border-radius:20px;background:#d6e8ff}' +
    '.pp-knob{position:absolute;top:-1px;left:0;width:' + PIECE + 'px;height:40px;border-radius:20px;background:#fff;border:1px solid #c9ced6;box-shadow:0 1px 4px rgba(0,0,0,.18);cursor:grab;touch-action:none;font-size:18px;color:#5b6270;line-height:40px}' +
    '.pp-msg{min-height:22px;margin-top:8px;font-size:13px;color:#d54941}' +
    '.pp-btn{display:block;width:100%;margin-top:14px;height:40px;border:0;border-radius:6px;background:#1f6feb;color:#fff;font-size:15px;cursor:pointer}' +
    '.pp-btn[disabled]{background:#a9c3ef;cursor:default}' +
    '.pp-input{box-sizing:border-box;width:100%;height:40px;margin-top:12px;padding:0 12px;border:1px solid #d0d4da;border-radius:6px;font-size:16px;letter-spacing:2px}' +
    '.pp-mask{position:fixed;inset:0;background:rgba(0,0,0,.45);display:flex;align-items:center;justify-content:center;z-index:2147483646}' +
    '.pp-dialog{background:#fff;border-radius:10px;padding:22px 24px;box-shadow:0 8px 30px rgba(0,0,0,.25)}' +
    '.pp-dialog h2{margin:0 0 12px;font-size:17px}' +
    '.pp-toast{position:fixed;right:18px;bottom:18px;z-index:2147483647;border-radius:14px;box-shadow:0 6px 24px rgba(0,0,0,.25);overflow:hidden;animation:pp-in .25s ease-out}' +
    '.pp-toast img{display:block;width:360px;height:112px}' +
    '@keyframes pp-in{from{transform:translateY(30px);opacity:0}to{transform:none;opacity:1}}';
  function style() {
    if (document.getElementById('pp-style')) return;
    var node = document.createElement('style'); node.id = 'pp-style'; node.textContent = STYLE;
    (document.head || document.documentElement).appendChild(node);
  }
  function slider(host, challenge, done) {
    style();
    var dot = challenge.indexOf('.'), id = challenge.slice(0, dot), secret = challenge.slice(dot + 1);
    host.innerHTML = ui('<div class="pp-box"><div class="pp-img"><img alt="Security verification image" draggable="false"><div class="pp-piece"></div></div>') +
      ui('<div class="pp-track"><div class="pp-fill"></div><span>Drag right to align the puzzle piece</span><div class="pp-knob" role="slider" aria-label="Drag the slider to complete verification">&#10140;</div></div><div class="pp-msg" aria-live="polite"></div></div>');
    host.querySelector('img').src = '/passport/captcha?id=' + encodeURIComponent(id);
    var knob = host.querySelector('.pp-knob'), piece = host.querySelector('.pp-piece'), fill = host.querySelector('.pp-fill');
    var msg = host.querySelector('.pp-msg'), start = null, started = 0, track = [], busy = false;
    function place(x) { knob.style.left = x + 'px'; piece.style.left = x + 'px'; fill.style.width = (x + PIECE / 2) + 'px'; }
    function position(event) { return Math.max(0, Math.min(WIDTH, Math.round(event.clientX - start))); }
    knob.addEventListener('pointerdown', function (event) {
      if (busy) return;
      event.preventDefault(); knob.setPointerCapture(event.pointerId);
      start = event.clientX; started = performance.now(); track = [[0, 0]]; msg.textContent = '';
    });
    knob.addEventListener('pointermove', function (event) {
      if (start === null) return;
      var x = position(event); place(x);
      track.push([x, Math.round(performance.now() - started)]);
      if (track.length > 500) track.splice(1, 1);
    });
    function release(event) {
      if (start === null) return;
      var x = position(event); start = null;
      track.push([x, Math.round(performance.now() - started)]);
      if (track.length < 3) track.splice(1, 0, [x, track[track.length - 1][1]]);
      busy = true;
      var t = JSON.stringify(track);
      done({ id: id, t: t, p: hmac(secret, id + '|' + t) }, function (message) {
        busy = false; msg.textContent = message || ''; place(0);
      });
    }
    knob.addEventListener('pointerup', release);
    knob.addEventListener('pointercancel', release);
  }
  function post(path, body) {
    return nativeFetch(path, { method: 'POST', credentials: 'same-origin', cache: 'no-store', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
      .then(function (response) { return response.json().then(function (value) { value.ok = response.ok; return value; }, function () { return { ok: false, error: ui('Network error. Please try again shortly.') }; }); });
  }
  var pendingRisk = null;
  function riskVerification() {
    if (pendingRisk) return pendingRisk;
    pendingRisk = new Promise(function (resolve) {
      style();
      var mask = document.createElement('div'); mask.className = 'pp-mask';
      mask.innerHTML = ui('<div class="pp-dialog" role="dialog" aria-modal="true"><h2>Please complete the security check</h2><div class="pp-host"></div></div>');
      document.body.appendChild(mask);
      function fresh() {
        nativeFetch('/passport/verify', { credentials: 'same-origin', cache: 'no-store' }).then(function (r) { return r.json(); }).then(function (value) {
          if (!value.challenge) { toLogin(); return; }
          slider(mask.querySelector('.pp-host'), value.challenge, function (answer, retry) {
            post('/passport/verify', answer).then(function (result) {
              if (result.ok) { mask.remove(); pendingRisk = null; resolve(); }
              else { retry(result.error || ui('Verification failed. Please try again')); setTimeout(fresh, 600); }
            });
          });
        });
      }
      fresh();
    });
    return pendingRisk;
  }
  function loginWidget(host) {
    var redirect = host.getAttribute('data-redirect') || '/', sms = host.getAttribute('data-mode') === 'sms';
    slider(host, meta('login-challenge'), function (answer, retry) {
      answer.redirect = redirect;
      post('/passport/login', answer).then(function (result) {
        if (!result.ok) { retry(result.error || ui('Verification failed. Please try again')); setTimeout(function () { location.reload(); }, 700); return; }
        if (result.redirect) { location.replace(result.redirect); return; }
        if (sms && result.ticket) smsStep(host, result.ticket);
      });
    });
  }
  function smsStep(host, ticket) {
    style();
    host.innerHTML = ui('<div class="pp-box"><p style="margin:0;color:#646a73">Verification passed. Enter the text-message code sent to your registered phone number.</p>') +
      ui('<button class="pp-btn pp-send" type="button">Send code</button><input class="pp-input" inputmode="numeric" maxlength="6" autocomplete="one-time-code" placeholder="6-digit text-message code" aria-label="Text-message verification code">') +
      ui('<button class="pp-btn pp-go" type="button">Sign in</button><div class="pp-msg" aria-live="polite"></div></div>');
    var send = host.querySelector('.pp-send'), input = host.querySelector('.pp-input'), go = host.querySelector('.pp-go'), msg = host.querySelector('.pp-msg');
    send.addEventListener('click', function () {
      send.disabled = true;
      post('/passport/sms/send', { ticket: ticket }).then(function (result) {
        if (!result.ok) { msg.textContent = result.error || ui('Could not send the code'); send.disabled = false; return; }
        msg.style.color = '#2b7a3d'; msg.textContent = ui('Code sent. Please check your text messages.');
        var toast = document.createElement('div'); toast.className = 'pp-toast';
        toast.innerHTML = ui('<img alt="New message">'); toast.querySelector('img').src = result.notice + '&_=' + Date.now();
        document.body.appendChild(toast);
        setTimeout(function () { toast.remove(); }, 60000);
        var left = 60;
        var timer = setInterval(function () { left -= 1; send.textContent = left + ui(' seconds until resend'); if (left <= 0) { clearInterval(timer); send.disabled = false; send.textContent = ui('Resend code'); } }, 1000);
      });
    });
    function submit() {
      go.disabled = true;
      post('/passport/sms/verify', { ticket: ticket, code: input.value }).then(function (result) {
        go.disabled = false;
        if (result.ok && result.redirect) location.replace(result.redirect);
        else { msg.style.color = ''; msg.textContent = result.error || ui('Incorrect verification code'); }
      });
    }
    go.addEventListener('click', submit);
    input.addEventListener('keydown', function (event) { if (event.key === 'Enter') submit(); });
  }
  function boot() {
    var login = document.getElementById('passport-login');
    if (login) loginWidget(login);
    var verify = document.getElementById('passport-verify');
    if (verify) {
      slider(verify, meta('verify-challenge'), function (answer, retry) {
        post('/passport/verify', answer).then(function (result) {
          if (result.ok) location.reload();
          else { retry(result.error || ui('Verification failed. Please try again')); setTimeout(function () { location.reload(); }, 700); }
        });
      });
    }
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
})();
