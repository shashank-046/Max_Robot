/* sim3d.js - 3D view of MAX ROBO (Three.js r170, vendored in /static/vendor/).
 *
 * The robot is built from simple shapes at real size (metres): acrylic plates,
 * brass standoffs, yellow TT motors, black-tyre wheels, 2x18650 pack, ESP32,
 * L298N, HC-SR04 front + rear, LEDs, a little face screen and wires.
 * It follows the hub state: pose (smoothed), wheel spin from actual motion,
 * ultrasonic beams sized to the readings, LEDs, tilt, face expression.
 *
 * World (hub) coords: x right, y "north", heading CCW in degrees.
 * Three.js coords:    X = x, Z = -y, Y up; robot forward = local +X.
 */
import * as THREE from "three";
import { OrbitControls } from "three/addons/controls/OrbitControls.js";

const WHEEL_R = 0.033, TRACK = 0.17, BEAM_HALF_ANGLE = THREE.MathUtils.degToRad(8);
const CREAM = 0xf4efe4;

function api(path, body) {
  return fetch(path, { method: "POST", headers: { "Content-Type": "application/json" },
                       body: JSON.stringify(body) }).then(r => r.json()).catch(() => ({}));
}

// ---------------------------------------------------------------- textures
function floorTexture() {
  const c = document.createElement("canvas"); c.width = c.height = 256;
  const g = c.getContext("2d");
  g.fillStyle = "#f6f2ea"; g.fillRect(0, 0, 256, 256);
  g.strokeStyle = "#e3dccd"; g.lineWidth = 3;
  g.strokeRect(0, 0, 256, 256);
  const t = new THREE.CanvasTexture(c);
  t.wrapS = t.wrapT = THREE.RepeatWrapping;
  t.anisotropy = 4;
  t.colorSpace = THREE.SRGBColorSpace;
  return t;
}

function cardboardTexture() {
  const c = document.createElement("canvas"); c.width = c.height = 128;
  const g = c.getContext("2d");
  g.fillStyle = "#d8a76e"; g.fillRect(0, 0, 128, 128);
  for (let i = 0; i < 400; i++) {                 // paper grain
    g.fillStyle = `rgba(120,80,40,${Math.random() * 0.06})`;
    g.fillRect(Math.random() * 128, Math.random() * 128, 2, 2);
  }
  g.fillStyle = "rgba(150,100,55,.35)"; g.fillRect(0, 60, 128, 6);   // tape strip
  const t = new THREE.CanvasTexture(c); t.colorSpace = THREE.SRGBColorSpace;
  return t;
}

