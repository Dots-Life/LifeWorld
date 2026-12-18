/* LifeWorld Animated Logo v2 — Shared 60fps Retina Canvas Engine
   - Supports two optical scales from the exact same minimalist design language:
     1) variant: "full" (hero / closing / standalone showcase, 380x250)
     2) variant: "icon" (top navbar & bottom footer brand-mark, 34x34)
   - Mathematically seamless 6.0s periodic loop matching lifeworld-logo-animated-v2.gif.
   - Zero segment-seam strokes, true tapered comet ribbon, Fresnel glass sheen,
     and graceful 2-tone choreographed 3D arcs. */
(function () {
  "use strict";

  const reduced = window.matchMedia
    ? window.matchMedia("(prefers-reduced-motion: reduce)")
    : { matches: false };

  const TILT_Z = (27 * Math.PI) / 180;
  const TILT_X = (15 * Math.PI) / 180;
  const COS_Z = Math.cos(TILT_Z),
    SIN_Z = Math.sin(TILT_Z);
  const COS_X = Math.cos(TILT_X),
    SIN_X = Math.sin(TILT_X);

  const ORBIT_ROT = (-23 * Math.PI) / 180;
  const COS_O = Math.cos(ORBIT_ROT),
    SIN_O = Math.sin(ORBIT_ROT);

  const PERIOD_MS = 6000;

  function easeInOutCubic(t) {
    t = Math.max(0, Math.min(1, t));
    return t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2;
  }
  function easeOutCubic(t) {
    t = Math.max(0, Math.min(1, t));
    return 1 - Math.pow(1 - t, 3);
  }

  function unitVec(lat, lon) {
    const c = Math.cos(lat);
    return [c * Math.sin(lon), -Math.sin(lat), c * Math.cos(lon)];
  }

  function splitFrontBack(pts3d) {
    const front = [],
      back = [];
    let cur = [];
    let curFront = null;
    for (let i = 0; i < pts3d.length; i++) {
      const p = pts3d[i];
      const isF = p.z >= 0;
      if (curFront === null) {
        curFront = isF;
        cur = [p];
      } else if (isF === curFront) {
        cur.push(p);
      } else {
        const prev = pts3d[i - 1];
        const denom = p.z - prev.z;
        const t = Math.abs(denom) > 1e-6 ? -prev.z / denom : 0.5;
        const mid = {
          x: prev.x + (p.x - prev.x) * t,
          y: prev.y + (p.y - prev.y) * t,
          z: 0,
        };
        cur.push(mid);
        (curFront ? front : back).push(cur);
        curFront = isF;
        cur = [mid, p];
      }
    }
    if (cur.length >= 2) (curFront ? front : back).push(cur);
    return { front, back };
  }

  function tracePolyline(ctx, pts) {
    if (pts.length < 2) return;
    ctx.beginPath();
    ctx.moveTo(pts[0].x, pts[0].y);
    for (let i = 1; i < pts.length; i++) ctx.lineTo(pts[i].x, pts[i].y);
  }

  function drawTaperedRibbon(ctx, pts, maxHalfW, fillStyle) {
    const n = pts.length;
    if (n < 2) return;
    const left = new Array(n);
    const right = new Array(n);
    for (let i = 0; i < n; i++) {
      const frac = i / (n - 1);
      const hw = maxHalfW * Math.pow(frac, 1.35);
      const pPrev = pts[Math.max(0, i - 1)];
      const pNext = pts[Math.min(n - 1, i + 1)];
      const tx = pNext.x - pPrev.x;
      const ty = pNext.y - pPrev.y;
      const len = Math.hypot(tx, ty) || 1;
      const nx = -ty / len;
      const ny = tx / len;
      left[i] = { x: pts[i].x + nx * hw, y: pts[i].y + ny * hw };
      right[i] = { x: pts[i].x - nx * hw, y: pts[i].y - ny * hw };
    }
    ctx.beginPath();
    ctx.moveTo(left[0].x, left[0].y);
    for (let i = 1; i < n; i++) ctx.lineTo(left[i].x, left[i].y);
    for (let i = n - 1; i >= 0; i--) ctx.lineTo(right[i].x, right[i].y);
    ctx.closePath();
    ctx.fillStyle = fillStyle;
    ctx.fill();
  }

  const FULL_ARCS = [
    {
      phase: 0.0,
      from: [26, -48],
      to: [-14, 32],
      lift: 0.28,
      rgb: [28, 132, 103],
      glow: [79, 212, 172],
    },
    {
      phase: 0.3333,
      from: [-22, -34],
      to: [24, 34],
      lift: 0.27,
      rgb: [41, 116, 168],
      glow: [100, 184, 242],
    },
    {
      phase: 0.6667,
      from: [8, 42],
      to: [32, -22],
      lift: 0.26,
      rgb: [28, 132, 103],
      glow: [79, 212, 172],
    },
  ];

  const ICON_ARCS = [
    {
      phase: 0.05,
      from: [26, -46],
      to: [-14, 32],
      lift: 0.26,
      rgb: [28, 132, 103],
      glow: [79, 212, 172],
    },
    {
      phase: 0.55,
      from: [-20, -30],
      to: [24, 34],
      lift: 0.25,
      rgb: [41, 116, 168],
      glow: [100, 184, 242],
    },
  ];

  const HUB_NODES = [];
  for (let lon = 0; lon < 360; lon += 60) {
    HUB_NODES.push([(26 * Math.PI) / 180, (lon * Math.PI) / 180]);
    HUB_NODES.push([(-22 * Math.PI) / 180, ((lon + 30) * Math.PI) / 180]);
  }

  function mount(canvas, opts) {
    if (!canvas) return null;
    const ctx = canvas.getContext("2d");
    if (!ctx) return null;

    const variant = (opts && opts.variant) || "full";
    const isIcon = variant === "icon";
    const W = (opts && opts.width) || (isIcon ? 36 : 380);
    const H = (opts && opts.height) || (isIcon ? 36 : 244);
    const CX = W * 0.5;
    const CY = isIcon ? H * 0.5 : H * 0.49;
    const R = (opts && opts.radius) || (isIcon ? 12.2 : 88);
    const haloBg = (opts && opts.haloBg) || (isIcon ? "#ffffff" : "#ffffff");
    const ORBIT_RX = R * (isIcon ? 1.26 : 1.24);
    const ORBIT_RY = R * (isIcon ? 0.43 : 0.39);

    function resize() {
      const dpr = Math.min(window.devicePixelRatio || 1, 3);
      canvas.width = Math.round(W * dpr);
      canvas.height = Math.round(H * dpr);
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    }
    resize();

    function sphere3D(lat, lon, spin, r) {
      const rr = r || R;
      const phi = lon + spin;
      const cLat = Math.cos(lat);
      const x0 = rr * cLat * Math.sin(phi);
      const y0 = -rr * Math.sin(lat);
      const z0 = rr * cLat * Math.cos(phi);
      const y1 = y0 * COS_X - z0 * SIN_X;
      const z1 = y0 * SIN_X + z0 * COS_X;
      const x2 = x0 * COS_Z - y1 * SIN_Z;
      const y2 = x0 * SIN_Z + y1 * COS_Z;
      return { x: CX + x2, y: CY + y2, z: z1 };
    }

    function slerpArc(aDeg, bDeg, u, drift, lift) {
      const va = unitVec((aDeg[0] * Math.PI) / 180, (aDeg[1] * Math.PI) / 180 + drift);
      const vb = unitVec((bDeg[0] * Math.PI) / 180, (bDeg[1] * Math.PI) / 180 + drift);
      let dot = va[0] * vb[0] + va[1] * vb[1] + va[2] * vb[2];
      dot = Math.max(-0.999, Math.min(0.999, dot));
      const omega = Math.acos(dot);
      const sinO = Math.sin(omega);
      let x0, y0, z0;
      if (sinO < 1e-4) {
        x0 = va[0] + (vb[0] - va[0]) * u;
        y0 = va[1] + (vb[1] - va[1]) * u;
        z0 = va[2] + (vb[2] - va[2]) * u;
      } else {
        const s0 = Math.sin((1 - u) * omega) / sinO;
        const s1 = Math.sin(u * omega) / sinO;
        x0 = va[0] * s0 + vb[0] * s1;
        y0 = va[1] * s0 + vb[1] * s1;
        z0 = va[2] * s0 + vb[2] * s1;
      }
      const norm = Math.hypot(x0, y0, z0) || 1;
      const alt = R * (1 + lift * Math.sin(Math.PI * u));
      const px = (x0 / norm) * alt,
        py = (y0 / norm) * alt,
        pz = (z0 / norm) * alt;
      const y1 = py * COS_X - pz * SIN_X;
      const z1 = py * SIN_X + pz * COS_X;
      const x2 = px * COS_Z - y1 * SIN_Z;
      const y2 = px * SIN_Z + y1 * COS_Z;
      return { x: CX + x2, y: CY + y2, z: z1 };
    }

    function orbitPt(theta) {
      const x0 = ORBIT_RX * Math.cos(theta);
      const y0 = ORBIT_RY * Math.sin(theta);
      const z0 = Math.sin(theta) * R * 0.92;
      const x1 = x0 * COS_O - y0 * SIN_O;
      const y1 = x0 * SIN_O + y0 * COS_O;
      return { x: CX + x1, y: CY + y1, z: z0 };
    }

    // Precompute static orbit ring segments
    const orbitSteps = isIcon ? 64 : 120;
    const orbitPts = [];
    for (let i = 0; i <= orbitSteps; i++) {
      orbitPts.push(orbitPt((Math.PI * 2 * i) / orbitSteps));
    }
    const orbitSplit = splitFrontBack(orbitPts);

    function drawFrame(progress) {
      ctx.clearRect(0, 0, W, H);
      const spin = (18 * Math.PI) / 180 + progress * (Math.PI / 3);
      const orbitAngle = (-30 * Math.PI) / 180 + progress * (Math.PI * 2);

      // 1. Ambient halo & subtle ground shadow (full mode)
      if (!isIcon) {
        const aura = ctx.createRadialGradient(CX, CY, R * 0.25, CX, CY, R * 1.46);
        aura.addColorStop(0, "rgba(34, 117, 98, 0.105)");
        aura.addColorStop(0.58, "rgba(96, 191, 166, 0.04)");
        aura.addColorStop(1, "rgba(255, 255, 255, 0)");
        ctx.fillStyle = aura;
        ctx.beginPath();
        ctx.arc(CX, CY, R * 1.46, 0, Math.PI * 2);
        ctx.fill();

        ctx.save();
        ctx.translate(CX, CY + R + 15);
        ctx.scale(1, 8 / (R * 0.7));
        const sh = ctx.createRadialGradient(0, 0, 0, 0, 0, R * 0.7);
        sh.addColorStop(0, "rgba(20, 58, 49, 0.11)");
        sh.addColorStop(0.62, "rgba(20, 58, 49, 0.035)");
        sh.addColorStop(1, "rgba(20, 58, 49, 0)");
        ctx.fillStyle = sh;
        ctx.beginPath();
        ctx.arc(0, 0, R * 0.7, 0, Math.PI * 2);
        ctx.fill();
        ctx.restore();
      }

      // 2. Back orbit ring + back comet tail + back satellite
      ctx.lineCap = "round";
      for (const seg of orbitSplit.back) {
        tracePolyline(ctx, seg);
        ctx.strokeStyle = isIcon
          ? "rgba(34, 117, 98, 0.22)"
          : "rgba(34, 117, 98, 0.14)";
        ctx.lineWidth = isIcon ? 0.9 : 1.15;
        ctx.stroke();
      }

      const tailSteps = isIcon ? 24 : 40;
      const tailSpan = isIcon ? 0.92 : 0.80;
      const tailPts = [];
      for (let k = 0; k <= tailSteps; k++) {
        tailPts.push(orbitPt(orbitAngle - tailSpan * (1 - k / tailSteps)));
      }
      const tailSplit = splitFrontBack(tailPts);
      const sat = orbitPt(orbitAngle);
      const tStart = tailPts[0];

      function drawSatBead(wantFront) {
        if ((sat.z >= 0) !== wantFront) return;
        const depthScale = 0.86 + ((sat.z / (R * 0.92)) * 0.5 + 0.5) * 0.26;
        const rGlow = (isIcon ? 4.4 : 12.5) * depthScale;
        const rCore = (isIcon ? 2.45 : 4.9) * depthScale;
        const ringW = (isIcon ? 1.35 : 2.3) * depthScale;

        const g = ctx.createRadialGradient(sat.x, sat.y, 0, sat.x, sat.y, rGlow);
        g.addColorStop(0, "rgba(43, 163, 134, 0.34)");
        g.addColorStop(0.55, "rgba(43, 163, 134, 0.10)");
        g.addColorStop(1, "rgba(43, 163, 134, 0)");
        ctx.fillStyle = g;
        ctx.beginPath();
        ctx.arc(sat.x, sat.y, rGlow, 0, Math.PI * 2);
        ctx.fill();

        const cg = ctx.createRadialGradient(
          sat.x - rCore * 0.32,
          sat.y - rCore * 0.32,
          rCore * 0.1,
          sat.x,
          sat.y,
          rCore,
        );
        cg.addColorStop(0, "#37b091");
        cg.addColorStop(0.56, "#1d6d5a");
        cg.addColorStop(1, "#12493b");
        ctx.beginPath();
        ctx.arc(sat.x, sat.y, rCore, 0, Math.PI * 2);
        ctx.fillStyle = cg;
        ctx.fill();
        ctx.lineWidth = ringW;
        ctx.strokeStyle = haloBg;
        ctx.stroke();

        if (!isIcon) {
          ctx.beginPath();
          ctx.arc(
            sat.x - rCore * 0.28,
            sat.y - rCore * 0.28,
            rCore * 0.22,
            0,
            Math.PI * 2,
          );
          ctx.fillStyle = "rgba(210, 255, 243, 0.78)";
          ctx.fill();
        }
      }

      if (tailSplit.back.length) {
        const bgGrad = ctx.createLinearGradient(tStart.x, tStart.y, sat.x, sat.y);
        bgGrad.addColorStop(0, "rgba(45, 164, 135, 0)");
        bgGrad.addColorStop(1, "rgba(36, 139, 112, 0.24)");
        for (const seg of tailSplit.back) {
          drawTaperedRibbon(ctx, seg, isIcon ? 1.0 : 1.9, bgGrad);
        }
      }
      drawSatBead(false);

      // 3. Glass sphere fill
      const sf = ctx.createRadialGradient(
        CX - R * 0.34,
        CY - R * 0.36,
        R * 0.06,
        CX,
        CY,
        R * 1.05,
      );
      sf.addColorStop(0, "rgba(255, 255, 255, 0.99)");
      sf.addColorStop(0.46, "rgba(241, 249, 246, 0.93)");
      sf.addColorStop(0.82, "rgba(216, 236, 228, 0.88)");
      sf.addColorStop(1, "rgba(192, 223, 212, 0.86)");
      ctx.beginPath();
      ctx.arc(CX, CY, R, 0, Math.PI * 2);
      ctx.fillStyle = sf;
      ctx.fill();

      // 4. Clipped interior graticule & sheen
      ctx.save();
      ctx.beginPath();
      ctx.arc(CX, CY, R, 0, Math.PI * 2);
      ctx.clip();

      if (!isIcon) {
        ctx.save();
        ctx.translate(CX - R * 0.3, CY - R * 0.34);
        ctx.rotate((-26 * Math.PI) / 180);
        ctx.scale(1, 0.65);
        const sp = ctx.createRadialGradient(0, 0, 0, 0, 0, R * 0.52);
        sp.addColorStop(0, "rgba(255, 255, 255, 0.68)");
        sp.addColorStop(0.55, "rgba(255, 255, 255, 0.20)");
        sp.addColorStop(1, "rgba(255, 255, 255, 0)");
        ctx.fillStyle = sp;
        ctx.beginPath();
        ctx.arc(0, 0, R * 0.52, 0, Math.PI * 2);
        ctx.fill();
        ctx.restore();
      }

      // Meridians: 6 symmetric (3 great circles) in full, 4 symmetric (2 great circles) in icon
      const mCount = isIcon ? 4 : 6;
      const mStep = (Math.PI * 2) / mCount;
      const mSamples = isIcon ? 32 : 64;
      const mFrontAll = [],
        mBackAll = [];
      for (let i = 0; i < mCount; i++) {
        const lon = i * mStep;
        const pts = [];
        for (let s = 0; s <= mSamples; s++) {
          pts.push(sphere3D(-Math.PI / 2 + (Math.PI * s) / mSamples, lon, spin));
        }
        const sp = splitFrontBack(pts);
        mFrontAll.push(...sp.front);
        mBackAll.push(...sp.back);
      }

      for (const seg of mBackAll) {
        tracePolyline(ctx, seg);
        ctx.strokeStyle = isIcon
          ? "rgba(34, 117, 98, 0.16)"
          : "rgba(34, 117, 98, 0.095)";
        ctx.lineWidth = isIcon ? 0.7 : 0.95;
        ctx.stroke();
      }

      const parallels = isIcon
        ? [[6, true]]
        : [
            [-44, false],
            [44, false],
            [4, true],
          ];
      const pSamples = isIcon ? 48 : 84;
      for (const [latDeg, isSig] of parallels) {
        const lat = (latDeg * Math.PI) / 180;
        const pts = [];
        for (let s = 0; s <= pSamples; s++) {
          pts.push(sphere3D(lat, (Math.PI * 2 * s) / pSamples, spin));
        }
        const sp = splitFrontBack(pts);
        for (const seg of sp.back) {
          tracePolyline(ctx, seg);
          ctx.strokeStyle = `rgba(34, 117, 98, ${isSig ? (isIcon ? 0.15 : 0.085) : 0.05})`;
          ctx.lineWidth = isSig ? (isIcon ? 0.75 : 1.0) : 0.75;
          ctx.stroke();
        }
        for (const seg of sp.front) {
          tracePolyline(ctx, seg);
          ctx.strokeStyle = `rgba(27, 109, 90, ${isSig ? (isIcon ? 0.68 : 0.5) : 0.16})`;
          ctx.lineWidth = isSig ? (isIcon ? 1.1 : 1.62) : 0.85;
          ctx.stroke();
        }
      }

      for (const seg of mFrontAll) {
        tracePolyline(ctx, seg);
        ctx.strokeStyle = isIcon
          ? "rgba(27, 109, 90, 0.50)"
          : "rgba(27, 109, 90, 0.36)";
        ctx.lineWidth = isIcon ? 0.95 : 1.22;
        ctx.stroke();
      }

      if (!isIcon) {
        for (const [lat, lon] of HUB_NODES) {
          const pt = sphere3D(lat, lon, spin);
          ctx.beginPath();
          if (pt.z >= 0) {
            const depth = pt.z / R;
            ctx.arc(pt.x, pt.y, 1.4 + depth * 0.9, 0, Math.PI * 2);
            ctx.fillStyle = `rgba(27, 109, 90, ${(0.22 + depth * 0.44).toFixed(3)})`;
          } else {
            ctx.arc(pt.x, pt.y, 0.95, 0, Math.PI * 2);
            ctx.fillStyle = "rgba(34, 117, 98, 0.085)";
          }
          ctx.fill();
        }

        const fr = ctx.createLinearGradient(CX - R, CY - R, CX + R * 0.5, CY + R * 0.5);
        fr.addColorStop(0, "rgba(255, 255, 255, 0.92)");
        fr.addColorStop(0.42, "rgba(255, 255, 255, 0.25)");
        fr.addColorStop(1, "rgba(255, 255, 255, 0)");
        ctx.beginPath();
        ctx.arc(CX, CY, R - 1.6, 0, Math.PI * 2);
        ctx.strokeStyle = fr;
        ctx.lineWidth = 1.8;
        ctx.stroke();
      }
      ctx.restore();

      // 5. Crisp directional outer rim
      const rim = ctx.createLinearGradient(CX - R, CY - R, CX + R, CY + R);
      rim.addColorStop(0, "#2c8d77");
      rim.addColorStop(0.52, "#1d6c5a");
      rim.addColorStop(1, "#134e40");
      ctx.beginPath();
      ctx.arc(CX, CY, R, 0, Math.PI * 2);
      ctx.strokeStyle = rim;
      ctx.lineWidth = isIcon ? 1.55 : 2.25;
      ctx.stroke();

      // 6. Choreographed seamless 3D ballistic arcs
      const arcList = isIcon ? ICON_ARCS : FULL_ARCS;
      const arcWindow = isIcon ? 0.54 : 0.62;
      for (const arc of arcList) {
        const local = ((progress - arc.phase) % 1 + 1) % 1;
        if (local > arcWindow) continue;
        const p = local / arcWindow;
        const drift = (local - arcWindow * 0.35) * (Math.PI / 3) * 0.42;
        const [cr, cg, cb] = arc.rgb;
        const [gr, gg, gb] = arc.glow;

        if (!isIcon) {
          if (p < 0.34) {
            const rt = easeOutCubic(p / 0.34);
            const orig = slerpArc(arc.from, arc.to, 0, drift, 0);
            ctx.beginPath();
            ctx.arc(orig.x, orig.y, 2.2 + rt * 10.5, 0, Math.PI * 2);
            ctx.strokeStyle = `rgba(${cr},${cg},${cb},${((1 - rt) * 0.48).toFixed(3)})`;
            ctx.lineWidth = 1.2 * (1 - rt * 0.45);
            ctx.stroke();
          }
          if (p >= 0.64) {
            const rt = easeOutCubic((p - 0.64) / 0.36);
            const dest = slerpArc(arc.from, arc.to, 1, drift, 0);
            ctx.beginPath();
            ctx.arc(dest.x, dest.y, 2.2 + rt * 12.5, 0, Math.PI * 2);
            ctx.strokeStyle = `rgba(${cr},${cg},${cb},${((1 - rt) * 0.54).toFixed(3)})`;
            ctx.lineWidth = 1.25 * (1 - rt * 0.45);
            ctx.stroke();
          }
        }

        const head = easeInOutCubic(Math.min(1, p / 0.66));
        const tail = easeInOutCubic(Math.max(0, (p - 0.18) / 0.78));
        if (head > tail + 0.005) {
          const fadeOut = p > 0.72 ? 1 - easeOutCubic((p - 0.72) / 0.28) : 1;
          const fadeIn = Math.min(1, p / 0.08);
          const env = fadeIn * fadeOut;
          const nSeg = isIcon ? 18 : 34;
          const pts = [];
          for (let k = 0; k <= nSeg; k++) {
            pts.push(
              slerpArc(
                arc.from,
                arc.to,
                tail + (head - tail) * (k / nSeg),
                drift,
                arc.lift,
              ),
            );
          }
          const p0 = pts[0],
            p1 = pts[pts.length - 1];

          // Soft glow pass
          const glowGrad = ctx.createLinearGradient(p0.x, p0.y, p1.x, p1.y);
          glowGrad.addColorStop(0, `rgba(${gr},${gg},${gb},0)`);
          glowGrad.addColorStop(0.5, `rgba(${gr},${gg},${gb},${(0.18 * env).toFixed(3)})`);
          glowGrad.addColorStop(1, `rgba(${gr},${gg},${gb},${(0.36 * env).toFixed(3)})`);
          tracePolyline(ctx, pts);
          ctx.strokeStyle = glowGrad;
          ctx.lineWidth = isIcon ? 2.1 : 4.6;
          ctx.stroke();

          // Smooth tapered ribbon core
          const coreGrad = ctx.createLinearGradient(p0.x, p0.y, p1.x, p1.y);
          coreGrad.addColorStop(0, `rgba(${cr},${cg},${cb},0)`);
          coreGrad.addColorStop(0.35, `rgba(${cr},${cg},${cb},${(0.42 * env).toFixed(3)})`);
          coreGrad.addColorStop(1, `rgba(${cr},${cg},${cb},${(0.94 * env).toFixed(3)})`);
          drawTaperedRibbon(ctx, pts, isIcon ? 0.65 : 1.32, coreGrad);

          if (p < 0.72) {
            const hf = p < 0.62 ? 1 : Math.max(0, 1 - (p - 0.62) / 0.1);
            const alpha = hf * fadeIn;
            const rG = isIcon ? 3.4 : 10.2;
            const hg = ctx.createRadialGradient(p1.x, p1.y, 0, p1.x, p1.y, rG);
            hg.addColorStop(0, `rgba(255,255,255,${(0.98 * alpha).toFixed(3)})`);
            hg.addColorStop(0.3, `rgba(${gr},${gg},${gb},${(0.56 * alpha).toFixed(3)})`);
            hg.addColorStop(1, `rgba(${cr},${cg},${cb},0)`);
            ctx.fillStyle = hg;
            ctx.beginPath();
            ctx.arc(p1.x, p1.y, rG, 0, Math.PI * 2);
            ctx.fill();

            ctx.beginPath();
            ctx.arc(p1.x, p1.y, isIcon ? 1.15 : 2.55, 0, Math.PI * 2);
            ctx.fillStyle = `rgba(255,255,255,${alpha.toFixed(3)})`;
            ctx.fill();
            ctx.strokeStyle = `rgba(${cr},${cg},${cb},${alpha.toFixed(3)})`;
            ctx.lineWidth = isIcon ? 0.65 : 1.15;
            ctx.stroke();
          }
        }
      }

      // 7. Front orbit ring + silky front comet ribbon + front satellite bead
      for (const seg of orbitSplit.front) {
        tracePolyline(ctx, seg);
        ctx.strokeStyle = isIcon
          ? "rgba(30, 112, 93, 0.36)"
          : "rgba(30, 112, 93, 0.30)";
        ctx.lineWidth = isIcon ? 1.0 : 1.3;
        ctx.stroke();
      }
      if (tailSplit.front.length) {
        const fgGrad = ctx.createLinearGradient(tStart.x, tStart.y, sat.x, sat.y);
        fgGrad.addColorStop(0, "rgba(45, 164, 135, 0)");
        fgGrad.addColorStop(0.45, "rgba(36, 139, 112, 0.16)");
        fgGrad.addColorStop(1, "rgba(28, 111, 91, 0.56)");
        for (const seg of tailSplit.front) {
          drawTaperedRibbon(ctx, seg, isIcon ? 1.35 : 2.35, fgGrad);
        }
      }
      drawSatBead(true);
    }

    let visible = true;
    let rafId = 0;
    let startTime = 0;
    const staticPhase = 0.18;

    const io =
      typeof IntersectionObserver !== "undefined"
        ? new IntersectionObserver(
            (es) => {
              visible = es[0].isIntersecting;
            },
            { threshold: 0.01 },
          )
        : null;
    if (io) io.observe(canvas);

    function tick(now) {
      if (!startTime) startTime = now;
      if (visible && !document.hidden && !reduced.matches) {
        const progress = ((now - startTime) % PERIOD_MS) / PERIOD_MS;
        drawFrame(progress);
      }
      rafId = requestAnimationFrame(tick);
    }

    drawFrame(staticPhase);
    if (!reduced.matches) rafId = requestAnimationFrame(tick);

    const onResize = () => {
      resize();
      if (reduced.matches) drawFrame(staticPhase);
    };
    window.addEventListener("resize", onResize);

    return {
      destroy() {
        if (rafId) cancelAnimationFrame(rafId);
        if (io) io.disconnect();
        window.removeEventListener("resize", onResize);
      },
    };
  }

  function mountFavicon(options) {
    const opts = options || {};
    const size = opts.size || 64;
    const fps = opts.fps || 12;
    const intervalMs = 1000 / fps;
    const CX = size / 2;
    const CY = size / 2;
    const R = opts.radius || size * 0.422; // ~27px on 64x64 canvas for bold 16px tab legibility

    const canvas = document.createElement("canvas");
    canvas.width = size;
    canvas.height = size;
    const ctx = canvas.getContext("2d");
    if (!ctx) return { destroy() {} };

    function sphere3D(lat, lon, spin) {
      const a = lon + spin;
      const cl = Math.cos(lat);
      const x0 = R * cl * Math.sin(a);
      const y0 = -R * Math.sin(lat);
      const z0 = R * cl * Math.cos(a);
      const y1 = y0 * COS_X - z0 * SIN_X;
      const z1 = y0 * SIN_X + z0 * COS_X;
      const x2 = x0 * COS_Z - y1 * SIN_Z;
      const y2 = x0 * SIN_Z + y1 * COS_Z;
      return { x: CX + x2, y: CY + y2, z: z1 };
    }

    function drawGlobeOnly(progress) {
      ctx.clearRect(0, 0, size, size);
      // Seamless 90-degree shift over PERIOD_MS matches 4-fold meridian symmetry
      const spin = (18 * Math.PI) / 180 + progress * (Math.PI / 2);

      // 1. Luminous emerald-tinted glass sphere fill
      const sf = ctx.createRadialGradient(
        CX - R * 0.34,
        CY - R * 0.36,
        R * 0.06,
        CX,
        CY,
        R * 1.04,
      );
      sf.addColorStop(0, "rgba(255, 255, 255, 1)");
      sf.addColorStop(0.46, "rgba(238, 248, 244, 0.98)");
      sf.addColorStop(0.82, "rgba(205, 231, 221, 0.96)");
      sf.addColorStop(1, "rgba(176, 214, 200, 0.96)");
      ctx.beginPath();
      ctx.arc(CX, CY, R, 0, Math.PI * 2);
      ctx.fillStyle = sf;
      ctx.fill();

      // 2. Clipped rotating 3D graticule (globe only — zero orbit ring, zero light dots)
      ctx.save();
      ctx.beginPath();
      ctx.arc(CX, CY, R, 0, Math.PI * 2);
      ctx.clip();
      ctx.lineCap = "round";

      const mCount = 4;
      const mStep = (Math.PI * 2) / mCount;
      const mSamples = 32;
      const mFrontAll = [];
      const mBackAll = [];
      for (let i = 0; i < mCount; i++) {
        const lon = i * mStep;
        const pts = [];
        for (let s = 0; s <= mSamples; s++) {
          pts.push(sphere3D(-Math.PI / 2 + (Math.PI * s) / mSamples, lon, spin));
        }
        const sp = splitFrontBack(pts);
        mFrontAll.push(...sp.front);
        mBackAll.push(...sp.back);
      }

      for (const seg of mBackAll) {
        tracePolyline(ctx, seg);
        ctx.strokeStyle = "rgba(34, 117, 98, 0.22)";
        ctx.lineWidth = 2.0;
        ctx.stroke();
      }

      // Signature tilted equator parallel
      const eqLat = (6 * Math.PI) / 180;
      const eqPts = [];
      for (let s = 0; s <= 48; s++) {
        eqPts.push(sphere3D(eqLat, (Math.PI * 2 * s) / 48, spin));
      }
      const eqSplit = splitFrontBack(eqPts);
      for (const seg of eqSplit.back) {
        tracePolyline(ctx, seg);
        ctx.strokeStyle = "rgba(34, 117, 98, 0.22)";
        ctx.lineWidth = 2.1;
        ctx.stroke();
      }
      for (const seg of eqSplit.front) {
        tracePolyline(ctx, seg);
        ctx.strokeStyle = "rgba(25, 106, 88, 0.80)";
        ctx.lineWidth = 3.1;
        ctx.stroke();
      }

      for (const seg of mFrontAll) {
        tracePolyline(ctx, seg);
        ctx.strokeStyle = "rgba(25, 106, 88, 0.64)";
        ctx.lineWidth = 2.6;
        ctx.stroke();
      }
      ctx.restore();

      // 3. Bold directional emerald outer rim
      const rim = ctx.createLinearGradient(CX - R, CY - R, CX + R, CY + R);
      rim.addColorStop(0, "#2c8d77");
      rim.addColorStop(0.52, "#1d6c5a");
      rim.addColorStop(1, "#134e40");
      ctx.beginPath();
      ctx.arc(CX, CY, R, 0, Math.PI * 2);
      ctx.strokeStyle = rim;
      ctx.lineWidth = 4.2;
      ctx.stroke();
    }

    let link = document.getElementById("lw-dynamic-favicon");
    if (!link) {
      document
        .querySelectorAll('link[rel~="icon"]')
        .forEach((el) => el.parentNode && el.parentNode.removeChild(el));
      link = document.createElement("link");
      link.id = "lw-dynamic-favicon";
      link.rel = "icon";
      link.type = "image/png";
      document.head.appendChild(link);
    }

    function pushFrame(progress) {
      drawGlobeOnly(progress);
      link.href = canvas.toDataURL("image/png");
    }

    let rafId = 0;
    let startTime = 0;
    let lastDraw = 0;
    const staticPhase = 0.18;

    pushFrame(staticPhase);

    function tick(now) {
      if (!startTime) startTime = now;
      if (!document.hidden && !reduced.matches && now - lastDraw >= intervalMs) {
        lastDraw = now;
        const progress = ((now - startTime) % PERIOD_MS) / PERIOD_MS;
        pushFrame(progress);
      }
      rafId = requestAnimationFrame(tick);
    }
    if (!reduced.matches) rafId = requestAnimationFrame(tick);

    return {
      renderFrame(progress) {
        drawGlobeOnly(progress);
        return canvas.toDataURL("image/png");
      },
      destroy() {
        if (rafId) cancelAnimationFrame(rafId);
      },
    };
  }

  window.LW_LOGO = { mount, mountFavicon };

  // Auto-mount standalone #lw-globe-canvas if present
  const standalone = document.getElementById("lw-globe-canvas");
  if (standalone && !standalone.dataset.lwMounted) {
    standalone.dataset.lwMounted = "1";
    mount(standalone, { variant: "full", width: 380, height: 244, radius: 88 });
  }
})();
