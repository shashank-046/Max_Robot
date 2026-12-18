/* face.js - MAX ROBO's animated face (black oval eyes, pink cheeks, smile).
 *
 *   const face = new MaxFace(document.getElementById("face"));
 *   face.set("happy");        // one of MaxFace.EXPRESSIONS
 *   face.look(x, y);          // -1..1, where to look
 *
 * Pure SVG + CSS, no libraries, so it also runs offline on the robot's screen.
 */
(function () {
  "use strict";

  const NS = "http://www.w3.org/2000/svg";
  const EYE_L = { x: 160, y: 128 }, EYE_R = { x: 320, y: 128 };

  const MOUTHS = {
    smile:    { d: "M200 196 Q240 226 280 196", fill: false },
    small:    { d: "M222 202 Q240 214 258 202", fill: false },
    big:      { d: "M192 188 Q240 250 288 188 Q240 204 192 188 Z", fill: true },
    open:     { d: "M214 196 Q240 232 266 196 Q240 188 214 196 Z", fill: true },
    o:        { d: "M226 208 Q226 186 240 186 Q254 186 254 208 Q254 228 240 228 Q226 228 226 208 Z", fill: true },
    frown:    { d: "M206 218 Q240 190 274 218", fill: false },
    flat:     { d: "M214 208 Q240 208 266 208", fill: false },
    wavy:     { d: "M200 210 Q212 198 224 210 Q236 222 248 210 Q260 198 272 210 Q278 216 282 212", fill: false },
    smirk:    { d: "M214 206 Q246 214 274 194", fill: false },
  };

  //            eyes            lids      brows       mouth    cheeks  extras
  const EXPR = {
    neutral:   { eyes: "oval",  mouth: "smile", cheeks: 1 },
    happy:     { eyes: "happy", mouth: "big",   cheeks: 2 },
    excited:   { eyes: "big",   mouth: "big",   cheeks: 2, extras: ["sparkle"], anim: "bounce" },
    love:      { eyes: "heart", mouth: "big",   cheeks: 2, extras: ["hearts"] },
    wink:      { eyes: "wink",  mouth: "smirk", cheeks: 2 },
    listening: { eyes: "big",   mouth: "small", cheeks: 1, extras: ["waves"], anim: "tilt" },
    thinking:  { eyes: "oval",  mouth: "flat",  cheeks: 1, brows: "think", extras: ["dots"], look: [0.7, -0.8] },
    speaking:  { eyes: "oval",  mouth: "open",  cheeks: 1, talk: true },
    sad:       { eyes: "oval",  lids: "sad",    brows: "sad", mouth: "frown", cheeks: 0, extras: ["tear"], look: [0, 0.5] },
    surprised: { eyes: "big",   brows: "up",    mouth: "o", cheeks: 1 },
    scared:    { eyes: "small", brows: "sad",   mouth: "wavy", cheeks: 0, extras: ["sweat"], anim: "shake" },
    angry:     { eyes: "oval",  lids: "angry",  brows: "angry", mouth: "frown", cheeks: 3 },
    confused:  { eyes: "odd",   brows: "odd",   mouth: "wavy", cheeks: 1, extras: ["question"] },
    sleepy:    { eyes: "closed", mouth: "small", cheeks: 1, extras: ["zzz"] },
    dizzy:     { eyes: "x",     mouth: "wavy",  cheeks: 0, extras: ["stars"], anim: "wobble" },
  };

  function el(tag, attrs, parent) {
    const n = document.createElementNS(NS, tag);
    for (const k in attrs) n.setAttribute(k, attrs[k]);
    if (parent) parent.appendChild(n);
    return n;
  }

  function heartPath(cx, cy, s) {
    return `M${cx} ${cy + 22 * s} C${cx - 46 * s} ${cy - 8 * s} ${cx - 24 * s} ${cy - 44 * s} ${cx} ${cy - 20 * s}` +
           ` C${cx + 24 * s} ${cy - 44 * s} ${cx + 46 * s} ${cy - 8 * s} ${cx} ${cy + 22 * s} Z`;
  }

  class MaxFace {
    constructor(container) {
      this.container = container;
      this.expr = null;
      this.gaze = { x: 0, y: 0 };
      this._build();
      this.set("neutral");
      this._blinkLoop();
      this._talkLoop();
    }

    _build() {
      const svg = el("svg", { viewBox: "0 0 480 300", class: "maxface", role: "img",
                              "aria-label": "Max's face" });
      this.svg = svg;
      el("rect", { x: 0, y: 0, width: 480, height: 300, rx: 26, class: "mf-screen" }, svg);
      this.root = el("g", { class: "mf-root" }, svg);
      const r = this.root;

      // cheeks
      this.cheeks = [el("ellipse", { cx: 104, cy: 196, rx: 30, ry: 15, class: "mf-cheek" }, r),
                     el("ellipse", { cx: 376, cy: 196, rx: 30, ry: 15, class: "mf-cheek" }, r)];

      // eyes
      this.eyes = [EYE_L, EYE_R].map((p, i) => {
        const g = el("g", { class: "mf-eye" }, r);
        const look = el("g", { class: "mf-look" }, g);
        const oval = el("g", { class: "mf-oval" }, look);
        const ball = el("ellipse", { cx: p.x, cy: p.y, rx: 34, ry: 46, class: "mf-ink" }, oval);
        el("circle", { cx: p.x - 11, cy: p.y - 17, r: 11, class: "mf-shine" }, oval);
        el("circle", { cx: p.x + 12, cy: p.y + 12, r: 5, class: "mf-shine" }, oval);
        const happy = el("path", { d: `M${p.x - 34} ${p.y + 10} Q${p.x} ${p.y - 40} ${p.x + 34} ${p.y + 10}`,
                                   class: "mf-line" }, look);
        const closed = el("path", { d: `M${p.x - 32} ${p.y + 6} Q${p.x} ${p.y + 26} ${p.x + 32} ${p.y + 6}`,
                                    class: "mf-line" }, look);
        const heart = el("path", { d: heartPath(p.x, p.y, 1.25), class: "mf-heart" }, look);
        const x = el("g", { class: "mf-x" }, look);
        el("path", { d: `M${p.x - 26} ${p.y - 26} L${p.x + 26} ${p.y + 26} M${p.x + 26} ${p.y - 26} L${p.x - 26} ${p.y + 26}`,
                     class: "mf-line" }, x);
        // lids (screen-coloured shapes that cover the top of the eye)
        const lid = el("path", { class: "mf-lid", d: "" }, g);
        return { g, look, oval, ball, happy, closed, heart, x, lid, p, side: i ? 1 : -1 };
      });

      // brows
      this.brows = [EYE_L, EYE_R].map(() => el("path", { class: "mf-line mf-brow", d: "" }, r));

      // mouth
      this.mouth = el("path", { class: "mf-mouth", d: MOUTHS.smile.d }, r);

      // extras
      const ex = el("g", { class: "mf-extras" }, r);
      this.extras = {
        tear: el("path", { class: "mf-tear", d: "M128 184 Q118 204 128 212 Q138 204 128 184 Z" }, ex),
        sweat: el("path", { class: "mf-tear", d: "M378 64 Q366 88 378 96 Q390 88 378 64 Z" }, ex),
        zzz: (() => { const t = el("text", { x: 372, y: 70, class: "mf-zzz" }, ex); t.textContent = "z Z"; return t; })(),
        question: (() => { const t = el("text", { x: 394, y: 84, class: "mf-q" }, ex); t.textContent = "?"; return t; })(),
        dots: (() => { const g = el("g", { class: "mf-dots" }, ex);
                       [0, 1, 2].forEach(i => el("circle", { cx: 372 + i * 22, cy: 50 - i * 6, r: 6 + i * 2 }, g)); return g; })(),
        waves: (() => { const g = el("g", { class: "mf-waves" }, ex);
                        el("path", { d: "M44 104 Q28 128 44 152 M26 92 Q4 128 26 164", class: "mf-line thin" }, g);
                        el("path", { d: "M436 104 Q452 128 436 152 M454 92 Q476 128 454 164", class: "mf-line thin" }, g);
                        return g; })(),
        hearts: (() => { const g = el("g", { class: "mf-floathearts" }, ex);
                         el("path", { d: heartPath(70, 70, 0.45), class: "mf-heart" }, g);
                         el("path", { d: heartPath(410, 60, 0.35), class: "mf-heart" }, g);
                         el("path", { d: heartPath(430, 230, 0.3), class: "mf-heart" }, g); return g; })(),
        sparkle: (() => { const g = el("g", { class: "mf-sparkle" }, ex);
                          [[64, 60], [420, 70], [440, 230]].forEach(([x, y]) =>
                            el("path", { d: `M${x} ${y - 14} L${x + 4} ${y - 4} L${x + 14} ${y} L${x + 4} ${y + 4} L${x} ${y + 14} L${x - 4} ${y + 4} L${x - 14} ${y} L${x - 4} ${y - 4} Z` }, g));
                          return g; })(),
        stars: (() => { const g = el("g", { class: "mf-stars" }, ex);
                        [[0, -1], [0.95, 0.31], [-0.95, 0.31]].forEach(([dx, dy]) => {
                          const x = 240 + dx * 70, y = 40 + dy * 18;
                          el("path", { d: `M${x} ${y - 10} L${x + 3} ${y - 3} L${x + 10} ${y} L${x + 3} ${y + 3} L${x} ${y + 10} L${x - 3} ${y + 3} L${x - 10} ${y} L${x - 3} ${y - 3} Z` }, g);
                        }); return g; })(),
      };

      this.container.innerHTML = "";
      this.container.appendChild(svg);
    }

    set(name) {
      if (!EXPR[name]) name = "neutral";
      if (name === this.expr) return;
      this.expr = name;
      const e = EXPR[name];
      this.svg.dataset.expr = name;
      this.svg.dataset.anim = e.anim || "";

      // eyes
      this.eyes.forEach((eye, i) => {
        let kind = e.eyes;
        if (kind === "wink") kind = i === 1 ? "happy" : "oval";
        if (kind === "odd") kind = i === 0 ? "big" : "small";
        const showOval = ["oval", "big", "small"].includes(kind);
        eye.oval.style.display = showOval ? "" : "none";
        eye.happy.style.display = kind === "happy" ? "" : "none";
        eye.closed.style.display = kind === "closed" ? "" : "none";
        eye.heart.style.display = kind === "heart" ? "" : "none";
        eye.x.style.display = kind === "x" ? "" : "none";
        const s = kind === "big" ? 1.14 : kind === "small" ? 0.7 : 1;
        eye.oval.style.transform = `scale(${s})`;
        eye.oval.style.transformOrigin = `${eye.p.x}px ${eye.p.y}px`;
        eye.kind = kind;
        // lids
        const { x, y } = eye.p, side = eye.side;
        let d = "";
        if (e.lids === "sad")   d = `M${x - 46} ${y - 60} L${x + 46} ${y - 60} L${x + 46} ${y - 36 + side * 14} L${x - 46} ${y - 36 - side * 14} Z`;
        if (e.lids === "angry") d = `M${x - 46} ${y - 60} L${x + 46} ${y - 60} L${x + 46} ${y - 30 - side * 22} L${x - 46} ${y - 30 + side * 22} Z`;
        eye.lid.setAttribute("d", d);
        eye.lid.style.display = d ? "" : "none";
      });

      // brows
      this.brows.forEach((b, i) => {
        const p = i ? EYE_R : EYE_L, side = i ? 1 : -1;
        let d = "";
        switch (e.brows) {
          case "sad":   d = `M${p.x - 30} ${p.y - 62 - side * 10} Q${p.x} ${p.y - 74} ${p.x + 30} ${p.y - 62 + side * 10}`; break;
          case "angry": d = `M${p.x - 32} ${p.y - 70 + side * 12} L${p.x + 32} ${p.y - 70 - side * 12}`; break;
          case "up":    d = `M${p.x - 30} ${p.y - 74} Q${p.x} ${p.y - 92} ${p.x + 30} ${p.y - 74}`; break;
          case "think": d = i ? `M${p.x - 30} ${p.y - 76} Q${p.x} ${p.y - 92} ${p.x + 30} ${p.y - 80}` : ""; break;
          case "odd":   d = i ? `M${p.x - 28} ${p.y - 60} L${p.x + 28} ${p.y - 60}` : `M${p.x - 30} ${p.y - 78} Q${p.x} ${p.y - 96} ${p.x + 30} ${p.y - 80}`; break;
        }
        b.setAttribute("d", d);
        b.style.display = d ? "" : "none";
      });

      // mouth
      this._setMouth(e.mouth);
      this.talking = !!e.talk;

      // cheeks
      this.cheeks.forEach(c => { c.dataset.level = String(e.cheeks ?? 1); });

      // extras
      const on = new Set(e.extras || []);
      for (const k in this.extras) this.extras[k].style.display = on.has(k) ? "" : "none";

      this._applyGaze();
    }

    _setMouth(kind) {
      const m = MOUTHS[kind] || MOUTHS.smile;
      this.mouth.setAttribute("d", m.d);
      this.mouth.classList.toggle("filled", m.fill);
    }

    look(x, y) {
      this.gaze = { x: Math.max(-1, Math.min(1, x || 0)), y: Math.max(-1, Math.min(1, y || 0)) };
      this._applyGaze();
    }

    _applyGaze() {
      const e = EXPR[this.expr] || {};
      const [gx, gy] = e.look || [this.gaze.x, this.gaze.y];
      this.eyes.forEach(eye => { eye.look.style.transform = `translate(${gx * 16}px, ${gy * 10}px)`; });
    }

    _blinkLoop() {
      const blink = () => {
        const canBlink = this.eyes.every(e => ["oval", "big", "small"].includes(e.kind));
        if (canBlink && !document.hidden) {
          this.eyes.forEach(e => e.oval.classList.add("blink"));
          setTimeout(() => this.eyes.forEach(e => e.oval.classList.remove("blink")), 130);
        }
        setTimeout(blink, 2200 + Math.random() * 3800);
      };
      setTimeout(blink, 1500);
    }

    _talkLoop() {
      const shapes = ["open", "small", "open", "o", "big", "small"];
      let i = 0;
      setInterval(() => {
        if (!this.talking) return;
        i = (i + 1 + Math.floor(Math.random() * 2)) % shapes.length;
        this._setMouth(shapes[i]);
      }, 140);
    }
  }

  MaxFace.EXPRESSIONS = Object.keys(EXPR);
  window.MaxFace = MaxFace;
})();