// little face on the robot's screen (simplified version of face.js)
function drawFace(ctx, expr) {
  const W = 256, H = 160;
  ctx.fillStyle = "#fff"; ctx.fillRect(0, 0, W, H);
  ctx.fillStyle = "#111"; ctx.strokeStyle = "#111"; ctx.lineWidth = 9; ctx.lineCap = "round";
  const eye = (x, kind) => {
    const y = 66;
    ctx.beginPath();
    if (kind === "arc") { ctx.arc(x, y + 12, 22, Math.PI * 1.15, Math.PI * 1.85); ctx.stroke(); }
    else if (kind === "line") { ctx.moveTo(x - 20, y + 6); ctx.quadraticCurveTo(x, y + 18, x + 20, y + 6); ctx.stroke(); }
    else if (kind === "x") { ctx.moveTo(x - 16, y - 16); ctx.lineTo(x + 16, y + 16); ctx.moveTo(x + 16, y - 16); ctx.lineTo(x - 16, y + 16); ctx.stroke(); }
    else if (kind === "heart") {
      ctx.fillStyle = "#ef4466"; ctx.moveTo(x, y + 20);
      ctx.bezierCurveTo(x - 36, y - 4, x - 18, y - 34, x, y - 14);
      ctx.bezierCurveTo(x + 18, y - 34, x + 36, y - 4, x, y + 20); ctx.fill(); ctx.fillStyle = "#111";
    } else {
      const s = kind === "big" ? 1.2 : kind === "small" ? 0.7 : 1;
      ctx.ellipse(x, y, 20 * s, 28 * s, 0, 0, Math.PI * 2); ctx.fill();
      ctx.fillStyle = "#fff"; ctx.beginPath(); ctx.arc(x - 7 * s, y - 10 * s, 6 * s, 0, 7); ctx.fill(); ctx.fillStyle = "#111";
    }
  };
  const E = {
    happy: ["arc", "arc"], excited: ["big", "big"], love: ["heart", "heart"], wink: ["oval", "arc"],
    listening: ["big", "big"], surprised: ["big", "big"], scared: ["small", "small"],
    sleepy: ["line", "line"], dizzy: ["x", "x"], confused: ["big", "small"],
  }[expr] || ["oval", "oval"];
  eye(84, E[0]); eye(172, E[1]);
  ctx.fillStyle = "rgba(244,166,183,.85)";
  if (!["sad", "scared", "dizzy"].includes(expr)) {
    ctx.beginPath(); ctx.ellipse(46, 108, 18, 9, 0, 0, 7); ctx.ellipse(210, 108, 18, 9, 0, 0, 7); ctx.fill();
  }
  ctx.beginPath(); ctx.lineWidth = 7;
  const m = { happy: "big", excited: "big", love: "big", surprised: "o", sad: "frown", angry: "frown",
              scared: "wavy", dizzy: "wavy", confused: "wavy", speaking: "open", thinking: "flat",
              sleepy: "small", listening: "small" }[expr] || "smile";
  if (m === "big" || m === "open") {
    ctx.fillStyle = "#3b1515"; ctx.moveTo(100, 108); ctx.quadraticCurveTo(128, m === "big" ? 150 : 140, 156, 108);
    ctx.quadraticCurveTo(128, 116, 100, 108); ctx.fill(); ctx.stroke();
  } else if (m === "o") { ctx.fillStyle = "#3b1515"; ctx.ellipse(128, 120, 11, 15, 0, 0, 7); ctx.fill(); }
  else if (m === "frown") { ctx.moveTo(104, 128); ctx.quadraticCurveTo(128, 108, 152, 128); ctx.stroke(); }
  else if (m === "wavy") { ctx.moveTo(100, 122); for (let i = 0; i < 4; i++) ctx.quadraticCurveTo(107 + i * 14, 112 + (i % 2) * 20, 114 + i * 14, 122); ctx.stroke(); }
  else if (m === "flat") { ctx.moveTo(110, 120); ctx.lineTo(146, 120); ctx.stroke(); }
  else if (m === "small") { ctx.moveTo(116, 116); ctx.quadraticCurveTo(128, 126, 140, 116); ctx.stroke(); }
  else { ctx.moveTo(102, 112); ctx.quadraticCurveTo(128, 136, 154, 112); ctx.stroke(); }
}

