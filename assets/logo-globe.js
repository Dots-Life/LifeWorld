/* Animated LifeWorld logo globe for the #release closing section:
   - True 3D spherical rotation along the logo's signature 30-degree tilt (passing world time)
   - Signature orbiting logo node along an inclined ring
   - Organic, periodically spawning 3D ballistic arcs with luminous traveling light-dots
     and launch/arrival ripples (information flow across a dynamic environment) */
(function () {
  "use strict";
  const canvas = document.getElementById("lw-globe-canvas");
  if (!canvas) return;
  const ctx = canvas.getContext("2d");
  if (!ctx) return;

  const reduced = matchMedia("(prefers-reduced-motion: reduce)");
  const W = 380,
    H = 260,
    CX = W * 0.5,
    CY = H * 0.51,
    R = 92;

  // Signature LifeWorld logo axial tilt (~26 deg feels faithful and elegant in 3D)
  const TILT_Z = (26 * Math.PI) / 180;
  const TILT_X = (16 * Math.PI) / 180;
  const cosZ = Math.cos(TILT_Z),
    sinZ = Math.sin(TILT_Z);
  const cosX = Math.cos(TILT_X),
    sinX = Math.sin(TILT_X);

  function resize() {
    const dpr = Math.min(window.devicePixelRatio || 1, 2.5);
    canvas.width = Math.round(W * dpr);
    canvas.height = Math.round(H * dpr);
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  }
  resize();
  window.addEventListener("resize", resize);

  // Convert (lat, lon) in radians + spin angle -> 3D tilted coords {x, y, z} on sphere of radius r
  function sphere3D(lat, lon, spin, r = R) {
    const phi = lon + spin;
    const cLat = Math.cos(lat);
    const x0 = r * cLat * Math.sin(phi);
    const y0 = -r * Math.sin(lat);
    const z0 = r * cLat * Math.cos(phi);
    // Pitch slightly around X so north pole tips toward viewer
    const y1 = y0 * cosX - z0 * sinX;
    const z1 = y0 * sinX + z0 * cosX;
    // Apply LifeWorld logo's signature Z-tilt
    const x2 = x0 * cosZ - y1 * sinZ;
    const y2 = x0 * sinZ + y1 * cosZ;
    return { x: CX + x2, y: CY + y2, z: z1, ux: x2 / r, uy: y2 / r, uz: z1 / r };
  }

  // World hub nodes distributed across the globe (lat, lon in degrees)
  const nodes = [
    [40.7, -74.0], // New York
    [30.3, -97.7], // Austin
    [41.9, -87.6], // Chicago
    [47.6, -122.3], // Seattle
    [51.5, -0.1], // London
    [47.4, 8.5], // Zurich
    [35.7, 139.7], // Tokyo
    [31.2, 121.5], // Shanghai
    [1.3, 103.8], // Singapore
    [-33.9, 151.2], // Sydney
    [25.2, 55.3], // Dubai
    [-23.5, -46.6], // Sao Paulo
    [37.8, -122.4], // SF
    [48.9, 2.3], // Paris
    [22.3, 114.2], // Hong Kong
    [59.3, 18.1], // Stockholm
  ].map(([lat, lon]) => ({
    lat: (lat * Math.PI) / 180,
    lon: (lon * Math.PI) / 180,
  }));

  // Brand-aligned ballistic arc palettes (forest teal, brand violet, crisp steel blue)
  const palettes = [
    { stroke: [34, 122, 92], glow: "rgba(42, 168, 124, 0.55)", core: "#eafff6" },
    { stroke: [106, 82, 174], glow: "rgba(132, 104, 212, 0.52)", core: "#f5f0ff" },
    { stroke: [48, 108, 156], glow: "rgba(72, 146, 206, 0.52)", core: "#eef8ff" },
  ];

  // Active ballistic trajectories & landing ripples
  const arcs = [];
  const ripples = [];
  let spin = 0.35;
  let orbitAngle = 0.7;
  let spawnTimer = 350;
  let paletteIdx = 0;
  let visible = true;
  let last = 0;

  function unitVec(lat, lon) {
    const c = Math.cos(lat);
    return [c * Math.sin(lon), -Math.sin(lat), c * Math.cos(lon)];
  }

  function slerpTo3D(a, b, u, spinVal, lift) {
    const va = unitVec(a.lat, a.lon + spinVal);
    const vb = unitVec(b.lat, b.lon + spinVal);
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
    // Elevate smoothly into a ballistic arc above the globe surface
    const altitude = R * (1 + lift * Math.sin(Math.PI * u));
    const px = x0 * altitude,
      py = y0 * altitude,
      pz = z0 * altitude;
    const y1 = py * cosX - pz * sinX;
    const z1 = py * sinX + pz * cosX;
    const x2 = px * cosZ - y1 * sinZ;
    const y2 = px * sinZ + y1 * cosZ;
    return { x: CX + x2, y: CY + y2, z: z1 };
  }

  function spawnArc(forceStaticProgress = null) {
    // Pick two front-facing nodes with pleasing angular separation
    const front = nodes
      .map((n, idx) => ({ idx, n, p: sphere3D(n.lat, n.lon, spin) }))
      .filter((item) => item.p.z > R * 0.12);
    if (front.length < 2) return;
    let best = null;
    for (let tries = 0; tries < 18; tries++) {
      const a = front[Math.floor(Math.random() * front.length)];
      const b = front[Math.floor(Math.random() * front.length)];
      if (a.idx === b.idx) continue;
      const dist = Math.hypot(a.p.x - b.p.x, a.p.y - b.p.y);
      if (dist > R * 0.65 && dist < R * 1.85) {
        best = [a.n, b.n, dist];
        break;
      }
    }
    if (!best) best = [front[0].n, front[front.length - 1].n, R];
    const [from, to, dist] = best;
    const pal = palettes[paletteIdx++ % palettes.length];
    const lift = 0.22 + (dist / (R * 2)) * 0.24;
    const duration = 2200 + Math.random() * 900;
    const arc = {
      from,
      to,
      pal,
      lift,
      age: forceStaticProgress !== null ? duration * forceStaticProgress : 0,
      duration,
      landed: false,
    };
    arcs.push(arc);
    if (forceStaticProgress === null) {
      ripples.push({ node: from, pal, age: 0, duration: 900 });
    }
  }

  function drawMeridian(lonRad, isPrimary) {
    const steps = 64;
    let prev = null;
    for (let i = 0; i <= steps; i++) {
      const lat = -Math.PI / 2 + (Math.PI * i) / steps;
      const p = sphere3D(lat, lonRad, spin);
      if (prev) {
        const front = (p.z + prev.z) * 0.5 >= 0;
        const depth = Math.max(0, (p.z + prev.z) * 0.5 / R);
        ctx.beginPath();
        ctx.moveTo(prev.x, prev.y);
        ctx.lineTo(p.x, p.y);
        if (front) {
          ctx.strokeStyle = isPrimary
            ? `rgba(30, 86, 68, ${0.32 + depth * 0.42})`
            : `rgba(42, 98, 80, ${0.13 + depth * 0.2})`;
          ctx.lineWidth = isPrimary ? 1.45 : 0.95;
        } else {
          ctx.strokeStyle = "rgba(72, 118, 102, 0.08)";
          ctx.lineWidth = 0.8;
        }
        ctx.stroke();
      }
      prev = p;
    }
  }

  function drawParallel(latDeg, isSignature) {
    const lat = (latDeg * Math.PI) / 180;
    const steps = 72;
    let prev = null;
    for (let i = 0; i <= steps; i++) {
      const lon = (Math.PI * 2 * i) / steps;
      const p = sphere3D(lat, lon, spin);
      if (prev) {
        const front = (p.z + prev.z) * 0.5 >= 0;
        const depth = Math.max(0, (p.z + prev.z) * 0.5 / R);
        ctx.beginPath();
        ctx.moveTo(prev.x, prev.y);
        ctx.lineTo(p.x, p.y);
        if (front) {
          ctx.strokeStyle = isSignature
            ? `rgba(28, 84, 66, ${0.34 + depth * 0.42})`
            : `rgba(52, 104, 88, ${0.1 + depth * 0.16})`;
          ctx.lineWidth = isSignature ? 1.45 : 0.85;
        } else {
          ctx.strokeStyle = "rgba(72, 118, 102, 0.065)";
          ctx.lineWidth = 0.75;
        }
        ctx.stroke();
      }
      prev = p;
    }
  }

  // Orbiting LifeWorld logo dot along an inclined external ring
  function orbitPoint(theta) {
    const rx = R * 1.24,
      ry = R * 0.42;
    const x0 = rx * Math.cos(theta);
    const y0 = ry * Math.sin(theta);
    const z0 = Math.sin(theta) * R * 0.9; // positive = front of globe
    const rot = (-24 * Math.PI) / 180;
    const x1 = x0 * Math.cos(rot) - y0 * Math.sin(rot);
    const y1 = x0 * Math.sin(rot) + y0 * Math.cos(rot);
    return { x: CX + x1, y: CY + y1, z: z0 };
  }

  function drawOrbitHalf(frontOnly) {
    const steps = 84;
    let prev = null;
    for (let i = 0; i <= steps; i++) {
      const th = (Math.PI * 2 * i) / steps;
      const p = orbitPoint(th);
      if (prev) {
        const isFront = (p.z + prev.z) * 0.5 >= 0;
        if (isFront === frontOnly) {
          ctx.beginPath();
          ctx.moveTo(prev.x, prev.y);
          ctx.lineTo(p.x, p.y);
          ctx.strokeStyle = frontOnly
            ? "rgba(38, 104, 82, 0.24)"
            : "rgba(38, 104, 82, 0.1)";
          ctx.lineWidth = 1.1;
          ctx.setLineDash(frontOnly ? [] : [3, 4]);
          ctx.stroke();
          ctx.setLineDash([]);
        }
      }
      prev = p;
    }
  }

  function drawLogoSatellite(frontOnly) {
    const sat = orbitPoint(orbitAngle);
    if ((sat.z >= 0) !== frontOnly) return;
    // Soft comet wake behind the signature dot
    for (let k = 1; k <= 8; k++) {
      const tp = orbitPoint(orbitAngle - k * 0.065);
      ctx.beginPath();
      ctx.arc(tp.x, tp.y, Math.max(1.2, 3.8 - k * 0.35), 0, Math.PI * 2);
      ctx.fillStyle = `rgba(38, 118, 90, ${0.28 - k * 0.03})`;
      ctx.fill();
    }
    // Signature LifeWorld solid dot with crisp paper halo
    ctx.beginPath();
    ctx.arc(sat.x, sat.y, 7.2, 0, Math.PI * 2);
    ctx.fillStyle = "rgba(42, 134, 100, 0.18)";
    ctx.fill();
    ctx.beginPath();
    ctx.arc(sat.x, sat.y, 4.4, 0, Math.PI * 2);
    ctx.fillStyle = "#215c47";
    ctx.fill();
    ctx.lineWidth = 2;
    ctx.strokeStyle = "#f6f8fb";
    ctx.stroke();
  }

  function drawArcs() {
    for (const arc of arcs) {
      // Progress phases: 0..0.68 travel head from 0->1, 0.25..1.0 tail catches up 0->1
      const p = Math.min(1, arc.age / arc.duration);
      const head = Math.min(1, p / 0.68);
      const tail = Math.max(0, (p - 0.22) / 0.78);
      if (tail >= head) continue;

      const samples = 42;
      const [cr, cg, cb] = arc.pal.stroke;

      // Draw luminous tapered ballistic trajectory
      let prev = null;
      for (let i = 0; i <= samples; i++) {
        const u = tail + ((head - tail) * i) / samples;
        const pt = slerpTo3D(arc.from, arc.to, u, spin, arc.lift);
        if (prev) {
          const segFrac = i / samples; // brighter near head
          const fadeOut = p > 0.72 ? 1 - (p - 0.72) / 0.28 : 1;
          const alpha = (0.14 + 0.76 * segFrac) * fadeOut;
          ctx.beginPath();
          ctx.moveTo(prev.x, prev.y);
          ctx.lineTo(pt.x, pt.y);
          ctx.strokeStyle = `rgba(${cr}, ${cg}, ${cb}, ${alpha.toFixed(3)})`;
          ctx.lineWidth = 1.1 + segFrac * 1.45;
          ctx.lineCap = "round";
          ctx.stroke();
        }
        prev = pt;
      }

      // Draw glowing ballistic light-dot at head while in flight
      if (p < 0.72) {
        const hp = slerpTo3D(arc.from, arc.to, head, spin, arc.lift);
        const halo = ctx.createRadialGradient(hp.x, hp.y, 0.5, hp.x, hp.y, 11);
        halo.addColorStop(0, arc.pal.core);
        halo.addColorStop(0.35, arc.pal.glow);
        halo.addColorStop(1, `rgba(${cr}, ${cg}, ${cb}, 0)`);
        ctx.beginPath();
        ctx.arc(hp.x, hp.y, 11, 0, Math.PI * 2);
        ctx.fillStyle = halo;
        ctx.fill();

        ctx.beginPath();
        ctx.arc(hp.x, hp.y, 2.7, 0, Math.PI * 2);
        ctx.fillStyle = "#ffffff";
        ctx.fill();
        ctx.lineWidth = 1;
        ctx.strokeStyle = `rgba(${cr}, ${cg}, ${cb}, 0.9)`;
        ctx.stroke();
      }
    }
  }

  function drawRipples() {
    for (const rip of ripples) {
      const t = rip.age / rip.duration;
      if (t >= 1) continue;
      const pt = sphere3D(rip.node.lat, rip.node.lon, spin);
      if (pt.z < -R * 0.1) continue;
      const [cr, cg, cb] = rip.pal.stroke;
      const radius = 3 + t * 14;
      ctx.beginPath();
      ctx.arc(pt.x, pt.y, radius, 0, Math.PI * 2);
      ctx.strokeStyle = `rgba(${cr}, ${cg}, ${cb}, ${(1 - t) * 0.65})`;
      ctx.lineWidth = 1.4 * (1 - t * 0.5);
      ctx.stroke();
    }
  }

  function render() {
    ctx.clearRect(0, 0, W, H);

    // Subtle soft ambient aura behind globe
    const aura = ctx.createRadialGradient(CX, CY, R * 0.3, CX, CY, R * 1.45);
    aura.addColorStop(0, "rgba(182, 224, 208, 0.24)");
    aura.addColorStop(0.65, "rgba(196, 218, 232, 0.08)");
    aura.addColorStop(1, "rgba(246, 248, 251, 0)");
    ctx.fillStyle = aura;
    ctx.beginPath();
    ctx.arc(CX, CY, R * 1.45, 0, Math.PI * 2);
    ctx.fill();

    // Back half of inclined logo orbit + satellite if behind globe
    drawOrbitHalf(false);
    drawLogoSatellite(false);

    // Translucent editorial glass-sphere fill
    const sphereGrad = ctx.createRadialGradient(
      CX - R * 0.34,
      CY - R * 0.34,
      R * 0.1,
      CX,
      CY,
      R,
    );
    sphereGrad.addColorStop(0, "rgba(255, 255, 255, 0.92)");
    sphereGrad.addColorStop(0.55, "rgba(234, 245, 240, 0.72)");
    sphereGrad.addColorStop(1, "rgba(202, 226, 218, 0.48)");
    ctx.beginPath();
    ctx.arc(CX, CY, R, 0, Math.PI * 2);
    ctx.fillStyle = sphereGrad;
    ctx.fill();

    // Rotating longitude meridians (6 spaced every 30 deg; 2 bolder echoing logo silhouette)
    for (let i = 0; i < 6; i++) {
      drawMeridian((i * Math.PI) / 6, i === 0 || i === 3);
    }
    // Latitude parallels (equator + signature sweeping arc + upper/lower bands)
    drawParallel(-42, false);
    drawParallel(0, true);
    drawParallel(42, false);

    // Crisp outer rim echoing the LifeWorld logo circle
    ctx.beginPath();
    ctx.arc(CX, CY, R, 0, Math.PI * 2);
    ctx.strokeStyle = "#225846";
    ctx.lineWidth = 2.0;
    ctx.stroke();

    // World anchor nodes (depth-shaded)
    for (const n of nodes) {
      const pt = sphere3D(n.lat, n.lon, spin);
      const front = pt.z >= 0;
      const depth = Math.max(0, pt.z / R);
      ctx.beginPath();
      ctx.arc(pt.x, pt.y, front ? 1.8 + depth * 1.1 : 1.1, 0, Math.PI * 2);
      ctx.fillStyle = front
        ? `rgba(30, 96, 74, ${0.32 + depth * 0.55})`
        : "rgba(92, 134, 120, 0.14)";
      ctx.fill();
    }

    // Expanding origin & destination ripples + elevated ballistic arcs with light dots
    drawRipples();
    drawArcs();

    // Front half of inclined logo orbit + signature logo dot in front
    drawOrbitHalf(true);
    drawLogoSatellite(true);
  }

  new IntersectionObserver(
    (es) => {
      visible = es[0].isIntersecting;
      last = 0;
    },
    { threshold: 0.02 },
  ).observe(canvas);

  function tick(now) {
    const dt = last ? Math.min(now - last, 60) : 0;
    last = now;
    if (visible && !document.hidden && !reduced.matches) {
      // Gentle, dignified Earth rotation (one full turn ~28 seconds)
      spin += (dt / 1000) * 0.22;
      orbitAngle += (dt / 1000) * 0.42;

      // Spawn organic ballistic information arcs periodically (keep 2-4 active)
      spawnTimer -= dt;
      if (spawnTimer <= 0 && arcs.length < 4) {
        spawnArc();
        spawnTimer = 850 + Math.random() * 950;
      }

      // Advance arcs & trigger landing ripples on arrival
      for (let i = arcs.length - 1; i >= 0; i--) {
        const a = arcs[i];
        a.age += dt;
        const p = a.age / a.duration;
        if (!a.landed && p >= 0.68) {
          a.landed = true;
          ripples.push({ node: a.to, pal: a.pal, age: 0, duration: 950 });
        }
        if (a.age >= a.duration) arcs.splice(i, 1);
      }

      for (let i = ripples.length - 1; i >= 0; i--) {
        ripples[i].age += dt;
        if (ripples[i].age >= ripples[i].duration) ripples.splice(i, 1);
      }

      render();
    }
    requestAnimationFrame(tick);
  }

  // Seed 2 initial arcs so the globe feels alive immediately on scroll-in
  spawnArc(0.28);
  spawnArc(0.54);
  render();
  if (!reduced.matches) requestAnimationFrame(tick);
})();