// ---------------------------------------------------------------- robot model
function buildRobot() {
  const robot = new THREE.Group();          // position + heading
  const body = new THREE.Group();           // tilt (pitch / roll)
  robot.add(body);
  const parts = {};
  const std = (color, extra = {}) => new THREE.MeshStandardMaterial({ color, roughness: 0.55, metalness: 0.05, ...extra });
  const box = (w, h, d, mat, x, y, z, parent = body) => {
    const m = new THREE.Mesh(new THREE.BoxGeometry(w, h, d), mat);
    m.position.set(x, y, z); m.castShadow = true; m.receiveShadow = true; parent.add(m); return m;
  };
  const cyl = (r, len, mat, x, y, z, axis = "y", parent = body, seg = 20) => {
    const m = new THREE.Mesh(new THREE.CylinderGeometry(r, r, len, seg), mat);
    if (axis === "x") m.rotation.z = Math.PI / 2;
    if (axis === "z") m.rotation.x = Math.PI / 2;
    m.position.set(x, y, z); m.castShadow = true; parent.add(m); return m;
  };

  // acrylic plates
  const acrylic = new THREE.MeshPhysicalMaterial({ color: 0xdfefff, transparent: true, opacity: 0.38,
    roughness: 0.08, metalness: 0, transmission: 0.2, thickness: 0.003 });
  box(0.26, 0.003, 0.15, acrylic, 0, 0.045, 0);
  box(0.24, 0.003, 0.14, acrylic, -0.005, 0.088, 0);
  // brass standoffs
  const brass = std(0xd9b54a, { metalness: 0.7, roughness: 0.3 });
  [[0.1, 0.06], [0.1, -0.06], [-0.11, 0.06], [-0.11, -0.06], [0.0, 0.065], [0.0, -0.065]]
    .forEach(([x, z]) => cyl(0.0035, 0.043, brass, x, 0.066, z, "y", body, 6));

  // yellow TT motors + wheels
  const yellow = std(0xf2c230), tyre = std(0x161616, { roughness: 0.9 }), hubMat = std(0xf5c518);
  parts.wheels = [];
  [[0.085, 1], [0.085, -1], [-0.085, 1], [-0.085, -1]].forEach(([x, side]) => {
    box(0.07, 0.019, 0.022, yellow, x * 0.95, 0.032, side * 0.052);
    const w = new THREE.Group();
    w.position.set(x, WHEEL_R, side * (TRACK / 2));
    const t = new THREE.Mesh(new THREE.CylinderGeometry(WHEEL_R, WHEEL_R, 0.026, 28), tyre);
    t.rotation.x = Math.PI / 2; t.castShadow = true; w.add(t);
    // tread blocks so rotation is visible
    for (let i = 0; i < 14; i++) {
      const a = (i / 14) * Math.PI * 2;
      const b = new THREE.Mesh(new THREE.BoxGeometry(0.009, 0.005, 0.028), tyre);
      b.position.set(Math.cos(a) * WHEEL_R, Math.sin(a) * WHEEL_R, 0); b.rotation.z = a; w.add(b);
    }
    const hub = new THREE.Mesh(new THREE.CylinderGeometry(WHEEL_R * 0.62, WHEEL_R * 0.62, 0.028, 20), hubMat);
    hub.rotation.x = Math.PI / 2; w.add(hub);
    for (let i = 0; i < 6; i++) {                  // spokes
      const s = new THREE.Mesh(new THREE.BoxGeometry(0.004, WHEEL_R * 1.1, 0.029), std(0xe0b010));
      s.rotation.z = (i / 6) * Math.PI; w.add(s);
    }
    w.userData.side = side;                        // +1 = robot's left (+z is world -y... see below)
    body.add(w); parts.wheels.push(w);
  });

  // battery holder + 2x18650 (blue)
  const black = std(0x1b1b1b);
  box(0.075, 0.022, 0.044, black, -0.07, 0.101, 0);
  const cell = std(0x2f6fd6, { roughness: 0.35, metalness: 0.2 });
  cyl(0.009, 0.066, cell, -0.07, 0.111, 0.011, "x"); cyl(0.009, 0.066, cell, -0.07, 0.111, -0.011, "x");
  // ESP32 dev board (blue PCB + silver module) and L298N (red + black heatsink)
  box(0.052, 0.003, 0.028, std(0x1f3f8f), 0.02, 0.092, 0.03);
  box(0.018, 0.004, 0.016, std(0xcfd3d8, { metalness: 0.6 }), 0.035, 0.096, 0.03);
  box(0.043, 0.003, 0.043, std(0xc62828), 0.02, 0.092, -0.035);
  box(0.024, 0.022, 0.014, black, 0.02, 0.105, -0.035);
  box(0.016, 0.01, 0.014, std(0x1e9e4a), 0.044, 0.096, -0.05);   // green screw terminal

  // HC-SR04 front + rear (blue PCB, silver transducers)
  const pcb = std(0x1f5fbf), silver = std(0xd7dade, { metalness: 0.75, roughness: 0.25 });
  const sensor = (x, dir) => {
    const g = new THREE.Group(); g.position.set(x, 0.062, 0); if (dir < 0) g.rotation.y = Math.PI; body.add(g);
    box(0.003, 0.021, 0.046, pcb, 0, 0, 0, g);
    cyl(0.008, 0.012, silver, 0.007, 0, 0.013, "x", g); cyl(0.008, 0.012, silver, 0.007, 0, -0.013, "x", g);
    box(0.006, 0.026, 0.02, black, -0.004, -0.015, 0, g);                   // bracket
    return g;
  };
  parts.front = sensor(0.135, 1); parts.rear = sensor(-0.135, -1);

  // face screen on a mast, facing forward
  box(0.006, 0.05, 0.006, black, 0.075, 0.115, 0);
  const fc = document.createElement("canvas"); fc.width = 256; fc.height = 160;
  parts.faceCtx = fc.getContext("2d"); drawFace(parts.faceCtx, "neutral");
  parts.faceTex = new THREE.CanvasTexture(fc); parts.faceTex.colorSpace = THREE.SRGBColorSpace;
  const screenMats = [new THREE.MeshBasicMaterial({ map: parts.faceTex }), black, black, black, black, black];
  const screen = new THREE.Mesh(new THREE.BoxGeometry(0.006, 0.05, 0.08), screenMats);
  screen.position.set(0.082, 0.16, 0); screen.castShadow = true; body.add(screen);
  box(0.004, 0.058, 0.088, black, 0.078, 0.16, 0);                          // bezel

  // LEDs (top plate front row) + white headlights
  parts.leds = {};
  [["yellow", 0xfde047, 0.06], ["blue", 0x60a5fa, 0.045], ["green", 0x4ade80, 0.03], ["red", 0xf87171, 0.015]]
    .forEach(([name, col, z]) => {
      const m = new THREE.Mesh(new THREE.SphereGeometry(0.0045, 12, 8),
        new THREE.MeshStandardMaterial({ color: col, emissive: col, emissiveIntensity: 0 }));
      m.position.set(0.105, 0.094, -z + 0.02); body.add(m); parts.leds[name] = m;
    });
  ["white_l", "white_r"].forEach((name, i) => {
    const m = new THREE.Mesh(new THREE.SphereGeometry(0.006, 12, 8),
      new THREE.MeshStandardMaterial({ color: 0xffffff, emissive: 0xfffbe0, emissiveIntensity: 0 }));
    m.position.set(0.132, 0.048, i ? -0.055 : 0.055); body.add(m); parts.leds[name] = m;
    const light = new THREE.SpotLight(0xfff6d8, 0, 1.2, 0.5, 0.6);
    light.position.copy(m.position); light.target.position.set(0.6, 0, m.position.z);
    body.add(light); body.add(light.target); m.userData.light = light;
  });

  // jumper wires (curved tubes) from the boards to the front sensor
  [[0xff8a00, 0.004], [0xffd000, 0.0], [0xe53935, -0.004], [0x1e88e5, 0.008], [0x43a047, -0.008]]
    .forEach(([col, dz], i) => {
      const curve = new THREE.CatmullRomCurve3([
        new THREE.Vector3(0.02 + (i % 2) * 0.01, 0.1, -0.02 + dz * 3),
        new THREE.Vector3(0.06, 0.15 + i * 0.006, dz * 4),
        new THREE.Vector3(0.12, 0.09, dz),
        new THREE.Vector3(0.132, 0.065, dz)]);
      const tube = new THREE.Mesh(new THREE.TubeGeometry(curve, 24, 0.0012, 6), std(col));
      tube.castShadow = true; body.add(tube);
    });

  // ultrasonic beams (cones with the tip at the sensor) + hit dots
  const beam = (dirSign) => {
    const geo = new THREE.ConeGeometry(Math.tan(BEAM_HALF_ANGLE), 1, 32, 1, true);
    geo.rotateZ(Math.PI / 2);        // tip -> -X
    geo.translate(0.5, 0, 0);        // tip at origin, base at +1
    const mat = new THREE.MeshBasicMaterial({ color: 0xff4d4d, transparent: true, opacity: 0.18,
      side: THREE.DoubleSide, depthWrite: false });
    const m = new THREE.Mesh(geo, mat);
    m.position.set(0.145 * dirSign, 0.062, 0);
    if (dirSign < 0) m.rotation.y = Math.PI;
    body.add(m);
    const dot = new THREE.Mesh(new THREE.SphereGeometry(0.01, 12, 8),
      new THREE.MeshBasicMaterial({ color: 0xff6a00 }));
    m.add(dot);
    return { mesh: m, dot };
  };
  parts.beamFront = beam(1); parts.beamRear = beam(-1);
  return { robot, body, parts };
}

// ---------------------------------------------------------------- scene
class Sim3D {
  constructor(container) {
    this.container = container;
    // Light mode: ?lite=1, or automatic on software rendering / low frame rate.
    // Drops shadows, headlight spotlights and high-DPI rendering.
    this.lite = new URLSearchParams(location.search).get("lite") === "1" || softwareGL();
    this.renderer = new THREE.WebGLRenderer({ antialias: !this.lite });
    this.renderer.setPixelRatio(this.lite ? 1 : Math.min(window.devicePixelRatio, 2));
    this.renderer.shadowMap.enabled = !this.lite;
    this.renderer.shadowMap.type = THREE.PCFSoftShadowMap;
    this.renderer.outputColorSpace = THREE.SRGBColorSpace;
    container.appendChild(this.renderer.domElement);

    this.scene = new THREE.Scene();
    this.scene.background = new THREE.Color(CREAM);
    this.scene.fog = new THREE.Fog(CREAM, 4, 12);
    this.camera = new THREE.PerspectiveCamera(40, 1, 0.01, 60);
    this.camera.position.set(-0.55, 0.45, 0.6);

    this.scene.add(new THREE.HemisphereLight(0xffffff, 0xe8dcc8, 1.6));
    const sun = new THREE.DirectionalLight(0xffffff, 1.8);
    sun.position.set(-1.2, 2.5, 1.0); sun.castShadow = true;
    sun.shadow.mapSize.set(2048, 2048);
    Object.assign(sun.shadow.camera, { left: -1.2, right: 1.2, top: 1.2, bottom: -1.2, near: 0.1, far: 8 });
    sun.shadow.bias = -0.0005; sun.shadow.radius = 4;
    this.scene.add(sun); this.scene.add(sun.target); this.sun = sun;

    const tex = floorTexture(); tex.repeat.set(120, 120);       // 0.25 m tiles on 30 m
    const floor = new THREE.Mesh(new THREE.PlaneGeometry(30, 30),
      new THREE.MeshStandardMaterial({ map: tex, roughness: 0.95 }));
    floor.rotation.x = -Math.PI / 2; floor.receiveShadow = true;
    this.scene.add(floor); this.floor = floor;

    const { robot, body, parts } = buildRobot();
    this.robot = robot; this.body = body; this.parts = parts;
    this.scene.add(robot);

    this.worldGroup = new THREE.Group(); this.scene.add(this.worldGroup);
    this.cardboard = cardboardTexture();
    this.worldKey = "";

    this.controls = new OrbitControls(this.camera, this.renderer.domElement);
    this.controls.enableDamping = true;
    this.controls.maxPolarAngle = Math.PI * 0.49;
    this.controls.minDistance = 0.2; this.controls.maxDistance = 8;
    this.follow = true;

    this.target = { x: 0, y: 0, heading: 0, pitch: 0, roll: 0 };
    this.shown = null;
    this.state = null;
    this.expr = "neutral";
    this.clock = new THREE.Clock();

    this._clickToAddBox();
    new ResizeObserver(() => this.resize()).observe(container);
    this.resize();
    this.renderer.setAnimationLoop(() => this.frame());
  }

  resize() {
    const w = this.container.clientWidth || 600, h = this.container.clientHeight || 375;
    this.renderer.setSize(w, h, false);
    this.camera.aspect = w / h; this.camera.updateProjectionMatrix();
  }

  _clickToAddBox() {
    const el = this.renderer.domElement;
    let down = null;
    el.addEventListener("pointerdown", e => { down = [e.clientX, e.clientY]; });
    el.addEventListener("pointerup", e => {
      if (!down || Math.hypot(e.clientX - down[0], e.clientY - down[1]) > 5) return;
      if (!this.state || !this.state.world) return;          // sim mode only
      const r = el.getBoundingClientRect();
      const ray = new THREE.Raycaster();
      ray.setFromCamera(new THREE.Vector2(((e.clientX - r.left) / r.width) * 2 - 1,
                                          -((e.clientY - r.top) / r.height) * 2 + 1), this.camera);
      const hit = ray.intersectObject(this.floor)[0];
      if (!hit) return;
      const x = hit.point.x, y = -hit.point.z, W = this.state.world;
      if (x < 0 || y < 0 || x > W.width || y > W.height) return;
      api("/api/sim", { add_box: { x, y, size: 0.3 } });
    });
  }

  _buildWorld(world) {
    const key = JSON.stringify(world || null);
    if (key === this.worldKey) return;
    this.worldKey = key;
    this.worldGroup.clear();
    if (!world) return;
    const wallMat = new THREE.MeshStandardMaterial({ color: 0xe9e3d7, roughness: 0.9 });
    const H = 0.22, T = 0.04, W = world.width, D = world.height;
    [[W / 2, -T / 2, W + 2 * T, T], [W / 2, D + T / 2, W + 2 * T, T],
     [-T / 2, D / 2, T, D], [W + T / 2, D / 2, T, D]].forEach(([x, y, w, d]) => {
      const m = new THREE.Mesh(new THREE.BoxGeometry(w, H, d), wallMat);
      m.position.set(x, H / 2, -y); m.castShadow = m.receiveShadow = true; this.worldGroup.add(m);
    });
    const mat = new THREE.MeshStandardMaterial({ map: this.cardboard, roughness: 0.85 });
    const edge = new THREE.LineBasicMaterial({ color: 0xa8773f });
    world.boxes.forEach(b => {
      const h = 0.35;
      const geo = new THREE.BoxGeometry(b.w, h, b.h);
      const m = new THREE.Mesh(geo, mat);
      m.position.set(b.x + b.w / 2, h / 2, -(b.y + b.h / 2));
      m.castShadow = m.receiveShadow = true;
      m.add(new THREE.LineSegments(new THREE.EdgesGeometry(geo), edge));
      this.worldGroup.add(m);
    });
  }

  update(S) {
    this.state = S;
    this._buildWorld(S.world);
    const se = S.sensors || {};
    this.target = { x: S.pose.x, y: S.pose.y, heading: S.pose.heading,
                    pitch: se.pitch || 0, roll: se.roll || 0 };
    if (!this.shown) {
      this.shown = { ...this.target };
      this.robot.position.set(this.shown.x, 0, -this.shown.y);
      this.controls.target.set(this.shown.x, 0.08, -this.shown.y);
      this.camera.position.set(this.shown.x - 0.6, 0.45, -this.shown.y + 0.55);
    }
    if (S.expression !== this.expr) {
      this.expr = S.expression;
      drawFace(this.parts.faceCtx, this.expr); this.parts.faceTex.needsUpdate = true;
    }
  }

  _watchSpeed(rawDt) {
    // switch to light mode if the last ~3 s averaged under 20 fps
    if (this.lite) return;
    this._fps = this._fps || { n: 0, sum: 0 };
    this._fps.n++; this._fps.sum += rawDt;
    if (this._fps.sum < 3) return;
    const fps = this._fps.n / this._fps.sum;
    this._fps = { n: 0, sum: 0 };
    if (fps < 20) {
      this.lite = true;
      this.renderer.shadowMap.enabled = false;
      this.renderer.setPixelRatio(1);
      this.scene.traverse(o => { if (o.material) o.material.needsUpdate = true; });
      console.info(`sim3d: ${fps.toFixed(1)} fps - switching to light mode`);
    }
  }

  frame() {
    const rawDt = this.clock.getDelta();
    this._watchSpeed(rawDt);
    const dt = Math.min(rawDt, 0.1), t = this.clock.elapsedTime;
    const S = this.state;
    if (S && this.shown) {
      // ---- smooth pose (state arrives ~10 Hz) and wheel spin from real motion
      const k = 1 - Math.exp(-dt * 10);
      const prev = { ...this.shown };
      this.shown.x += (this.target.x - this.shown.x) * k;
      this.shown.y += (this.target.y - this.shown.y) * k;
      let dh = ((this.target.heading - this.shown.heading + 540) % 360) - 180;
      this.shown.heading += dh * k;
      this.shown.pitch += (this.target.pitch - this.shown.pitch) * k;
      this.shown.roll += (this.target.roll - this.shown.roll) * k;

      const h = THREE.MathUtils.degToRad(this.shown.heading);
      const ds = (this.shown.x - prev.x) * Math.cos(h) + (this.shown.y - prev.y) * Math.sin(h);
      const dth = THREE.MathUtils.degToRad(((this.shown.heading - prev.heading + 540) % 360) - 180);
      this.parts.wheels.forEach(w => {
        // side +1 sits at local +Z = robot's RIGHT (local +X forward, +Y up)
        const dist = ds + (w.userData.side > 0 ? 1 : -1) * dth * TRACK / 2;
        w.rotation.z -= dist / WHEEL_R;
      });

      this.robot.position.set(this.shown.x, 0, -this.shown.y);
      this.robot.rotation.y = h;
      const p = THREE.MathUtils.degToRad(this.shown.pitch), r = THREE.MathUtils.degToRad(this.shown.roll);
      this.body.rotation.set(r, 0, p);
      this.body.position.y = Math.abs(Math.sin(p)) * 0.12 + Math.abs(Math.sin(r)) * 0.08;

      // ---- ultrasonic beams
      const se = S.sensors || {};
      [[this.parts.beamFront, se.front_cm], [this.parts.beamRear, se.rear_cm]].forEach(([b, cm], i) => {
        const len = cm == null ? 0.12 : Math.max(0.02, Math.min(cm, 250) / 100);
        b.mesh.scale.setScalar(len);
        const col = cm == null ? 0x94a3b8 : cm < 20 ? 0xff2d2d : cm < 50 ? 0xffa020 : 0x34d399;
        b.mesh.material.color.setHex(col);
        b.mesh.material.opacity = (i ? 0.08 : 0.2) + (cm != null && cm < 20 ? 0.12 * (1 + Math.sin(t * 12)) : 0);
        b.dot.visible = cm != null && cm < 250;
        b.dot.position.set(1, 0, 0);
        b.dot.scale.setScalar(1 / len);
        b.dot.material.color.setHex(col);
      });

      // ---- LEDs
      const L = S.leds || {};
      ["yellow", "blue", "green"].forEach(n => { this.parts.leds[n].material.emissiveIntensity = L[n] ? 2.5 : 0; });
      const red = L.red === "solid" || (L.red === "blink" && Math.floor(t * 2) % 2 === 0);
      this.parts.leds.red.material.emissiveIntensity = red ? 2.5 : 0;
      ["white_l", "white_r"].forEach(n => {
        const on = !!L[n];
        this.parts.leds[n].material.emissiveIntensity = on ? 3 : 0;
        this.parts.leds[n].userData.light.intensity = on && !this.lite ? 1.2 : 0;
      });

      // ---- camera follows the robot (keeps your chosen angle/zoom)
      if (this.follow) {
        const dx = this.robot.position.x - this.controls.target.x;
        const dz = this.robot.position.z - this.controls.target.z;
        this.controls.target.x += dx; this.controls.target.z += dz;
        this.camera.position.x += dx; this.camera.position.z += dz;
      }
      this.sun.position.set(this.robot.position.x - 1.2, 2.5, this.robot.position.z + 1.0);
      this.sun.target.position.copy(this.robot.position);
    }
    this.controls.update();
    this.renderer.render(this.scene, this.camera);
  }

  topView() {
    const p = this.robot.position;
    this.controls.target.set(p.x, 0, p.z);
    this.camera.position.set(p.x, 2.2, p.z + 0.01);
  }

  resetView() {
    const p = this.robot.position, h = this.robot.rotation.y;
    this.controls.target.set(p.x, 0.08, p.z);
    // behind-left of the robot, like the reference picture
    this.camera.position.set(p.x - Math.cos(h) * 0.55 + Math.sin(h) * 0.35, 0.42,
                             p.z + Math.sin(h) * 0.55 + Math.cos(h) * 0.35);
  }
}

// ---------------------------------------------------------------- boot
function softwareGL() {
  try {
    const gl = document.createElement("canvas").getContext("webgl");
    const ext = gl && gl.getExtension("WEBGL_debug_renderer_info");
    const name = ext ? gl.getParameter(ext.UNMASKED_RENDERER_WEBGL) : "";
    return /swiftshader|llvmpipe|software/i.test(name);
  } catch { return false; }
}

function webglOK() {
  try { const c = document.createElement("canvas"); return !!(c.getContext("webgl2") || c.getContext("webgl")); }
  catch { return false; }
}

const box = document.getElementById("sim3d");
if (box && webglOK()) {
  const sim = new Sim3D(box);
  window.__sim3d = sim;                 // for debugging in the browser console
  window.MaxSim3D = {
    update: (S) => sim.update(S),
    setFollow: (on) => { sim.follow = on; },
    topView: () => sim.topView(),
    resetView: () => sim.resetView(),
    resize: () => sim.resize(),
  };
  if (window.__lastState) sim.update(window.__lastState);
} else if (box) {
  window.MaxSim3D = null;
  document.dispatchEvent(new CustomEvent("sim3d-unavailable"));
}
